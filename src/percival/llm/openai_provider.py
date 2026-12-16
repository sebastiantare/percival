"""OpenAI LLM backend (parity / dev cross-checking) -- docs/plans/
2026-11-22-v1-plan.md WP1 and V6.

Uses the installed SDK's structured-output parse helper,
`chat.completions.parse` (openai 2.46; the Responses API's
`responses.parse` also exists, but Chat Completions is the surface every
OpenAI chat model and most compatible endpoints share). The default catalog
ships OpenAI LLM profiles that no role points at by default -- this backend
serves any profile with provider = "openai" once a role is pointed at it
(PERCIVAL_MODEL_ROLES). Profile mapping:

- structured_output "json_schema": response_format = the Pydantic schema
  (the SDK sends it as a strict json_schema and parses the reply).
  "strict_tool" / "forced_tool": one strict function tool built with
  pydantic_function_tool, tool_choice "auto" or forced to that function.
- effort -> reasoning_effort when set (leave it unset for models without
  reasoning); `thinking` has no Chat Completions equivalent and is ignored.
- sampling_params false: temperature is never sent; true with a
  `temperature` sends it.
- max_output_tokens -> max_completion_tokens; store=False on every call.
- refusal_fallback has no OpenAI equivalent; the registry's startup check
  rejects "default" on an OpenAI profile.

Stop reasons: finish_reason "length" (the SDK raises LengthFinishReasonError)
-> LLMTruncatedError; "content_filter" or a message.refusal ->
LLMRefusalError. When the parse helper itself rejects the output (Pydantic
constraints the strict schema cannot express) the attempt counts as a
validation failure and gets the guided retry; that attempt's token usage is
lost with the response the helper discarded.
"""

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

import openai
from openai import AsyncOpenAI, Omit, omit, pydantic_function_tool
from pydantic import BaseModel, ValidationError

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

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionToolChoiceOptionParam
from percival.llm.prompts import PromptRef, RenderedPrompt, tool_submission_instruction
from percival.llm.structured import Attempt, run_structured

logger = logging.getLogger(__name__)

PROVIDER_NAME: Final = "openai"
TOOL_NAME: Final = "submit_output"


