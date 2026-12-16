"""The structured-completion loop every backend shares: render the prompt,
run one provider attempt, validate the output against the schema, and on a
validation failure run exactly one guided retry with the errors appended
(execution plan D1). Backends supply only the attempt function; they raise
for refusal and truncation themselves, after checking the stop reason and
before handing back any output to parse.
"""

import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from percival.aimodels import LLMProfile
from percival.llm.base import LLMResult, LLMSchemaValidationError, LLMUsage, estimate_cost_usd
from percival.llm.prompts import PromptRef, RenderedPrompt, render_guided_retry, render_prompt

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 2  # the first try plus one guided retry
NO_OUTPUT_ERROR = "no structured output was returned"


@dataclass(frozen=True)
class Attempt:
    """What one provider round trip produced. `payload` is the structured
    output as JSON text, an already-decoded object (tool input), or a model
    instance the SDK already parsed; None when the reply carried none."""

    payload: str | Mapping[str, Any] | BaseModel | None
    stop_reason: str | None
    served_model: str
    usage: LLMUsage
    fallback_used: bool = False
    request_id: str | None = None
    # Set when the SDK's own parse helper rejected the output.
    validation_error: ValidationError | None = None


AttemptFn = Callable[[RenderedPrompt, int], Awaitable[Attempt]]


def _error_lines(exc: ValidationError) -> list[str]:
    # Locations and messages only: the values may be PHI.
    lines = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(part) for part in err["loc"]) or "(root)"
        lines.append(f"{loc}: {err['msg']}")
    return lines


def validate_payload[T: BaseModel](
    attempt: Attempt, schema: type[T]
) -> tuple[T | None, list[str]]:
    """(validated output, []) or (None, readable error lines)."""
    if attempt.validation_error is not None:
        return None, _error_lines(attempt.validation_error)
    payload = attempt.payload
    if payload is None:
        return None, [NO_OUTPUT_ERROR]
    try:
        if isinstance(payload, schema):
            return payload, []
        if isinstance(payload, BaseModel):
            return schema.model_validate(payload.model_dump()), []
        if isinstance(payload, str):
            return schema.model_validate_json(payload), []
        return schema.model_validate(dict(payload)), []
    except ValidationError as exc:
        return None, _error_lines(exc)


def _previous_answer(attempt: Attempt) -> str | None:
    payload = attempt.payload
    if payload is None:
        return None
    if isinstance(payload, str):
        return payload
    if isinstance(payload, BaseModel):
        return payload.model_dump_json()
    return json.dumps(dict(payload), ensure_ascii=False, default=str)


async def run_structured[T: BaseModel](
    *,
    provider_name: str,
    profile: LLMProfile,
    prompt: PromptRef,
    variables: Mapping[str, Any],
    schema: type[T],
    attempt: AttemptFn,
) -> LLMResult[T]:
    rendered = render_prompt(prompt, variables)  # PromptError before any call
    started = time.perf_counter()
    usage = LLMUsage()
    current = rendered
    errors: list[str] = []
    for number in range(1, MAX_ATTEMPTS + 1):
        outcome = await attempt(current, number)
        usage = usage + outcome.usage
        output, errors = validate_payload(outcome, schema)
        if output is not None:
            if outcome.fallback_used:
                logger.warning(
                    "LLM refusal fallback served %s (requested %s; profile %s, prompt %s)",
                    outcome.served_model,
                    profile.model,
                    profile.key,
                    prompt,
                )
            return LLMResult(
                output=output,
                provider=provider_name,
                model=outcome.served_model,
                requested_model=profile.model,
                profile_key=profile.key,
                prompt=prompt,
                stop_reason=outcome.stop_reason,
                usage=usage,
                latency_seconds=time.perf_counter() - started,
                cost_usd=estimate_cost_usd(usage, profile),
                attempts=number,
                fallback_used=outcome.fallback_used,
                request_id=outcome.request_id,
            )
        logger.warning(
            "LLM output failed schema validation (attempt %d of %d; provider %s, profile %s, "
            "prompt %s, schema %s): %d error(s)%s",
            number,
            MAX_ATTEMPTS,
            provider_name,
            profile.key,
            prompt,
            schema.__name__,
            len(errors),
            "; retrying with the errors appended" if number < MAX_ATTEMPTS else "",
        )
        current = render_guided_retry(
            rendered, errors=errors, previous_answer=_previous_answer(outcome)
        )

    raise LLMSchemaValidationError(
        f"{provider_name} output for prompt {prompt} did not validate against "
        f"{schema.__name__} after {MAX_ATTEMPTS} attempts: {'; '.join(errors[:5])}",
        errors=errors,
        provider=provider_name,
        profile_key=profile.key,
        model=profile.model,
        prompt=prompt,
    )
