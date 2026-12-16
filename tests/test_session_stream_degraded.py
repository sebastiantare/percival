"""The WebSocket bridge when live transcription is unavailable, and empty
realtime segments (api/v1/session_stream.py, asr/openai_realtime.py; WP4a
items 4 and 6). The realtime adapter is replaced by fakes -- no network.

Before WP4a, an exception opening the provider's realtime session (e.g. the
dev key's HTTP 429) escaped after accept(): the socket died with no
explanation and the session stayed `active` forever. Now the client is told
(error code realtime_unavailable), audio is still accepted and stored, and
at the end of the stream the session is explicitly `failed`."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any

import httpx
import pytest
from httpx_ws import aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.v1 import session_stream
from percival.app import create_app
from percival.asr.models import TimingSource, TranscriptResult, TranscriptSegment
from percival.asr.openai_realtime import OpenAIRealtimeTranscriber
from percival.compliance.audit import list_recent
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
from percival.ingestion.storage import audio_exists, chunk_key
from percival.ingestion.streaming import encode_chunk_frame
from percival.platform.auth import issue_api_key
from percival.platform.webhook_models import WebhookDelivery
from percival.platform.webhooks import register_endpoint
from percival.transcripts import finalize
from percival.transcripts.service import get_transcript_by_session, list_segments
from tests.extraction_fakes import make_session, make_tenant
from tests.openai_fakes import install_fake_realtime

PCM_CHUNK = b"\x00\x00" * 2400


class _ProviderRateLimitedError(Exception):
    """Stands in for the SDK's 429 (no credits)."""


class _FailingToOpen:
    def __init__(self, **_: Any) -> None:
        pass

    async def __aenter__(self) -> "_FailingToOpen":
        raise _ProviderRateLimitedError("HTTP 429 credit_balance_exhausted (test)")

    async def __aexit__(self, *args: object) -> None:  # pragma: no cover -- never entered
        return None


class _ScriptedTranscriber:
    """A realtime adapter whose append_pcm16 either emits the scripted
    segments (one per call) or raises."""

    name = "fake-realtime"
    model = "fake-realtime-model"
    timing_source: TimingSource = "audio_clock"
    locale_pack_used: str | None = None
    locale_pack_fallback = False

    def __init__(
        self,
        texts: list[str],
        *,
        fail_on_append: bool = False,
        on_final_segment: Any = None,
        **_: Any,
    ) -> None:
        self._texts = list(texts)
        self._fail = fail_on_append
        self._on_final_segment = on_final_segment

    async def __aenter__(self) -> "_ScriptedTranscriber":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None

    async def append_pcm16(self, audio: bytes) -> None:
        if self._fail:
            raise ConnectionError("provider socket closed (test)")
        if self._texts and self._on_final_segment is not None:
            text = self._texts.pop(0)
            await self._on_final_segment(
                TranscriptSegment(
                    index=0,
                    text=text,
                    start_seconds=0.0,
                    end_seconds=1.0,
                    words=[],
                    confidence=None,
                    low_confidence=False,
                )
            )

    def build_result(self) -> TranscriptResult:  # pragma: no cover -- unused by the bridge
        raise NotImplementedError


@pytest.fixture(scope="session")
async def ws_client() -> AsyncIterator[httpx.AsyncClient]:
    """See tests/test_session_stream.py's ws_client for why this is
    session-scoped and torn down by hand."""
    transport = ASGIWebSocketTransport(app=create_app())
    client_instance = httpx.AsyncClient(transport=transport, base_url="http://test")
    await client_instance.__aenter__()
    try:
        yield client_instance
    finally:
        try:
            await client_instance.__aexit__(None, None, None)
        except RuntimeError as exc:
            if "different task" not in str(exc):
                raise


@pytest.fixture(autouse=True)
def _realtime_eligible(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_stream, "realtime_asr_available", lambda codec, rate: True)

    async def no_extraction(*args: Any, **kwargs: Any) -> str:
        return "extract:test"

    monkeypatch.setattr(finalize, "enqueue_extraction", no_extraction)


