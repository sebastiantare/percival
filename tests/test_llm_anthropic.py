"""Anthropic LLM backend (percival.llm.anthropic_provider) against a mocked
SDK client: request construction per structured-output mode, stop-reason
handling, the guided retry, exception mapping, credentials and the
server-side refusal fallback. No network."""

from typing import Any, Literal

import anthropic
import pytest
from pydantic import BaseModel, Field

from percival.aimodels import LLMProfile, LLMRole, load_catalog, resolve_llm
from percival.config import Settings
from percival.llm import anthropic_provider
from percival.llm.anthropic_provider import (
    REFUSAL_FALLBACK_BETA,
    TOOL_NAME,
    AnthropicLLMProvider,
)
from percival.llm.base import (
    LLMCredentialsError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMSchemaValidationError,
    LLMTransportError,
    LLMTruncatedError,
)
from percival.llm.prompts import register_prompt
from tests.llm_fakes import (
    SAMPLING_KEYS,
    FakeAnthropicClient,
    anthropic_connection_error,
    anthropic_message,
    anthropic_status_error,
    beta_message,
    keys_anywhere,
)


class Triage(BaseModel):
    """Triage decision for one message."""

    label: Literal["urgent", "routine"]
    score: int = Field(ge=0, le=10)


PROMPT = register_prompt(
    "tests.anthropic.triage",
    1,
    system="Classify the message.",
    user="Message: ${text}",
)
VALID = '{"label": "routine", "score": 3}'
INVALID = '{"label": "someday", "score": 3}'


def _profile(role: LLMRole = "llm.classifier", **update: Any) -> LLMProfile:
    profile = resolve_llm(role, load_catalog(Settings()))
    return profile.model_copy(update=update) if update else profile


def _provider(profile: LLMProfile, client: FakeAnthropicClient) -> AnthropicLLMProvider:
    return AnthropicLLMProvider(profile=profile, client=client)  # type: ignore[arg-type]


async def _complete(provider: AnthropicLLMProvider, text: str = "chest pain since 2 h") -> Any:
    return await provider.complete_structured(
        prompt=PROMPT, variables={"text": text}, schema=Triage
    )


# --- request construction ------------------------------------------------------


