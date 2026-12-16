"""Anthropic LLM backend -- docs/plans/2026-11-22-v1-plan.md WP1; execution
plan D1 ("API rules for these models" are binding here).

Every request field comes from the catalog profile, never from the model
name:

- structured_output "json_schema": native structured outputs,
  output_config.format = {"type": "json_schema", "schema": ...} built from
  the Pydantic schema with the SDK's transform_schema (strict-compatible:
  additionalProperties false, unsupported constraints moved into
  descriptions -- Pydantic still enforces them when the reply is validated).
  "strict_tool": one tool with strict = true and tool_choice auto, plus an
  instruction to call it (auto does not guarantee a call; a reply without
  one counts as a validation failure and gets the guided retry).
  "forced_tool": the same tool, tool_choice forced -- only for models that
  still accept a forced tool_choice (the 5.5 Sonnet/Opus tiers return 400).
- sampling_params false: temperature / top_p / top_k are never sent (the
  installed SDK has no typed sampling arguments at all; a profile that
  allows them and sets `temperature` sends it through extra_body).
- effort: always sent as output_config.effort when the profile sets it.
- thinking: {"type": <profile.thinking>} unless the profile says "none";
  never budget_tokens, never an assistant prefill (the conversation is one
  user turn; the guided retry re-sends that turn with the errors appended).
- max_tokens: profile.max_output_tokens (thinking counts toward it).
- refusal_fallback "default": the beta Messages endpoint with
  betas=[server-side-fallback-2026-07-01] and fallbacks="default"; the
  result records the model that actually answered (response.model) and
  whether a fallback ran (a fallback_message entry in usage.iterations).

The stop reason is checked before any content is read: "refusal" raises
LLMRefusalError, "max_tokens" / "model_context_window_exceeded" raise
LLMTruncatedError. SDK exceptions map most-specific-first onto the
LLMProviderError subclasses.

Credentials: ANTHROPIC_API_KEY (Settings.anthropic_api_key), optional
ANTHROPIC_BASE_URL for an Anthropic-compatible dev endpoint. The client is
built at the first call, so the API boots without the key and a missing key
fails that call with LLMCredentialsError.
"""

import logging
from collections.abc import Mapping
from typing import Any, Final

import anthropic
from anthropic import AsyncAnthropic, transform_schema
from anthropic.types import Message
from anthropic.types.beta import BetaMessage
from pydantic import BaseModel

from percival.aimodels import LLMProfile
from percival.config import get_settings
from percival.llm.base import (
    LLMCredentialsError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMResult,
    LLMTransportError,
    LLMTruncatedError,
    LLMUsage,
)
from percival.llm.prompts import PromptRef, RenderedPrompt, tool_submission_instruction
from percival.llm.structured import Attempt, run_structured

logger = logging.getLogger(__name__)

PROVIDER_NAME: Final = "anthropic"
TOOL_NAME: Final = "submit_output"
REFUSAL_FALLBACK_BETA: Final = "server-side-fallback-2026-07-01"
TRUNCATION_STOP_REASONS: Final = frozenset({"max_tokens", "model_context_window_exceeded"})


def build_request(
    profile: LLMProfile, rendered: RenderedPrompt, schema: type[BaseModel]
) -> dict[str, Any]:
    """The Messages API request body for one attempt (without the fallback
    fields, which only the beta endpoint takes)."""
    json_schema = transform_schema(schema)
    system = rendered.system
    body: dict[str, Any] = {
        "model": profile.model,
        "max_tokens": profile.max_output_tokens,
        "messages": [{"role": "user", "content": rendered.user}],
    }

    output_config: dict[str, Any] = {}
    if profile.effort is not None:
        output_config["effort"] = profile.effort
    if profile.structured_output == "json_schema":
        output_config["format"] = {"type": "json_schema", "schema": json_schema}
    else:
        body["tools"] = [
            {
                "name": TOOL_NAME,
                "description": (schema.__doc__ or "").strip()
                or f"Submit the result as a {schema.__name__} object.",
                "input_schema": json_schema,
                "strict": True,
            }
        ]
        body["tool_choice"] = (
            {"type": "tool", "name": TOOL_NAME}
            if profile.structured_output == "forced_tool"
            else {"type": "auto"}
        )
        instruction = tool_submission_instruction(TOOL_NAME)
        system = f"{system}\n\n{instruction}" if system.strip() else instruction
    if output_config:
        body["output_config"] = output_config
    if system.strip():
        body["system"] = system
    if profile.thinking != "none":
        body["thinking"] = {"type": profile.thinking}
    if profile.sampling_params and profile.temperature is not None:
        body["extra_body"] = {"temperature": profile.temperature}
    return body


def _usage(response: Message | BetaMessage) -> tuple[LLMUsage, bool]:
    """(usage, whether a fallback model ran). With server-side fallback the
    per-attempt usage in usage.iterations is the source of truth and the
    top-level usage covers only the attempt that answered; every attempt is
    counted (a decline before any output may not actually be billed, so
    this errs high)."""
    iterations = getattr(response.usage, "iterations", None) or []
    attempts = [it for it in iterations if it.type in ("message", "fallback_message")]
    fallback_used = any(it.type == "fallback_message" for it in attempts)
    sources: list[Any] = attempts or [response.usage]
    return (
        LLMUsage(
            input_tokens=sum(s.input_tokens or 0 for s in sources),
            output_tokens=sum(s.output_tokens or 0 for s in sources),
            cache_read_input_tokens=sum(s.cache_read_input_tokens or 0 for s in sources),
            cache_creation_input_tokens=sum(s.cache_creation_input_tokens or 0 for s in sources),
        ),
        fallback_used,
    )