async def _setup(
    db: AsyncSession, name: str, *, status: SessionStatus = SessionStatus.CREATED
) -> tuple[str, str, dict[str, str]]:
    tenant = await make_tenant(db, name)
    issued = await issue_api_key(db, tenant_id=tenant.id, scopes=["sessions:write"])
    clinical_session = await make_session(db, tenant.id, status=status)
    await db.commit()
    await register_endpoint(db, tenant_id=tenant.id, url="https://hooks.example.test/degraded")
    await db.commit()
    return tenant.id, clinical_session.id, {"Authorization": f"Bearer {issued.raw_key}"}


async def _stream_and_end(
    ws_client: httpx.AsyncClient, session_id: str, headers: dict[str, str]
) -> list[dict[str, Any]]:
    """start, one audio chunk, end; returns every message until the final
    state."""
    received: list[dict[str, Any]] = []
    url = f"ws://test/v1/sessions/{session_id}/stream"
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 24000})
        await ws.send_bytes(encode_chunk_frame(0, PCM_CHUNK))

        async def until_final_state() -> None:
            while True:
                message = await ws.receive_json()
                received.append(message)
                if message.get("type") == "ack":
                    await ws.send_json({"type": "end"})
                if message.get("type") == "state" and message.get("status") in (
                    "completed",
                    "failed",
                ):
                    return

        await asyncio.wait_for(until_final_state(), timeout=20)
    return received


async def _session_row(tenant_id: str, session_id: str) -> ClinicalSession:
    async with get_session_factory()() as db:
        row = await (await TenantScopedRepository.create(db, tenant_id, ClinicalSession)).get(
            session_id
        )
        assert row is not None
        return row


async def _audit(tenant_id: str) -> dict[str, dict[str, Any]]:
    async with get_session_factory()() as db:
        return {e.action: e.details or {} for e in await list_recent(db, tenant_id=tenant_id)}


async def _queued_events(tenant_id: str) -> list[str]:
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, WebhookDelivery)
        return [d.event_type for d in await repo.list()]


def _unavailable(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in messages if m.get("code") == "realtime_unavailable"]


async def test_provider_refusing_the_realtime_session_degrades_and_fails_explicitly(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ws_client: httpx.AsyncClient
) -> None:
    monkeypatch.setattr(session_stream, "get_asr_realtime", lambda **kw: _FailingToOpen(**kw))
    tenant_id, session_id, headers = await _setup(db_session, "degraded-open")

    received = await _stream_and_end(ws_client, session_id, headers)

    types = [m["type"] for m in received]
    assert types[0] == "started"
    (notice,) = _unavailable(received)
    assert notice["type"] == "error" and "stored" in notice["message"]
    assert {"type": "ack", "seq": 0} in received  # audio still accepted...
    assert await audio_exists(chunk_key(tenant_id, session_id, 0))  # ...and stored
    assert received[-1] == {"type": "state", "status": "failed"}

    row = await _session_row(tenant_id, session_id)
    assert (row.status, row.realtime_unavailable) == ("failed", True)
    audit = await _audit(tenant_id)
    assert audit["session.realtime_unavailable"] == {"error": "_ProviderRateLimitedError"}
    assert audit["session.transcription_failed"] == {
        "error_code": "realtime_unavailable",
        "stage": "realtime",
    }
    # session.failed is recorded for the worker, not sent during the socket.
    assert await _queued_events(tenant_id) == ["session.failed"]


async def test_reconnect_of_a_degraded_session_does_not_retry_live_transcription(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ws_client: httpx.AsyncClient
) -> None:
    opened: list[object] = []

    def record_open(**kw: Any) -> _ScriptedTranscriber:
        opened.append(kw)
        return _ScriptedTranscriber(["hola"], **kw)

    monkeypatch.setattr(session_stream, "get_asr_realtime", record_open)
    tenant_id, session_id, headers = await _setup(
        db_session, "degraded-reconnect", status=SessionStatus.ACTIVE
    )
    async with get_session_factory()() as db:
        row = await (await TenantScopedRepository.create(db, tenant_id, ClinicalSession)).get(
            session_id
        )
        assert row is not None
        row.realtime_unavailable = True  # an earlier connection lost it
        await db.commit()

    received = await _stream_and_end(ws_client, session_id, headers)

    assert opened == []
    assert len(_unavailable(received)) == 1
    assert received[-1] == {"type": "state", "status": "failed"}
    assert (await _session_row(tenant_id, session_id)).status == "failed"


