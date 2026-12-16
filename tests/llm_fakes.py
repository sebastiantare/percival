"""Builders for the LLM tests: real SDK response objects (anthropic Message /
BetaMessage, openai ParsedChatCompletion) and stand-in clients whose create /
parse methods are AsyncMocks, so request construction is asserted on the
exact keyword arguments an adapter sends. No network."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anthropic
import httpx
import httpx2
import openai
from anthropic.types import Message
from anthropic.types.beta import BetaMessage
from openai.types.chat import ChatCompletion, ParsedChatCompletion

from percival.aimodels import LLMProfile

SAMPLING_KEYS = {"temperature", "top_p", "top_k"}


def anthropic_message(
    *,
    text: str | None = None,
    tool_input: dict[str, Any] | None = None,
    tool_name: str = "submit_output",
    stop_reason: str = "end_turn",
    model: str = "served-model",
    stop_details: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
    thinking: bool = True,
) -> Message:
    content: list[dict[str, Any]] = []
    if thinking:
        # Adaptive thinking: the reply starts with a (display-omitted) block.
        content.append({"type": "thinking", "thinking": "", "signature": "sig"})
    if text is not None:
        content.append({"type": "text", "text": text})
    if tool_input is not None:
        content.append(
            {"type": "tool_use", "id": "toolu_1", "name": tool_name, "input": tool_input}
        )
    return Message.model_validate(
        {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "stop_details": stop_details,
            "usage": usage or {"input_tokens": 100, "output_tokens": 20},
        }
    )


def _iteration(kind: str, model: str, input_tokens: int, output_tokens: int) -> dict[str, Any]:
    return {
        "type": kind,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }


def beta_message(
    *,
    text: str,
    model: str,
    stop_reason: str = "end_turn",
    iterations: list[tuple[str, str, int, int]] | None = None,
) -> BetaMessage:
    """iterations: (type, model, input_tokens, output_tokens) per attempt."""
    items = [_iteration(*it) for it in iterations or []]
    last = items[-1] if items else {"input_tokens": 100, "output_tokens": 20}
    return BetaMessage.model_validate(
        {
            "id": "msg_beta",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": last["input_tokens"],
                "output_tokens": last["output_tokens"],
                "iterations": items or None,
            },
        }
    )


class FakeAnthropicClient:
    """Stand-in for AsyncAnthropic: messages.create and beta.messages.create
    return (or raise) the given items in order."""

    def __init__(self, *items: Any, beta_items: tuple[Any, ...] = ()) -> None:
        self.messages = SimpleNamespace(create=AsyncMock(side_effect=list(items)))
        self.beta = SimpleNamespace(
            messages=SimpleNamespace(create=AsyncMock(side_effect=list(beta_items)))
        )

    @property
    def create(self) -> AsyncMock:
        mock: AsyncMock = self.messages.create
        return mock

    @property
    def beta_create(self) -> AsyncMock:
        mock: AsyncMock = self.beta.messages.create
        return mock


def anthropic_status_error(cls: type[anthropic.APIStatusError], status: int) -> Exception:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(
        f"upstream said {status}",
        response=httpx2.Response(status, request=request),
        body={"type": "error", "error": {"type": "x", "message": f"upstream said {status}"}},
    )


def anthropic_connection_error(timeout: bool = False) -> Exception:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    if timeout:
        return anthropic.APITimeoutError(request=request)
    return anthropic.APIConnectionError(request=request)


def openai_completion(
    *,
    parsed: Any = None,
    content: str | None = None,
    refusal: str | None = None,
    tool_arguments: Any = None,
    finish_reason: str = "stop",
    model: str = "served-openai-model",
    prompt_tokens: int = 100,
    completion_tokens: int = 20,
    cached_tokens: int = 0,
) -> ParsedChatCompletion[Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": content,
        "refusal": refusal,
        "parsed": parsed,
    }
    if tool_arguments is not None:
        message["tool_calls"] = [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "submit_output",
                    "arguments": "{}",
                    "parsed_arguments": tool_arguments,
                },
            }
        ]
    return ParsedChatCompletion[Any].model_validate(
        {
            "id": "chatcmpl_test",
            "object": "chat.completion",
            "created": 0,
            "model": model,
            "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "prompt_tokens_details": {"cached_tokens": cached_tokens},
            },
        }
    )


def openai_plain_completion(finish_reason: str) -> ChatCompletion:
    return ChatCompletion.model_validate(
        {
            "id": "chatcmpl_test",
            "object": "chat.completion",
            "created": 0,
            "model": "served-openai-model",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": finish_reason,
                    "message": {"role": "assistant", "content": '{"label": '},
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )


class FakeOpenAIClient:
    """Stand-in for AsyncOpenAI: chat.completions.parse returns (or raises)
    the given items in order."""

    def __init__(self, *items: Any) -> None:
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(parse=AsyncMock(side_effect=list(items)))
        )

    @property
    def parse(self) -> AsyncMock:
        mock: AsyncMock = self.chat.completions.parse
        return mock


def openai_status_error(
    cls: type[openai.APIStatusError], status: int, body: Any = None
) -> Exception:
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    return cls(
        f"upstream said {status}", response=httpx.Response(status, request=request), body=body
    )


def openai_profile(**overrides: Any) -> LLMProfile:
    fields: dict[str, Any] = {
        "key": "openai/test-model",
        "provider": "openai",
        "model": "test-model",
        "structured_output": "json_schema",
        "sampling_params": False,
        "thinking": "none",
        "effort": "medium",
        "max_output_tokens": 2000,
        "price_in_per_mtok_usd": 1.0,
        "price_out_per_mtok_usd": 4.0,
    }
    fields.update(overrides)
    return LLMProfile(**fields)


def keys_anywhere(value: Any) -> set[str]:
    """Every dict key at any depth (to prove a parameter is absent)."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(str(key))
            found |= keys_anywhere(item)
    elif isinstance(value, list | tuple):
        for item in value:
            found |= keys_anywhere(item)
    return found