async def test_json_schema_request_takes_everything_from_the_profile() -> None:
    profile = _profile("llm.classifier")
    client = FakeAnthropicClient(anthropic_message(text=VALID, model=profile.model))

    result = await _complete(_provider(profile, client))

    assert result.output == Triage(label="routine", score=3)
    assert client.create.await_count == 1
    assert client.beta_create.await_count == 0  # no refusal fallback on this profile
    sent = client.create.await_args.kwargs
    assert sent["model"] == profile.model
    assert sent["max_tokens"] == profile.max_output_tokens
    assert sent["output_config"]["effort"] == profile.effort == "low"
    fmt = sent["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["additionalProperties"] is False
    assert set(fmt["schema"]["required"]) == {"label", "score"}
    assert sent["thinking"] == {"type": "adaptive"}
    assert sent["system"] == "Classify the message."
    # One user turn, nothing after it: no assistant prefill.
    assert sent["messages"] == [{"role": "user", "content": "Message: chest pain since 2 h"}]
    assert "tools" not in sent and "tool_choice" not in sent
    # No sampling parameter anywhere (top level, extra_body, nested).
    assert not SAMPLING_KEYS & keys_anywhere(sent)
    assert "budget_tokens" not in keys_anywhere(sent)


@pytest.mark.parametrize("role", ["llm.classifier", "llm.extractor", "llm.prediagnosis"])
async def test_every_default_profile_sends_its_model_and_effort_explicitly(role: LLMRole) -> None:
    profile = _profile(role)
    client = FakeAnthropicClient(
        anthropic_message(text=VALID), beta_items=(beta_message(text=VALID, model=profile.model),)
    )

    await _complete(_provider(profile, client))

    mock = client.beta_create if profile.refusal_fallback == "default" else client.create
    sent = mock.await_args.kwargs
    assert sent["model"] == profile.model
    assert sent["output_config"]["effort"] == profile.effort
    assert sent["max_tokens"] == profile.max_output_tokens
    assert not SAMPLING_KEYS & keys_anywhere(sent)


async def test_strict_tool_mode_sends_one_strict_tool_with_auto_choice() -> None:
    profile = _profile(structured_output="strict_tool")
    client = FakeAnthropicClient(
        anthropic_message(tool_input={"label": "urgent", "score": 9}, stop_reason="tool_use")
    )

    result = await _complete(_provider(profile, client))

    assert result.output == Triage(label="urgent", score=9)
    sent = client.create.await_args.kwargs
    (tool,) = sent["tools"]
    assert tool["name"] == TOOL_NAME
    assert tool["strict"] is True
    assert tool["input_schema"]["additionalProperties"] is False
    assert tool["description"] == "Triage decision for one message."
    assert sent["tool_choice"] == {"type": "auto"}
    # Steering lives in the prompt; effort still goes out, no response format.
    assert TOOL_NAME in sent["system"]
    assert sent["output_config"] == {"effort": "low"}
    assert not SAMPLING_KEYS & keys_anywhere(sent)


async def test_forced_tool_mode_forces_the_tool() -> None:
    profile = _profile(structured_output="forced_tool")
    client = FakeAnthropicClient(
        anthropic_message(tool_input={"label": "urgent", "score": 9}, stop_reason="tool_use")
    )

    await _complete(_provider(profile, client))

    assert client.create.await_args.kwargs["tool_choice"] == {"type": "tool", "name": TOOL_NAME}


async def test_strict_tool_reply_without_a_tool_call_gets_the_guided_retry() -> None:
    profile = _profile(structured_output="strict_tool")
    client = FakeAnthropicClient(
        anthropic_message(text="It looks routine to me."),
        anthropic_message(tool_input={"label": "routine", "score": 2}, stop_reason="tool_use"),
    )

    result = await _complete(_provider(profile, client))

    assert result.attempts == 2
    retry_user = client.create.await_args_list[1].kwargs["messages"][0]["content"]
    assert "no structured output was returned" in retry_user


@pytest.mark.parametrize(
    ("thinking", "expected"),
    [
        ("adaptive", {"type": "adaptive"}),
        ("disabled", {"type": "disabled"}),
        ("between_tools", {"type": "between_tools"}),
        ("none", None),
    ],
)
async def test_thinking_follows_the_profile(thinking: str, expected: Any) -> None:
    profile = _profile(thinking=thinking)
    client = FakeAnthropicClient(anthropic_message(text=VALID, thinking=False))

    await _complete(_provider(profile, client))

    assert client.create.await_args.kwargs.get("thinking") == expected


async def test_temperature_is_sent_only_when_the_profile_allows_sampling() -> None:
    allowed = _profile(sampling_params=True, temperature=0.2)
    client = FakeAnthropicClient(anthropic_message(text=VALID))

    await _complete(_provider(allowed, client))

    assert client.create.await_args.kwargs["extra_body"] == {"temperature": 0.2}


async def test_effort_is_left_out_only_when_the_profile_has_none() -> None:
    profile = _profile(effort=None)
    client = FakeAnthropicClient(anthropic_message(text=VALID))

    await _complete(_provider(profile, client))

    assert "effort" not in client.create.await_args.kwargs["output_config"]


# --- stop reasons -----------------------------------------------------------------


async def test_refusal_raises_before_any_content_is_parsed() -> None:
    client = FakeAnthropicClient(
        # A schema-valid text block is present, and must still not be used.
        anthropic_message(
            text=VALID,
            stop_reason="refusal",
            stop_details={"type": "refusal", "category": "bio", "explanation": None},
        )
    )

    with pytest.raises(LLMRefusalError) as excinfo:
        await _complete(_provider(_profile(), client))

    error = excinfo.value
    assert error.cause == "refusal"
    assert error.category == "bio"
    assert error.status_code == 502
    assert error.details is not None and error.details["refusal_category"] == "bio"
    assert client.create.await_count == 1  # a refusal is not retried


async def test_refusal_without_stop_details_still_raises() -> None:
    client = FakeAnthropicClient(anthropic_message(text=None, stop_reason="refusal"))

    with pytest.raises(LLMRefusalError) as excinfo:
        await _complete(_provider(_profile(), client))

    assert excinfo.value.category is None


@pytest.mark.parametrize("stop_reason", ["max_tokens", "model_context_window_exceeded"])
async def test_truncated_output_raises_and_is_never_parsed(stop_reason: str) -> None:
    client = FakeAnthropicClient(anthropic_message(text='{"label": "rou', stop_reason=stop_reason))

    with pytest.raises(LLMTruncatedError) as excinfo:
        await _complete(_provider(_profile(), client))

    assert excinfo.value.cause == "truncated"
    assert client.create.await_count == 1


# --- guided retry -------------------------------------------------------------------


async def test_invalid_then_valid_output_succeeds_on_the_guided_retry() -> None:
    client = FakeAnthropicClient(
        anthropic_message(text=INVALID, usage={"input_tokens": 100, "output_tokens": 20}),
        anthropic_message(text=VALID, usage={"input_tokens": 180, "output_tokens": 22}),
    )

    result = await _complete(_provider(_profile(), client))

    assert result.output.label == "routine"
    assert result.attempts == 2
    assert (result.usage.input_tokens, result.usage.output_tokens) == (280, 42)  # both billed
    first, second = (call.kwargs for call in client.create.await_args_list)
    assert second["system"] == first["system"]
    (retry_turn,) = second["messages"]  # still a single user turn
    assert retry_turn["role"] == "user"
    assert retry_turn["content"].startswith(first["messages"][0]["content"])
    assert "did not pass validation" in retry_turn["content"]
    assert "label:" in retry_turn["content"]  # the validation error, by field
    assert INVALID in retry_turn["content"]  # the previous answer


async def test_unparseable_json_counts_as_a_validation_failure() -> None:
    client = FakeAnthropicClient(
        anthropic_message(text="Sure! Here it is: routine"),
        anthropic_message(text=VALID),
    )

    result = await _complete(_provider(_profile(), client))

    assert result.attempts == 2


async def test_invalid_output_twice_raises_schema_validation_error() -> None:
    client = FakeAnthropicClient(
        anthropic_message(text=INVALID), anthropic_message(text='{"label": "routine"}')
    )

    with pytest.raises(LLMSchemaValidationError) as excinfo:
        await _complete(_provider(_profile(), client))

    error = excinfo.value
    assert error.cause == "schema_validation"
    assert error.errors and any("score" in line for line in error.errors)
    assert "chest pain" not in error.message  # no prompt text in errors
    assert client.create.await_count == 2  # exactly one retry


# --- exception mapping ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raised", "expected", "upstream"),
    [
        (lambda: anthropic_status_error(anthropic.RateLimitError, 429), LLMRateLimitError, 429),
        (
            lambda: anthropic_status_error(anthropic.AuthenticationError, 401),
            LLMCredentialsError,
            401,
        ),
        (lambda: anthropic_status_error(anthropic.BadRequestError, 400), LLMProviderError, 400),
        (lambda: anthropic_status_error(anthropic.NotFoundError, 404), LLMProviderError, 404),
        (
            lambda: anthropic_status_error(anthropic.InternalServerError, 500),
            LLMProviderError,
            500,
        ),
        (lambda: anthropic_status_error(anthropic.OverloadedError, 529), LLMProviderError, 529),
        (lambda: anthropic_connection_error(timeout=True), LLMTransportError, None),
        (lambda: anthropic_connection_error(), LLMTransportError, None),
    ],
)
async def test_sdk_exceptions_map_to_llm_errors(
    raised: Any, expected: type[LLMProviderError], upstream: int | None
) -> None:
    sdk_error = raised()
    client = FakeAnthropicClient(sdk_error)

    with pytest.raises(LLMProviderError) as excinfo:
        await _complete(_provider(_profile(), client))

    error = excinfo.value
    assert type(error) is expected
    assert error.upstream_status == upstream
    assert error.__cause__ is sdk_error
    assert error.provider == "anthropic"
    assert error.profile_key == "anthropic/claude-haiku-5-5"
    assert error.status_code == 502


