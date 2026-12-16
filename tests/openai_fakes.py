"""Test doubles for the OpenAI SDK surfaces the ASR adapters touch.

No network: the batch fake records the kwargs passed to
`audio.transcriptions.create`; the realtime fake records the session config
sent to `realtime.client_secrets.create` and replays scripted server events
through an async-iterable connection.
"""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest


class FakeTranscriptions:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


def install_fake_batch_client(provider: Any, response: Any) -> FakeTranscriptions:
    """Replaces the provider's AsyncOpenAI client with one whose
    transcriptions.create records its kwargs and returns `response` (or
    raises it, when it is an exception)."""
    transcriptions = FakeTranscriptions(response)
    provider._client = SimpleNamespace(audio=SimpleNamespace(transcriptions=transcriptions))
    return transcriptions


def verbose_response(
    *, text: str, segments: list[SimpleNamespace], words: list[SimpleNamespace], duration: float
) -> SimpleNamespace:
    return SimpleNamespace(
        text=text, language="spanish", duration=duration, segments=segments, words=words
    )


class FakeRealtimeConnection:
    """Async-iterable stand-in for AsyncRealtimeConnection. Events pushed with
    push() are yielded in order; close() ends the iteration (what the server
    closing the socket looks like to the consumer loop)."""

    def __init__(self) -> None:
        self._events: asyncio.Queue[SimpleNamespace | None] = asyncio.Queue()
        self.input_audio_buffer = SimpleNamespace(append=AsyncMock(), commit=AsyncMock())

    def push(self, event_type: str, **fields: Any) -> None:
        self._events.put_nowait(SimpleNamespace(type=event_type, **fields))

    def close(self) -> None:
        self._events.put_nowait(None)

    async def settle(self) -> None:
        """Yields to the event loop until the consumer task has taken every
        pushed event and finished handling it (handlers may await
        callbacks, hence the extra turns after the queue empties)."""
        while not self._events.empty():
            await asyncio.sleep(0)
        for _ in range(5):
            await asyncio.sleep(0)

    def __aiter__(self) -> "FakeRealtimeConnection":
        return self

    async def __anext__(self) -> SimpleNamespace:
        event = await self._events.get()
        if event is None:
            raise StopAsyncIteration
        return event


class _FakeConnectionManager:
    def __init__(self, connection: FakeRealtimeConnection) -> None:
        self._connection = connection

    async def __aenter__(self) -> FakeRealtimeConnection:
        return self._connection

    async def __aexit__(self, *args: object) -> None:
        return None


def install_fake_realtime(
    monkeypatch: pytest.MonkeyPatch, transcriber: Any
) -> tuple[list[dict[str, Any]], FakeRealtimeConnection]:
    """Wires a transcriber (not yet entered) to a fake client-secret endpoint
    and a fake realtime connection. Returns (captured session configs,
    connection)."""
    import percival.asr.openai_realtime as realtime_module

    sessions: list[dict[str, Any]] = []
    connection = FakeRealtimeConnection()

    async def create_secret(*, session: dict[str, Any]) -> SimpleNamespace:
        sessions.append(session)
        return SimpleNamespace(value="ek_test")

    transcriber._client = SimpleNamespace(
        realtime=SimpleNamespace(client_secrets=SimpleNamespace(create=create_secret))
    )
    monkeypatch.setattr(
        realtime_module,
        "AsyncOpenAI",
        lambda api_key: SimpleNamespace(
            realtime=SimpleNamespace(connect=lambda: _FakeConnectionManager(connection))
        ),
    )
    return sessions, connection
