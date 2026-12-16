"""Fake LLM backend (percival.llm.fake_provider): scripted outputs per prompt,
call recording, simulated refusal / truncation, and the real guided retry
for invalid-then-valid output."""

from typing import Any

import pytest
from pydantic import BaseModel

from percival.aimodels import load_catalog, resolve_llm
from percival.config import Settings
from percival.llm.base import (
    LLMRefusalError,
    LLMSchemaValidationError,
    LLMTruncatedError,
    LLMUsage,
)
from percival.llm.fake_provider import (
    DEFAULT_FAKE_PROFILE,
    FakeCall,
    FakeLLMProvider,
    FakeRefusal,
    FakeTruncation,
)
from percival.llm.prompts import PromptError, register_prompt


class Summary(BaseModel):
    title: str
    word_count: int


PROMPT = register_prompt(
    "tests.fake.summary", 1, system="Summarize.", user="Text: ${text}\nLanguage: ${language}"
)
OTHER = register_prompt("tests.fake.other", 1, system="", user="Echo ${word}")
VARIABLES = {"text": "Dolor torácico de dos horas.", "language": "es"}


async def _summarize(fake: FakeLLMProvider, **variables: Any) -> Any:
    return await fake.complete_structured(
        prompt=PROMPT, variables={**VARIABLES, **variables}, schema=Summary
    )


async def test_fixed_output_is_returned_and_the_call_recorded() -> None:
    fake = FakeLLMProvider({"tests.fake.summary": Summary(title="Dolor", word_count=5)})

    result = await _summarize(fake)

    assert result.output == Summary(title="Dolor", word_count=5)
    assert (result.provider, result.model, result.profile_key) == (
        "fake",
        "fake-scripted",
        "fake/scripted",
    )
    assert result.prompt == PROMPT
    assert result.attempts == 1
    assert result.cost_usd == 0.0
    (call,) = fake.calls
    assert call.prompt == PROMPT
    assert call.variables == VARIABLES
    assert call.schema is Summary
    assert call.system == "Summarize."
    assert call.user == "Text: Dolor torácico de dos horas.\nLanguage: es"
    assert call.attempt == 1


async def test_dict_and_json_string_outputs_are_validated_like_a_real_reply() -> None:
    fake = FakeLLMProvider(
        {
            "tests.fake.summary": {"title": "A", "word_count": 1},
            "tests.fake.other": '{"title": "B", "word_count": 2}',
        }
    )

    first = await _summarize(fake)
    second = await fake.complete_structured(
        prompt=OTHER, variables={"word": "x"}, schema=Summary
    )

    assert first.output == Summary(title="A", word_count=1)
    assert second.output == Summary(title="B", word_count=2)


async def test_callable_output_sees_the_call() -> None:
    def respond(call: FakeCall) -> dict[str, Any]:
        text = str(call.variables["text"])
        return {"title": text[:5], "word_count": len(text.split())}

    fake = FakeLLMProvider().script("tests.fake.summary", respond)

    result = await _summarize(fake, text="uno dos tres")

    assert result.output == Summary(title="uno d", word_count=3)


async def test_scripted_refusal_and_truncation_raise() -> None:
    fake = FakeLLMProvider(
        {"tests.fake.summary": FakeRefusal(category="bio"), "tests.fake.other": FakeTruncation()}
    )

    with pytest.raises(LLMRefusalError) as refused:
        await _summarize(fake)
    with pytest.raises(LLMTruncatedError):
        await fake.complete_structured(prompt=OTHER, variables={"word": "x"}, schema=Summary)

    assert refused.value.category == "bio"
    assert refused.value.provider == "fake"


async def test_invalid_then_valid_runs_the_real_guided_retry() -> None:
    fake = FakeLLMProvider().script(
        "tests.fake.summary",
        {"title": "A", "word_count": "many"},
        Summary(title="A", word_count=4),
    )

    result = await _summarize(fake)

    assert result.output.word_count == 4
    assert result.attempts == 2
    first, second = fake.calls
    assert (first.attempt, second.attempt) == (1, 2)
    assert "did not pass validation" in second.user
    assert "word_count:" in second.user
    assert second.user.startswith(first.user)


async def test_invalid_twice_raises_schema_validation_error() -> None:
    fake = FakeLLMProvider({"tests.fake.summary": {"title": "A"}})

    with pytest.raises(LLMSchemaValidationError) as excinfo:
        await _summarize(fake)

    assert len(fake.calls) == 2
    assert any("word_count" in line for line in excinfo.value.errors)


async def test_entries_are_consumed_in_order_and_the_last_repeats() -> None:
    fake = FakeLLMProvider(
        {
            "tests.fake.summary": [
                Summary(title="first", word_count=1),
                Summary(title="second", word_count=2),
            ]
        }
    )

    titles = [(await _summarize(fake)).output.title for _ in range(3)]

    assert titles == ["first", "second", "second"]
    assert len(fake.calls_for("tests.fake.summary")) == 3


async def test_unscripted_prompt_names_the_prompt() -> None:
    fake = FakeLLMProvider({"tests.fake.other": {"title": "x", "word_count": 0}})

    with pytest.raises(LookupError, match="tests.fake.summary"):
        await _summarize(fake)


async def test_missing_variable_fails_before_any_call() -> None:
    fake = FakeLLMProvider({"tests.fake.summary": Summary(title="x", word_count=0)})

    with pytest.raises(PromptError, match="language"):
        await fake.complete_structured(prompt=PROMPT, variables={"text": "x"}, schema=Summary)

    assert fake.calls == []


async def test_cost_uses_the_given_profile_and_fixed_usage() -> None:
    sonnet = resolve_llm("llm.extractor", load_catalog(Settings()))
    fake = FakeLLMProvider(
        {"tests.fake.summary": Summary(title="x", word_count=0)},
        profile=sonnet,
        usage=LLMUsage(input_tokens=1000, output_tokens=500),
    )

    result = await _summarize(fake)

    assert result.model == sonnet.model
    assert result.profile_key == sonnet.key
    assert result.cost_usd == pytest.approx((1000 * 2.0 + 500 * 10.0) / 1_000_000)


async def test_default_usage_is_a_deterministic_estimate() -> None:
    fake = FakeLLMProvider({"tests.fake.summary": Summary(title="x", word_count=0)})

    first = await _summarize(fake)
    second = await _summarize(fake)

    assert first.usage == second.usage
    assert first.usage.input_tokens > 0 and first.usage.output_tokens > 0


async def test_served_model_override_simulates_a_fallback() -> None:
    fake = FakeLLMProvider(
        {"tests.fake.summary": Summary(title="x", word_count=0)}, served_model="other-model"
    )

    result = await _summarize(fake)

    assert result.model == "other-model"
    assert result.requested_model == DEFAULT_FAKE_PROFILE.model
    assert result.fallback_used is True