def test_error_causes_are_distinct() -> None:
    causes = {
        cls.cause
        for cls in (
            LLMProviderError,
            LLMRefusalError,
            LLMTruncatedError,
            LLMSchemaValidationError,
            LLMCredentialsError,
            LLMRateLimitError,
            LLMTransportError,
        )
    }
    assert len(causes) == 7


# --- credentials and client construction -------------------------------------------------


async def test_missing_key_fails_at_the_first_call_not_at_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        anthropic_provider, "get_settings", lambda: Settings(ANTHROPIC_API_KEY=None)
    )
    built: list[dict[str, Any]] = []
    monkeypatch.setattr(anthropic_provider, "AsyncAnthropic", lambda **kw: built.append(kw))

    provider = AnthropicLLMProvider(profile=_profile())  # no error yet

    with pytest.raises(LLMCredentialsError) as excinfo:
        await _complete(provider)

    assert "ANTHROPIC_API_KEY is not configured" in excinfo.value.message
    assert excinfo.value.cause == "credentials"
    assert built == []  # no client, no request


async def test_client_uses_the_configured_key_and_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        anthropic_provider,
        "get_settings",
        lambda: Settings(
            ANTHROPIC_API_KEY="sk-ant-test", ANTHROPIC_BASE_URL="http://compatible.local"
        ),
    )
    fake = FakeAnthropicClient(anthropic_message(text=VALID), anthropic_message(text=VALID))
    built: list[dict[str, Any]] = []

    def _build(**kwargs: Any) -> FakeAnthropicClient:
        built.append(kwargs)
        return fake

    monkeypatch.setattr(anthropic_provider, "AsyncAnthropic", _build)
    provider = AnthropicLLMProvider(profile=_profile())

    await _complete(provider)
    await _complete(provider)

    # Built once, lazily, from the settings; reused afterwards.
    assert built == [{"api_key": "sk-ant-test", "base_url": "http://compatible.local"}]