async def test_provider_breaking_mid_stream_degrades_and_fails_explicitly(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ws_client: httpx.AsyncClient
) -> None:
    monkeypatch.setattr(
        session_stream,
        "get_asr_realtime",
        lambda **kw: _ScriptedTranscriber([], fail_on_append=True, **kw),
    )
    tenant_id, session_id, headers = await _setup(db_session, "degraded-mid-stream")

    received = await _stream_and_end(ws_client, session_id, headers)

    assert len(_unavailable(received)) == 1
    assert {"type": "ack", "seq": 0} in received
    assert received[-1] == {"type": "state", "status": "failed"}
    audit = await _audit(tenant_id)
    assert audit["session.realtime_unavailable"] == {"error": "ConnectionError"}
    assert (await _session_row(tenant_id, session_id)).status == "failed"


async def test_idle_timeout_of_a_degraded_session_fails_it(db_session: AsyncSession) -> None:
    tenant_id, session_id, _ = await _setup(
        db_session, "degraded-idle", status=SessionStatus.ACTIVE
    )
    async with get_session_factory()() as db:
        row = await (await TenantScopedRepository.create(db, tenant_id, ClinicalSession)).get(
            session_id
        )
        assert row is not None
        row.realtime_unavailable = True
        row.last_chunk_at = datetime.now(UTC) - timedelta(minutes=5)
        await db.commit()

    await session_stream._idle_watchdog(tenant_id, session_id, 0.01, realtime_provider=None)

    row = await _session_row(tenant_id, session_id)
    assert (row.status, row.stream_interrupted) == ("failed", True)
    audit = await _audit(tenant_id)
    assert audit["session.transcription_failed"] == {
        "error_code": "realtime_unavailable",
        "stage": "realtime",
        "idle_timeout": True,
    }


# --- empty segments (item 6) ------------------------------------------------------------------


async def test_empty_realtime_segments_are_neither_stored_nor_sent(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ws_client: httpx.AsyncClient
) -> None:
    monkeypatch.setattr(
        session_stream,
        "get_asr_realtime",
        lambda **kw: _ScriptedTranscriber(["   ", "me duele la garganta"], **kw),
    )
    tenant_id, session_id, headers = await _setup(db_session, "empty-segments")
    received: list[dict[str, Any]] = []
    url = f"ws://test/v1/sessions/{session_id}/stream"
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 24000})
        await ws.send_bytes(encode_chunk_frame(0, PCM_CHUNK))  # -> the empty segment
        await ws.send_bytes(encode_chunk_frame(1, PCM_CHUNK))  # -> the real one

        async def until_completed() -> None:
            acks = 0
            while True:
                message = await ws.receive_json()
                received.append(message)
                if message.get("type") == "ack":
                    acks += 1
                    if acks == 2:
                        await ws.send_json({"type": "end"})
                if message.get("type") == "state" and message.get("status") == "completed":
                    return

        await asyncio.wait_for(until_completed(), timeout=20)

    finals = [m for m in received if m.get("type") == "transcript" and m.get("partial") is False]
    assert [f["segment"]["text"] for f in finals] == ["me duele la garganta"]
    assert finals[0]["segment"]["index"] == 0
    async with get_session_factory()() as db:
        transcript = await get_transcript_by_session(db, tenant_id=tenant_id, session_id=session_id)
        assert transcript is not None
        rows = await list_segments(db, tenant_id=tenant_id, transcript_id=transcript.id)
    assert [(r.index, r.text) for r in rows] == [(0, "me duele la garganta")]
    assert transcript.text == "me duele la garganta"


async def test_realtime_adapter_drops_turns_transcribed_as_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finals: list[TranscriptSegment] = []

    async def on_final(segment: TranscriptSegment) -> None:
        finals.append(segment)

    transcriber = OpenAIRealtimeTranscriber(api_key="sk", language="es", on_final_segment=on_final)
    _, connection = install_fake_realtime(monkeypatch, transcriber)

    async with transcriber:
        for item, text in (("item_1", "  "), ("item_2", "Me duele."), ("item_3", "")):
            connection.push("input_audio_buffer.committed", item_id=item)
            connection.push(
                "conversation.item.input_audio_transcription.completed",
                item_id=item,
                transcript=text,
                logprobs=None,
            )
        await connection.settle()
        connection.close()

    assert [(s.index, s.text) for s in finals] == [(0, "Me duele.")]
    assert [s.text for s in transcriber.build_result().segments] == ["Me duele."]