class OpenAILLMProvider:
    """Implements llm.base.LLMProvider; obtain it through
    llm.registry.get_llm(role)."""

    name = PROVIDER_NAME

    def __init__(
        self, *, profile: LLMProfile, api_key: str | None = None, client: AsyncOpenAI | None = None
    ) -> None:
        self._profile = profile
        self._api_key = api_key
        self._client = client

    @property
    def profile(self) -> LLMProfile:
        return self._profile

    @property
    def model(self) -> str:
        return self._profile.model

    def _context(self, prompt: PromptRef) -> dict[str, Any]:
        return {
            "provider": PROVIDER_NAME,
            "profile_key": self._profile.key,
            "model": self._profile.model,
            "prompt": prompt,
        }

    def _get_client(self, prompt: PromptRef) -> AsyncOpenAI:
        if self._client is None:
            key = self._api_key or get_settings().openai_api_key
            if not key:
                raise LLMCredentialsError(
                    "OPENAI_API_KEY is not configured; the OpenAI LLM backend "
                    f"(profile {self._profile.key!r}) cannot make calls.",
                    **self._context(prompt),
                )
            self._client = AsyncOpenAI(api_key=key)
        return self._client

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

    async def _attempt(self, rendered: RenderedPrompt, schema: type[BaseModel]) -> Attempt:
        profile = self._profile
        client = self._get_client(rendered.ref)
        context = self._context(rendered.ref)
        label = f"OpenAI request (profile {profile.key!r}, prompt {rendered.ref})"

        tool_mode = profile.structured_output != "json_schema"
        system = rendered.system
        if tool_mode:
            instruction = tool_submission_instruction(TOOL_NAME)
            system = f"{system}\n\n{instruction}" if system.strip() else instruction
        tool_choice: ChatCompletionToolChoiceOptionParam | Omit = omit
        if profile.structured_output == "forced_tool":
            tool_choice = {"type": "function", "function": {"name": TOOL_NAME}}
        elif profile.structured_output == "strict_tool":
            tool_choice = "auto"
        messages: list[Any] = []
        if system.strip():
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": rendered.user})

        try:
            completion = await client.chat.completions.parse(
                model=profile.model,
                messages=messages,
                response_format=omit if tool_mode else schema,
                tools=[pydantic_function_tool(schema, name=TOOL_NAME)] if tool_mode else omit,
                tool_choice=tool_choice,
                max_completion_tokens=profile.max_output_tokens,
                reasoning_effort=profile.effort if profile.effort is not None else omit,
                temperature=(
                    profile.temperature
                    if profile.sampling_params and profile.temperature is not None
                    else omit
                ),
                store=False,
            )
        except openai.LengthFinishReasonError as exc:
            logger.warning(
                "OpenAI output truncated (profile %s, prompt %s, max_completion_tokens %d)",
                profile.key,
                rendered.ref,
                profile.max_output_tokens,
            )
            raise LLMTruncatedError(
                f"Output for prompt {rendered.ref} was cut off (finish_reason 'length', "
                f"max_completion_tokens {profile.max_output_tokens}).",
                **context,
            ) from exc
        except openai.ContentFilterFinishReasonError as exc:
            logger.warning(
                "OpenAI content filter stopped the reply (profile %s, prompt %s)",
                profile.key,
                rendered.ref,
            )
            raise LLMRefusalError(
                f"The provider's content filter stopped the reply to prompt {rendered.ref}.",
                category="content_filter",
                **context,
            ) from exc
        except ValidationError as exc:
            # The parse helper validated the reply and rejected it.
            return Attempt(
                payload=None,
                stop_reason=None,
                served_model=profile.model,
                usage=LLMUsage(),
                validation_error=exc,
            )
        except openai.RateLimitError as exc:
            raise LLMRateLimitError(
                f"{label} was rate limited or the account has no credits (HTTP 429): "
                f"{exc.message}",
                upstream_status=exc.status_code,
                **context,
            ) from exc
        except openai.AuthenticationError as exc:
            raise LLMCredentialsError(
                f"{label} was rejected: the configured OPENAI_API_KEY is invalid (HTTP 401).",
                upstream_status=exc.status_code,
                **context,
            ) from exc
        except openai.APIStatusError as exc:
            raise LLMProviderError(
                f"{label} failed with HTTP {exc.status_code}: {exc.message}",
                upstream_status=exc.status_code,
                **context,
            ) from exc
        except openai.APITimeoutError as exc:
            raise LLMTransportError(f"{label} timed out.", **context) from exc
        except openai.APIConnectionError as exc:
            raise LLMTransportError(f"{label} could not connect: {exc.message}", **context) from exc
        except openai.APIError as exc:
            raise LLMProviderError(f"{label} failed: {exc.message}", **context) from exc

        choice = completion.choices[0]
        message = choice.message
        if message.refusal:
            logger.warning(
                "OpenAI declined the request (profile %s, model %s, prompt %s)",
                profile.key,
                completion.model,
                rendered.ref,
            )
            raise LLMRefusalError(
                f"The model declined prompt {rendered.ref} (message.refusal set).", **context
            )

        payload: Any = None
        if tool_mode:
            for call in message.tool_calls or []:
                function = getattr(call, "function", None)
                if function is not None and function.name == TOOL_NAME:
                    payload = function.parsed_arguments
                    break
        else:
            payload = message.parsed

        usage = LLMUsage()
        if completion.usage is not None:
            details = completion.usage.prompt_tokens_details
            cached = (details.cached_tokens or 0) if details is not None else 0
            usage = LLMUsage(
                # prompt_tokens includes the cached ones; LLMUsage keeps them apart.
                input_tokens=max(completion.usage.prompt_tokens - cached, 0),
                output_tokens=completion.usage.completion_tokens,
                cache_read_input_tokens=cached,
            )
        return Attempt(
            payload=payload,
            stop_reason=choice.finish_reason,
            served_model=completion.model,
            usage=usage,
            request_id=getattr(completion, "_request_id", None),
        )
