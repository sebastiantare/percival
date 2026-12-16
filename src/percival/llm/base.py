"""LLM provider interface -- docs/plans/2026-11-22-v1-plan.md WP1; execution
plan D1.

One call shape for every backend: `complete_structured(prompt=, variables=,
schema=)` renders a registered prompt (percival.llm.prompts), asks the model
for output matching a Pydantic schema, validates it (one guided retry on a
validation failure) and returns an LLMResult carrying the parsed output plus
the provenance and accounting every stored artifact must record (plan
section 3.3 rule 5): provider, the model that actually answered, catalog
profile, prompt name and version, stop reason, token usage, latency and an
estimated cost from the profile's prices.

Callers never construct a provider: percival.llm.registry.get_llm(role)
resolves the role through the model catalog and builds the adapter
registered for the profile's provider. Adapters read their behaviour from
the profile's capability fields, never from the model name.

Every failure is an LLMProviderError (HTTP 502) whose subclass and `cause`
say what went wrong: refusal, truncation, schema validation, credentials,
rate limiting, transport, or another API error. Messages and details never
carry model output or prompt text (they may contain PHI).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, Protocol

from fastapi import status
from pydantic import BaseModel, ConfigDict

from percival.aimodels import LLMProfile
from percival.errors import PercivalError
from percival.llm.prompts import PromptRef

_TOKENS_PER_MTOK = 1_000_000

LLMErrorCause = Literal[
    "refusal",
    "truncated",
    "schema_validation",
    "credentials",
    "rate_limited",
    "transport",
    "api_error",
]


class LLMUsage(BaseModel):
    """Token counts for one call (summed over attempts when retried).
    `input_tokens` excludes cache reads and writes; `output_tokens` includes
    thinking tokens, which bill as output."""

    model_config = ConfigDict(frozen=True)

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    def __add__(self, other: "LLMUsage") -> "LLMUsage":
        return LLMUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            cache_creation_input_tokens=(
                self.cache_creation_input_tokens + other.cache_creation_input_tokens
            ),
        )

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens


def estimate_cost_usd(usage: LLMUsage, profile: LLMProfile) -> float:
    """USD estimate from the profile's per-million-token prices. When a
    server-side fallback served the call, the fallback model's own prices
    may differ; the estimate still uses the profile's."""
    return (
        usage.input_tokens * profile.price_in_per_mtok_usd
        + usage.output_tokens * profile.price_out_per_mtok_usd
        + usage.cache_read_input_tokens * profile.cache_read_price_per_mtok_usd
        + usage.cache_creation_input_tokens * profile.cache_write_price_per_mtok_usd
    ) / _TOKENS_PER_MTOK


@dataclass(frozen=True)
class LLMResult[T: BaseModel]:
    output: T
    provider: str
    # The model that actually answered (differs from requested_model when a
    # server-side refusal fallback served the call).
    model: str
    requested_model: str
    profile_key: str
    prompt: PromptRef
    stop_reason: str | None
    usage: LLMUsage
    latency_seconds: float
    cost_usd: float
    attempts: int = 1
    fallback_used: bool = False
    request_id: str | None = None

    @property
    def prompt_name(self) -> str:
        return self.prompt.name

    @property
    def prompt_version(self) -> int:
        return self.prompt.version

    def provenance(self) -> dict[str, Any]:
        """Everything except the output, JSON-safe -- what an artifact row
        stores next to the content it was generated with."""
        return {
            "provider": self.provider,
            "model": self.model,
            "requested_model": self.requested_model,
            "profile_key": self.profile_key,
            "prompt_name": self.prompt.name,
            "prompt_version": self.prompt.version,
            "stop_reason": self.stop_reason,
            "usage": self.usage.model_dump(),
            "latency_seconds": self.latency_seconds,
            "cost_usd": self.cost_usd,
            "attempts": self.attempts,
            "fallback_used": self.fallback_used,
            "request_id": self.request_id,
        }


class LLMProviderError(PercivalError):
    """Base for every LLM failure; on its own it means a non-2xx response
    from the provider that no subclass covers (cause "api_error")."""

    status_code = status.HTTP_502_BAD_GATEWAY
    code = "llm_provider_error"
    cause: ClassVar[LLMErrorCause] = "api_error"

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        profile_key: str | None = None,
        model: str | None = None,
        prompt: PromptRef | None = None,
        upstream_status: int | None = None,
    ) -> None:
        details: dict[str, Any] = {"cause": self.cause}
        if provider is not None:
            details["provider"] = provider
        if profile_key:
            details["profile"] = profile_key
        if prompt is not None:
            details["prompt"] = str(prompt)
        if upstream_status is not None:
            details["upstream_status"] = upstream_status
        super().__init__(message, details=details)
        self.provider = provider
        self.profile_key = profile_key
        self.model = model
        self.prompt = prompt
        self.upstream_status = upstream_status


class LLMRefusalError(LLMProviderError):
    """The model or the provider's safety classifier declined (stop reason
    "refusal"); no partial output is ever returned."""

    code = "llm_refusal"
    cause: ClassVar[LLMErrorCause] = "refusal"

    def __init__(self, message: str, *, category: str | None = None, **context: Any) -> None:
        super().__init__(message, **context)
        self.category = category
        if category is not None and self.details is not None:
            self.details["refusal_category"] = category


class LLMTruncatedError(LLMProviderError):
    """Output stopped at the token limit (stop reason "max_tokens") or the
    context window; a truncated answer is never parsed."""

    code = "llm_output_truncated"
    cause: ClassVar[LLMErrorCause] = "truncated"


class LLMSchemaValidationError(LLMProviderError):
    """The output failed schema validation, including after the one guided
    retry. `errors` lists field locations and messages, never values."""

    code = "llm_schema_validation_failed"
    cause: ClassVar[LLMErrorCause] = "schema_validation"

    def __init__(self, message: str, *, errors: list[str], **context: Any) -> None:
        super().__init__(message, **context)
        self.errors = errors
        if self.details is not None:
            self.details["errors"] = errors


class LLMCredentialsError(LLMProviderError):
    """No API key is configured for the provider, or the provider rejected
    the configured key."""

    code = "llm_credentials"
    cause: ClassVar[LLMErrorCause] = "credentials"


class LLMRateLimitError(LLMProviderError):
    """HTTP 429: rate limited, out of credits, or over a spend cap."""

    code = "llm_rate_limited"
    cause: ClassVar[LLMErrorCause] = "rate_limited"


class LLMTransportError(LLMProviderError):
    """No response: connection failure or timeout (after the SDK's own
    retries)."""

    code = "llm_transport_error"
    cause: ClassVar[LLMErrorCause] = "transport"


class LLMProvider(Protocol):
    name: str

    @property
    def profile(self) -> LLMProfile: ...

    @property
    def model(self) -> str: ...

    async def complete_structured[T: BaseModel](
        self, *, prompt: PromptRef, variables: Mapping[str, Any], schema: type[T]
    ) -> LLMResult[T]:
        """Renders `prompt` with `variables`, asks the model for output that
        validates against `schema`, and returns it with provenance and usage.
        Raises PromptError for a prompt/variables mismatch (before any call)
        and LLMProviderError (a subclass naming the cause) for everything
        the provider does wrong."""
        ...