# --- server-side refusal fallback ------------------------------------------------------------


async def test_refusal_fallback_uses_the_beta_endpoint_and_records_the_served_model() -> None:
    profile = _profile("llm.extractor")
    assert profile.refusal_fallback == "default"
    client = FakeAnthropicClient(
        beta_items=(
            beta_message(
                text=VALID,
                model="fallback-model",
                iterations=[
                    ("message", profile.model, 300, 0),
                    ("fallback_message", "fallback-model", 300, 40),
                ],
            ),
        )
    )

    result = await _complete(_provider(profile, client))

    assert client.create.await_count == 0
    sent = client.beta_create.await_args.kwargs
    assert sent["betas"] == [REFUSAL_FALLBACK_BETA]
    assert sent["fallbacks"] == "default"
    assert sent["output_config"]["format"]["type"] == "json_schema"  # structured output kept
    assert sent["model"] == profile.model
    assert result.model == "fallback-model"
    assert result.requested_model == profile.model
    assert result.fallback_used is True
    # Every attempt's tokens are counted, from usage.iterations.
    assert (result.usage.input_tokens, result.usage.output_tokens) == (600, 40)


async def test_refusal_fallback_without_a_fallback_reports_the_profile_model() -> None:
    profile = _profile("llm.prediagnosis")
    client = FakeAnthropicClient(
        beta_items=(
            beta_message(
                text=VALID, model=profile.model, iterations=[("message", profile.model, 50, 9)]
            ),
        )
    )

    result = await _complete(_provider(profile, client))

    assert result.model == profile.model
    assert result.fallback_used is False
    assert (result.usage.input_tokens, result.usage.output_tokens) == (50, 9)


async def test_a_refusal_that_the_fallback_chain_also_refused_raises() -> None:
    profile = _profile("llm.extractor")
    client = FakeAnthropicClient(
        beta_items=(beta_message(text="", model="fallback-model", stop_reason="refusal"),)
    )

    with pytest.raises(LLMRefusalError):
        await _complete(_provider(profile, client))


async def test_usage_and_cost_come_from_the_response_and_the_profile() -> None:
    profile = _profile("llm.notes", refusal_fallback="off")
    client = FakeAnthropicClient(
        anthropic_message(
            text=VALID,
            usage={
                "input_tokens": 1000,
                "output_tokens": 500,
                "cache_read_input_tokens": 2000,
                "cache_creation_input_tokens": 400,
            },
        )
    )

    result = await _complete(_provider(profile, client))

    assert result.usage.cache_read_input_tokens == 2000
    assert result.usage.cache_creation_input_tokens == 400
    # 1000 x $2 + 500 x $10 + 2000 x $0.10 (cache read) + 400 x $2.50 (write, 1.25x)
    assert result.cost_usd == pytest.approx((2000 + 5000 + 200 + 1000) / 1_000_000)
    assert result.provider == "anthropic"
    assert result.profile_key == "anthropic/claude-sonnet-5-5"
    assert result.prompt == PROMPT
    assert result.stop_reason == "end_turn"
    assert result.latency_seconds >= 0
