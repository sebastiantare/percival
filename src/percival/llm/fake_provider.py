"""Deterministic LLM backend for tests and demos -- docs/plans/
2026-11-22-v1-plan.md WP1 and V6.

Outputs are scripted per prompt name. Each attempt (the guided retry is a
second attempt) takes the next scripted entry for its prompt; the last entry
then repeats, so a single scripted output serves every call. An entry is:

- a Pydantic model instance, a dict, or a JSON string -- validated against
  the requested schema exactly as a real reply would be (an invalid one
  triggers the real guided retry, so "invalid then valid" is just two
  entries);
- FakeRefusal(category) or FakeTruncation() -- the provider declining or
  running out of tokens, raised as LLMRefusalError / LLMTruncatedError;
- a callable taking the FakeCall and returning any of the above, for
  outputs that depend on the variables.

Every attempt is recorded in `calls` (prompt, variables, rendered text,
schema, attempt number). Usage is a fixed LLMUsage when given, otherwise a
deterministic estimate (four characters per token); cost comes from the
profile's prices, which are zero on the default fake profile.

Substitute it for pipeline roles with llm.registry.override_llm(fake).
"""

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from pydantic import BaseModel

from percival.aimodels import LLMProfile
from percival.llm.base import LLMRefusalError, LLMResult, LLMTruncatedError, LLMUsage
from percival.llm.prompts import PromptRef, RenderedPrompt
from percival.llm.structured import Attempt, run_structured

PROVIDER_NAME: Final = "fake"

DEFAULT_FAKE_PROFILE = LLMProfile(
    key="fake/scripted",
    provider=PROVIDER_NAME,
    model="fake-scripted",
    structured_output="json_schema",
    sampling_params=False,
    thinking="none",
    max_output_tokens=16000,
    price_in_per_mtok_usd=0.0,
    price_out_per_mtok_usd=0.0,
)


@dataclass(frozen=True)
class FakeRefusal:
    category: str | None = None


@dataclass(frozen=True)
class FakeTruncation:
    pass


@dataclass(frozen=True)
class FakeCall:
    prompt: PromptRef
    variables: Mapping[str, Any]
    schema: type[BaseModel]
    system: str
    user: str
    attempt: int


FakeOutput = BaseModel | Mapping[str, Any] | str | FakeRefusal | FakeTruncation
ScriptEntry = FakeOutput | Callable[[FakeCall], FakeOutput]


def _as_entries(value: ScriptEntry | Sequence[ScriptEntry]) -> list[ScriptEntry]:
    if isinstance(value, list | tuple):
        return list(value)
    return [value]  # type: ignore[list-item]  # str/Mapping are entries, not sequences of them


def _estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 4)


class FakeLLMProvider:
    """Implements llm.base.LLMProvider without any network."""

    name = PROVIDER_NAME

    def __init__(
        self,
        scripts: Mapping[str, ScriptEntry | Sequence[ScriptEntry]] | None = None,
        *,
        profile: LLMProfile | None = None,
        usage: LLMUsage | None = None,
        served_model: str | None = None,
    ) -> None:
        self._profile = profile if profile is not None else DEFAULT_FAKE_PROFILE
        self._usage = usage
        self._served_model = served_model
        self._scripts: dict[str, list[ScriptEntry]] = {
            name: _as_entries(value) for name, value in (scripts or {}).items()
        }
        self.calls: list[FakeCall] = []

    @property
    def profile(self) -> LLMProfile:
        return self._profile

    @property
    def model(self) -> str:
        return self._profile.model

    def script(self, prompt_name: str, *entries: ScriptEntry) -> "FakeLLMProvider":
        """Replaces the scripted outputs for `prompt_name` (in attempt order;
        the last one repeats)."""
        if not entries:
            raise ValueError("script() needs at least one entry")
        self._scripts[prompt_name] = list(entries)
        return self

    def calls_for(self, prompt_name: str) -> list[FakeCall]:
        return [call for call in self.calls if call.prompt.name == prompt_name]

    def _next_entry(self, prompt: PromptRef) -> ScriptEntry:
        queue = self._scripts.get(prompt.name)
        if not queue:
            scripted = ", ".join(sorted(self._scripts)) or "none"
            raise LookupError(
                f"FakeLLMProvider has no scripted output for prompt {prompt.name!r} "
                f"(scripted prompts: {scripted}). Use .script(name, output)."
            )
        return queue.pop(0) if len(queue) > 1 else queue[0]

    async def complete_structured[T: BaseModel](
        self, *, prompt: PromptRef, variables: Mapping[str, Any], schema: type[T]
    ) -> LLMResult[T]:
        async def attempt(rendered: RenderedPrompt, number: int) -> Attempt:
            call = FakeCall(
                prompt=prompt,
                variables=dict(variables),
                schema=schema,
                system=rendered.system,
                user=rendered.user,
                attempt=number,
            )
            self.calls.append(call)
            entry = self._next_entry(prompt)
            output = entry(call) if callable(entry) else entry
            context: dict[str, Any] = {
                "provider": PROVIDER_NAME,
                "profile_key": self._profile.key,
                "model": self._profile.model,
                "prompt": prompt,
            }
            if isinstance(output, FakeRefusal):
                raise LLMRefusalError(
                    f"The fake model declined prompt {prompt} (scripted refusal).",
                    category=output.category,
                    **context,
                )
            if isinstance(output, FakeTruncation):
                raise LLMTruncatedError(
                    f"Output for prompt {prompt} was cut off (scripted truncation).", **context
                )
            if isinstance(output, BaseModel):
                text = output.model_dump_json()
            elif isinstance(output, str):
                text = output
            else:
                text = json.dumps(dict(output), ensure_ascii=False, default=str)
            usage = self._usage or LLMUsage(
                input_tokens=_estimate_tokens(rendered.system + rendered.user),
                output_tokens=_estimate_tokens(text),
            )
            return Attempt(
                payload=output,
                stop_reason="end_turn",
                served_model=self._served_model or self._profile.model,
                usage=usage,
                fallback_used=self._served_model is not None
                and self._served_model != self._profile.model,
            )

        return await run_structured(
            provider_name=PROVIDER_NAME,
            profile=self._profile,
            prompt=prompt,
            variables=variables,
            schema=schema,
            attempt=attempt,
        )
