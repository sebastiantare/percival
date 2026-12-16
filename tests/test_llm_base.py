"""LLM interface pieces (percival.llm.base): usage arithmetic, cost estimate
from the profile's prices, error classes and the result's provenance."""

import pytest

from percival.aimodels import LLMProfile, LLMRole, load_catalog, resolve_llm
from percival.config import Settings
from percival.errors import PercivalError
from percival.llm.base import (
    LLMCredentialsError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMResult,
    LLMSchemaValidationError,
    LLMTransportError,
    LLMTruncatedError,
    LLMUsage,
    estimate_cost_usd,
)
from percival.llm.prompts import SMOKE_PROMPT, SmokeReply
from tests.llm_fakes import openai_profile


def _profile(role: LLMRole) -> LLMProfile:
    return resolve_llm(role, load_catalog(Settings()))


def test_usage_adds_up_across_attempts() -> None:
    total = LLMUsage(input_tokens=10, output_tokens=2, cache_read_input_tokens=5) + LLMUsage(
        input_tokens=1, output_tokens=1, cache_creation_input_tokens=7
    )

    assert total == LLMUsage(
        input_tokens=11, output_tokens=3, cache_read_input_tokens=5, cache_creation_input_tokens=7
    )
    assert total.total_input_tokens == 23


def test_cost_from_input_and_output_prices() -> None:
    usage = LLMUsage(input_tokens=1_000_000, output_tokens=1_000_000)

    assert estimate_cost_usd(usage, _profile("llm.classifier")) == pytest.approx(0.10 + 0.50)
    assert estimate_cost_usd(usage, _profile("llm.extractor")) == pytest.approx(2.0 + 10.0)
    assert estimate_cost_usd(usage, _profile("llm.prediagnosis")) == pytest.approx(4.0 + 20.0)


def test_cache_prices_use_the_profile_or_the_default_factors() -> None:
    usage = LLMUsage(cache_read_input_tokens=1_000_000, cache_creation_input_tokens=1_000_000)

    # Sonnet 5.5 states its cache-read price ($0.10); writes default to 1.25x $2.
    assert estimate_cost_usd(usage, _profile("llm.extractor")) == pytest.approx(0.10 + 2.50)
    # Opus 5.5 states neither: 0.1x and 1.25x of $4.
    assert estimate_cost_usd(usage, _profile("llm.prediagnosis")) == pytest.approx(0.40 + 5.0)
    explicit = openai_profile(price_cache_read_per_mtok_usd=0.5, price_cache_write_per_mtok_usd=0)
    assert estimate_cost_usd(usage, explicit) == pytest.approx(0.5)


def test_a_typical_consult_call_costs_cents() -> None:
    # 6K tokens of transcript in, 2K out (thinking included) on the extractor.
    usage = LLMUsage(input_tokens=6000, output_tokens=2000)

    assert estimate_cost_usd(usage, _profile("llm.extractor")) == pytest.approx(0.032)


@pytest.mark.parametrize(
    ("cls", "cause", "code"),
    [
        (LLMProviderError, "api_error", "llm_provider_error"),
        (LLMRefusalError, "refusal", "llm_refusal"),
        (LLMTruncatedError, "truncated", "llm_output_truncated"),
        (LLMCredentialsError, "credentials", "llm_credentials"),
        (LLMRateLimitError, "rate_limited", "llm_rate_limited"),
        (LLMTransportError, "transport", "llm_transport_error"),
    ],
)
def test_error_classes_carry_a_cause_and_render_as_502(
    cls: type[LLMProviderError], cause: str, code: str
) -> None:
    error = cls(
        "boom",
        provider="anthropic",
        profile_key="anthropic/x",
        prompt=SMOKE_PROMPT,
        upstream_status=418,
    )

    assert isinstance(error, PercivalError)
    assert isinstance(error, LLMProviderError)
    assert error.status_code == 502
    assert (error.cause, error.code) == (cause, code)
    assert error.details == {
        "cause": cause,
        "provider": "anthropic",
        "profile": "anthropic/x",
        "prompt": "percival.smoke@v1",
        "upstream_status": 418,
    }


def test_schema_error_lists_errors_without_values() -> None:
    error = LLMSchemaValidationError("bad", errors=["score: Field required"], provider="fake")

    assert error.cause == "schema_validation"
    assert error.details is not None and error.details["errors"] == ["score: Field required"]


def test_result_provenance_is_everything_but_the_output() -> None:
    result = LLMResult(
        output=SmokeReply(ok=True, echo="x"),
        provider="anthropic",
        model="served",
        requested_model="requested",
        profile_key="anthropic/requested",
        prompt=SMOKE_PROMPT,
        stop_reason="end_turn",
        usage=LLMUsage(input_tokens=3, output_tokens=4),
        latency_seconds=0.5,
        cost_usd=0.001,
        attempts=2,
        fallback_used=True,
        request_id="req_1",
    )

    assert (result.prompt_name, result.prompt_version) == ("percival.smoke", 1)
    assert result.provenance() == {
        "provider": "anthropic",
        "model": "served",
        "requested_model": "requested",
        "profile_key": "anthropic/requested",
        "prompt_name": "percival.smoke",
        "prompt_version": 1,
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 3,
            "output_tokens": 4,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
        "latency_seconds": 0.5,
        "cost_usd": 0.001,
        "attempts": 2,
        "fallback_used": True,
        "request_id": "req_1",
    }