class AnthropicLLMProvider:
    """Implements llm.base.LLMProvider; obtain it through
    llm.registry.get_llm(role)."""

    name = PROVIDER_NAME

    def __init__(
        self,
        *,
        profile: LLMProfile,
        api_key: str | None = None,
        base_url: str | None = None,
        client: AsyncAnthropic | None = None,
    ) -> None:
        self._profile = profile
        self._api_key = api_key
        self._base_url = base_url
        self._client = client

    @property
    def profile(self) -> LLMProfile:
        return self._profile

    @property
    def model(self) -> str:
        return self._profile.model

    def _get_client(self, prompt: PromptRef) -> AsyncAnthropic:
        if self._client is None:
            settings = get_settings()
            key = self._api_key or settings.anthropic_api_key
            if not key:
                raise LLMCredentialsError(
                    "ANTHROPIC_API_KEY is not configured; the Anthropic LLM backend "
                    f"(profile {self._profile.key!r}) cannot make calls.",
                    **self._context(prompt),
                )
            self._client = AsyncAnthropic(
                api_key=key, base_url=self._base_url or settings.anthropic_base_url or None
            )
        return self._client

    def _context(self, prompt: PromptRef) -> dict[str, Any]:
        return {
            "provider": PROVIDER_NAME,
            "profile_key": self._profile.key,
            "model": self._profile.model,
            "prompt": prompt,
        }

    async def complete_structured[T: BaseModel](
        self, *, prompt: PromptRef, variables: Mapping[str, Any], schema: type[T]
    ) -> LLMResult[T]:
        async def attempt(rendered: RenderedPrompt, number: int) -> Attempt:
            return await self._attempt(rendered, schema)

        return await run_structured(
            provider_name=PROVIDER_NAME,
            profile=self._profile,
            prompt=prompt,
            variables=variables,
            schema=schema,
            attempt=attempt,
        )

    async def _send(self, body: dict[str, Any], prompt: PromptRef) -> Message | BetaMessage:
        client = self._get_client(prompt)
        context = self._context(prompt)
        label = f"Anthropic request (profile {self._profile.key!r}, prompt {prompt})"
        response: Message | BetaMessage
        try:
            if self._profile.refusal_fallback == "default":
                response = await client.beta.messages.create(
                    **body, betas=[REFUSAL_FALLBACK_BETA], fallbacks="default"
                )
            else:
                response = await client.messages.create(**body)
        except anthropic.RateLimitError as exc:
            raise LLMRateLimitError(
                f"{label} was rate limited or is over its spend limit (HTTP 429): {exc.message}",
                upstream_status=exc.status_code,
                **context,
            ) from exc
        except anthropic.AuthenticationError as exc:
            raise LLMCredentialsError(
                f"{label} was rejected: the configured ANTHROPIC_API_KEY is invalid (HTTP 401).",
                upstream_status=exc.status_code,
                **context,
            ) from exc
        except anthropic.APIStatusError as exc:
            raise LLMProviderError(
                f"{label} failed with HTTP {exc.status_code}: {exc.message}",
                upstream_status=exc.status_code,
                **context,
            ) from exc
        except anthropic.APITimeoutError as exc:
            raise LLMTransportError(f"{label} timed out.", **context) from exc
        except anthropic.APIConnectionError as exc:
            raise LLMTransportError(f"{label} could not connect: {exc.message}", **context) from exc
        except anthropic.APIError as exc:
            raise LLMProviderError(f"{label} failed: {exc.message}", **context) from exc
        return response

    async def _attempt(self, rendered: RenderedPrompt, schema: type[BaseModel]) -> Attempt:
        body = build_request(self._profile, rendered, schema)
        response = await self._send(body, rendered.ref)
        context = self._context(rendered.ref)

        # The stop reason first: a refusal or a truncated reply is never parsed.
        if response.stop_reason == "refusal":
            category = getattr(response.stop_details, "category", None)
            logger.warning(
                "Anthropic declined the request (profile %s, model %s, prompt %s, category %s)",
                self._profile.key,
                response.model,
                rendered.ref,
                category,
            )
            raise LLMRefusalError(
                f"The model declined prompt {rendered.ref} (stop_reason 'refusal', "
                f"category {category or 'unspecified'}).",
                category=category,
                **context,
            )
        if response.stop_reason in TRUNCATION_STOP_REASONS:
            logger.warning(
                "Anthropic output truncated (profile %s, prompt %s, stop_reason %s, "
                "max_tokens %d)",
                self._profile.key,
                rendered.ref,
                response.stop_reason,
                self._profile.max_output_tokens,
            )
            raise LLMTruncatedError(
                f"Output for prompt {rendered.ref} was cut off (stop_reason "
                f"{response.stop_reason!r}, max_tokens {self._profile.max_output_tokens}).",
                **context,
            )

        payload: str | Mapping[str, Any] | None = None
        if self._profile.structured_output == "json_schema":
            texts = [block.text for block in response.content if block.type == "text"]
            payload = "".join(texts) if texts else None
        else:
            for block in response.content:
                if block.type == "tool_use" and block.name == TOOL_NAME:
                    payload = block.input
                    break

        usage, fallback_used = _usage(response)
        return Attempt(
            payload=payload,
            stop_reason=response.stop_reason,
            served_model=response.model,
            usage=usage,
            fallback_used=fallback_used,
            request_id=getattr(response, "_request_id", None),
        )
