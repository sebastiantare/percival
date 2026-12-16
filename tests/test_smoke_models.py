"""scripts/smoke_models.py without the network: the provider factories are
replaced with fakes (ASR) or substituted through llm.registry.override_llm
(LLM), so these check the script's reporting -- above all that a 429
no-credit refusal or a missing key ends in a readable line and a non-zero
exit code, not a traceback."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import RateLimitError

from percival.aimodels import load_catalog, resolve_llm
from percival.asr.base import ASRProviderError
from percival.asr.models import TranscriptResult
from percival.config import Settings
from percival.llm.anthropic_provider import AnthropicLLMProvider
from percival.llm.base import LLMUsage
from percival.llm.fake_provider import FakeLLMProvider
from percival.llm.prompts import SmokeReply
from percival.llm.registry import override_llm
from tests.llm_fakes import FakeAnthropicClient

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "smoke_models.py"


@pytest.fixture
def smoke() -> ModuleType:
    spec = importlib.util.spec_from_file_location("smoke_models_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(module)
    return module


def _rate_limit_error() -> RateLimitError:
    request = httpx.Request("POST", "https://api.openai.com/v1/audio/transcriptions")
    return RateLimitError(
        "You have no credits remaining.",
        response=httpx.Response(429, request=request),
        body={"code": "credit_balance_exhausted"},
    )


class _FakeBatch:
    name = "openai"
    model = "fake-model"

    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []

    async def transcribe_file(self, audio: bytes, **kwargs: Any) -> TranscriptResult:
        self.calls.append({"audio": audio, **kwargs})
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def test_no_credit_429_is_a_readable_failure_with_exit_code_2(
    smoke: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapped = ASRProviderError("OpenAI transcription request failed: 429")
    wrapped.__cause__ = _rate_limit_error()
    monkeypatch.setattr(smoke, "get_asr_batch", lambda: _FakeBatch(wrapped))

    code = smoke.main(["--role", "asr.batch"])

    out = capsys.readouterr().out
    assert code == 2
    assert "NO-CREDIT" in out
    assert "HTTP 429" in out
    assert "Traceback" not in out


def test_other_errors_fail_with_exit_code_1(
    smoke: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_key = ASRProviderError("OPENAI_API_KEY is not configured.")
    monkeypatch.setattr(smoke, "get_asr_batch", lambda: _FakeBatch(missing_key))

    code = smoke.main(["--role", "asr.batch"])

    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL" in out
    assert "OPENAI_API_KEY is not configured." in out


def test_batch_pass_reports_latency_and_cost_from_the_profile(
    smoke: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = TranscriptResult(
        text="Buenos días, doctor.",
        language="es",
        duration_seconds=3.0,
        segments=[],
        provider="openai",
        model="whisper-1",
    )
    fake = _FakeBatch(result)
    monkeypatch.setattr(smoke, "get_asr_batch", lambda: fake)

    code = smoke.main(["--role", "asr.batch"])

    out = capsys.readouterr().out
    assert code == 0
    assert "PASS" in out
    assert "openai/whisper-1" in out
    # 3 s of audio at $0.006/min (the default asr.batch profile's price).
    assert "~$0.00030" in out
    # A few seconds of the fixture, sent as a well-formed WAV.
    assert fake.calls[0]["audio"][:4] == b"RIFF"
    assert len(fake.calls[0]["audio"]) < 200_000


def test_llm_pass_reports_served_model_tokens_latency_and_cost(
    smoke: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = resolve_llm("llm.extractor", load_catalog(Settings()))
    fake = FakeLLMProvider(
        {"percival.smoke": SmokeReply(ok=True, echo="percival")},
        profile=profile,
        usage=LLMUsage(input_tokens=1000, output_tokens=500),
    )

    with override_llm(fake):
        code = smoke.main(["--role", "llm.extractor"])

    out = capsys.readouterr().out
    assert code == 0
    assert "PASS" in out
    assert "anthropic/claude-sonnet-5-5" in out  # profile key
    assert "served by claude-sonnet-5-5" in out
    assert "tokens in 1000 / out 500" in out
    # 1000 x $2 + 500 x $10 per million tokens.
    assert "~$0.00700" in out
    (call,) = fake.calls
    assert call.variables == {"word": "percival"}


def test_llm_wrong_reply_fails(smoke: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeLLMProvider({"percival.smoke": SmokeReply(ok=True, echo="something else")})

    with override_llm(fake):
        code = smoke.main(["--role", "llm.classifier"])

    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL" in out
    assert "unexpected reply" in out


def test_llm_missing_key_is_a_readable_failure(
    smoke: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from percival.llm import anthropic_provider

    monkeypatch.setattr(
        anthropic_provider, "get_settings", lambda: Settings(ANTHROPIC_API_KEY=None)
    )

    code = smoke.main(["--role", "llm.classifier"])

    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL" in out
    assert "ANTHROPIC_API_KEY is not configured" in out
    assert "Traceback" not in out


def test_llm_429_is_no_credit_with_exit_code_2(
    smoke: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    import anthropic
    import httpx2

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    sdk_error = anthropic.RateLimitError(
        "Your credit balance is too low.",
        response=httpx2.Response(429, request=request),
        body=None,
    )
    profile = resolve_llm("llm.notes", load_catalog(Settings()))
    client = FakeAnthropicClient(sdk_error, beta_items=(sdk_error,))
    provider = AnthropicLLMProvider(profile=profile, client=client)  # type: ignore[arg-type]

    with override_llm(provider):
        code = smoke.main(["--role", "llm.notes"])

    out = capsys.readouterr().out
    assert code == 2
    assert "NO-CREDIT" in out
    assert "HTTP 429" in out
    assert "Traceback" not in out


def test_realtime_429_at_session_start_is_readable(
    smoke: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class _FailingSession(SimpleNamespace):
        async def __aenter__(self) -> None:
            raise _rate_limit_error()

        async def __aexit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(smoke, "get_asr_realtime", lambda **kwargs: _FailingSession())

    code = smoke.main(["--role", "asr.realtime"])

    assert code == 2
    assert "NO-CREDIT" in capsys.readouterr().out


def test_exit_code_rules(smoke: ModuleType) -> None:
    outcome = smoke.Outcome

    assert smoke.exit_code([outcome("a", "PASS", ""), outcome("b", "SKIP", "")]) == 0
    assert smoke.exit_code([outcome("a", "NO-CREDIT", ""), outcome("b", "NO-CREDIT", "")]) == 2
    assert smoke.exit_code([outcome("a", "NO-CREDIT", ""), outcome("b", "FAIL", "")]) == 1
