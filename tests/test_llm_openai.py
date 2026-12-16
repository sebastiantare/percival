"""OpenAI LLM backend (percival.llm.openai_provider) against a mocked SDK
client: chat.completions.parse request construction, refusal / truncation,
the guided retry after the parse helper rejects output, usage
normalization, exception mapping and credentials. No network."""

from typing import Any, Literal

import openai
import pytest
from openai import omit
from pydantic import BaseModel, Field, ValidationError

from percival.config import Settings
from percival.llm import openai_provider
from percival.llm.base import (
    LLMCredentialsError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMTransportError,
    LLMTruncatedError,
)
from percival.llm.openai_provider import TOOL_NAME, OpenAILLMProvider
from percival.llm.prompts import register_prompt
from tests.llm_fakes import (
    FakeOpenAIClient,
    openai_completion,
    openai_plain_completion,
    openai_profile,
    openai_status_error,
)


class Triage(BaseModel):
    label: Literal["urgent", "routine"]
    score: int = Field(ge=0, le=10)


PROMPT = register_prompt(
    "tests.openai.triage", 1, system="Classify the message.", user="Message: ${text}"
)
VALID = Triage(label="routine", score=3)


def _provider(client: FakeOpenAIClient, **profile_overrides: Any) -> OpenAILLMProvider:
    return OpenAILLMProvider(
        profile=openai_profile(**profile_overrides),
        client=client,  # type: ignore[arg-type]
    )


async def _complete(provider: OpenAILLMProvider) -> Any:
    return await provider.complete_structured(
        prompt=PROMPT, variables={"text": "chest pain"}, schema=Triage
    )


def _validation_error() -> ValidationError:
    try:
        Triage.model_validate_json('{"label": "someday", "score": 3}')
    except ValidationError as exc:
        return exc
    raise AssertionError("expected a validation error")


async def test_json_schema_request_uses_the_parse_helper_and_the_profile() -> None:
    client = FakeOpenAIClient(openai_completion(parsed=VALID))

    result = await _complete(_provider(client))

    assert result.output == VALID
    sent = client.parse.await_args.kwargs
    assert sent["model"] == "test-model"
    assert sent["response_format"] is Triage
    assert sent["max_completion_tokens"] == 2000
    assert sent["reasoning_effort"] == "medium"
    assert sent["store"] is False
    assert sent["temperature"] is omit  # sampling_params = false
    assert sent["tools"] is omit and sent["tool_choice"] is omit
    assert sent["messages"] == [
        {"role": "system", "content": "Classify the message."},
        {"role": "user", "content": "Message: chest pain"},
    ]
    assert "top_p" not in sent and "top_k" not in sent
    assert result.provider == "openai"
    assert result.model == "served-openai-model"
    assert result.stop_reason == "stop"


async def test_temperature_and_effort_follow_the_profile() -> None:
    client = FakeOpenAIClient(openai_completion(parsed=VALID))

    await _complete(_provider(client, sampling_params=True, temperature=0.3, effort=None))

    sent = client.parse.await_args.kwargs
    assert sent["temperature"] == 0.3
    assert sent["reasoning_effort"] is omit


@pytest.mark.parametrize(
    ("mode", "choice"),
    [
        ("strict_tool", "auto"),
        ("forced_tool", {"type": "function", "function": {"name": TOOL_NAME}}),
    ],
)
async def test_tool_modes_send_one_strict_function_tool(mode: str, choice: Any) -> None:
    client = FakeOpenAIClient(openai_completion(tool_arguments=VALID, finish_reason="tool_calls"))

    result = await _complete(_provider(client, structured_output=mode))

    assert result.output == VALID
    sent = client.parse.await_args.kwargs
    (tool,) = sent["tools"]
    assert tool["function"]["name"] == TOOL_NAME
    assert tool["function"]["strict"] is True
    assert sent["tool_choice"] == choice
    assert sent["response_format"] is omit
    assert TOOL_NAME in sent["messages"][0]["content"]


async def test_message_refusal_raises() -> None:
    client = FakeOpenAIClient(openai_completion(refusal="I can't help with that."))

    with pytest.raises(LLMRefusalError):
        await _complete(_provider(client))


async def test_length_finish_reason_raises_truncated() -> None:
    client = FakeOpenAIClient(
        openai.LengthFinishReasonError(completion=openai_plain_completion("length"))
    )

    with pytest.raises(LLMTruncatedError):
        await _complete(_provider(client))


async def test_content_filter_raises_refusal() -> None:
    client = FakeOpenAIClient(openai.ContentFilterFinishReasonError())

    with pytest.raises(LLMRefusalError) as excinfo:
        await _complete(_provider(client))

    assert excinfo.value.category == "content_filter"


async def test_parse_helper_rejection_gets_the_guided_retry() -> None:
    client = FakeOpenAIClient(_validation_error(), openai_completion(parsed=VALID))

    result = await _complete(_provider(client))

    assert result.output == VALID
    assert result.attempts == 2
    retry_user = client.parse.await_args_list[1].kwargs["messages"][-1]["content"]
    assert "did not pass validation" in retry_user
    assert "label:" in retry_user


async def test_usage_separates_cached_prompt_tokens() -> None:
    client = FakeOpenAIClient(
        openai_completion(parsed=VALID, prompt_tokens=1000, completion_tokens=50, cached_tokens=400)
    )

    result = await _complete(_provider(client))

    usage = result.usage
    assert (usage.input_tokens, usage.cache_read_input_tokens, usage.output_tokens) == (
        600,
        400,
        50,
    )
    # 600 x $1 + 50 x $4 + 400 x $0.10 (cache read at the default 0.1x)
    assert result.cost_usd == pytest.approx((600 + 200 + 40) / 1_000_000)


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (
            lambda: openai_status_error(
                openai.RateLimitError, 429, body={"code": "insufficient_quota"}
            ),
            LLMRateLimitError,
        ),
        (lambda: openai_status_error(openai.AuthenticationError, 401), LLMCredentialsError),
        (lambda: openai_status_error(openai.BadRequestError, 400), LLMProviderError),
        (lambda: openai_status_error(openai.InternalServerError, 500), LLMProviderError),
    ],
)
async def test_status_errors_map_to_llm_errors(
    raised: Any, expected: type[LLMProviderError]
) -> None:
    sdk_error = raised()
    client = FakeOpenAIClient(sdk_error)

    with pytest.raises(LLMProviderError) as excinfo:
        await _complete(_provider(client))

    assert type(excinfo.value) is expected
    assert excinfo.value.__cause__ is sdk_error
    assert excinfo.value.upstream_status == sdk_error.status_code  # type: ignore[attr-defined]


async def test_connection_errors_map_to_transport() -> None:
    import httpx

    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    for sdk_error in (
        openai.APITimeoutError(request=request),
        openai.APIConnectionError(request=request),
    ):
        client = FakeOpenAIClient(sdk_error)
        with pytest.raises(LLMTransportError):
            await _complete(_provider(client))


async def test_missing_key_fails_at_the_first_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(openai_provider, "get_settings", lambda: Settings(OPENAI_API_KEY=None))
    provider = OpenAILLMProvider(profile=openai_profile())

    with pytest.raises(LLMCredentialsError) as excinfo:
        await _complete(provider)

    assert "OPENAI_API_KEY is not configured" in excinfo.value.message
