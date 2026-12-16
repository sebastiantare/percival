"""Explicit end states for sessions that cannot produce a transcript (WP4b,
loose ends left by the hardening pass):

(a) a WebSocket stream the asr.realtime adapter cannot transcribe -- any
    codec/sample rate other than pcm16 @ 24 kHz, or no provider credentials
    -- used to store its audio and then sit in `processing` forever. Now the
    `started` message says so, the audio is still stored, and the session
    ends `failed` (stream_format_unsupported / realtime_unavailable) at
    `end` or on the idle timeout, with an audit event and a session.failed
    webhook.
(b) a session whose transcription recognised no speech used to complete
    with no transcript (realtime) or an empty one (batch). Now it ends
    `failed` with no_speech_detected, and no extraction is started.

No network: the realtime adapter is the default catalog's (only its
format/credential checks run) or a silent stand-in.
"""

import asyncio
import json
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
from percival.asr import registry as asr_registry
from percival.asr.models import TimingSource, TranscriptResult
from percival.compliance.audit import list_recent
from percival.config import Settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
from percival.ingestion.storage import audio_exists, chunk_key
from percival.ingestion.streaming import encode_chunk_frame
from percival.platform.auth import issue_api_key
from percival.platform.queue import DEAD_LETTER_KEY, get_arq_pool
from percival.platform.webhook_models import WebhookDelivery
from percival.platform.webhooks import register_endpoint
from percival.transcripts import finalize
from percival.transcripts import jobs as transcription_jobs
from percival.transcripts.service import get_transcript_by_session
from tests.extraction_fakes import WebhookRecorder, make_session, make_tenant


class EnqueueRecorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, tenant_id: str, session_id: str, **_: Any) -> str:
        self.calls.append(session_id)
        return f"extract:{session_id}:auto"


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> EnqueueRecorder:
    recorder = EnqueueRecorder()
    monkeypatch.setattr(finalize, "enqueue_extraction", recorder)
    return recorder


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


async def _setup(
    db: AsyncSession, name: str, *, status: SessionStatus = SessionStatus.CREATED
) -> tuple[str, str, dict[str, str]]:
    tenant = await make_tenant(db, name)
    issued = await issue_api_key(db, tenant_id=tenant.id, scopes=["sessions:write"])
    clinical_session = await make_session(db, tenant.id, status=status)
    await db.commit()
    await register_endpoint(db, tenant_id=tenant.id, url="https://hooks.example.test/outcomes")
    await db.commit()
    return tenant.id, clinical_session.id, {"Authorization": f"Bearer {issued.raw_key}"}


async def _stream(
    ws_client: httpx.AsyncClient,
    session_id: str,
    headers: dict[str, str],
    *,
    codec: str,
    sample_rate: int,
    chunks: int = 1,
    end: bool = True,
) -> list[dict[str, Any]]:
    """start, `chunks` audio frames, then `end` (or a dropped connection);
    every message received, `started` first."""
    received: list[dict[str, Any]] = []
    url = f"ws://test/v1/sessions/{session_id}/stream"
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": codec, "sample_rate": sample_rate})
        received.append(await ws.receive_json())
        for seq in range(chunks):
            await ws.send_bytes(encode_chunk_frame(seq, b"\x00\x00" * 2400))

        async def until_done() -> None:
            acks = 0
            while True:
                message = await ws.receive_json()
                received.append(message)
                if message.get("type") == "ack":
                    acks += 1
                    if acks == chunks:
                        if not end:
                            return
                        await ws.send_json({"type": "end"})
                if message.get("type") == "state" and message.get("status") in (
                    "completed",
                    "failed",
                ):
                    return

        await asyncio.wait_for(until_done(), timeout=20)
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


async def _queued(tenant_id: str) -> list[tuple[str, dict[str, object]]]:
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, WebhookDelivery)
        return [(d.event_type, d.payload) for d in await repo.list()]


# --- (a) streams that are never live-transcribed -------------------------------------------


async def test_unsupported_stream_format_is_announced_stored_and_fails_explicitly(
    db_session: AsyncSession, ws_client: httpx.AsyncClient, enqueued: EnqueueRecorder
) -> None:
    tenant_id, session_id, headers = await _setup(db_session, "outcome-opus")

    received = await _stream(ws_client, session_id, headers, codec="opus", sample_rate=48000)

    assert received[0] == {
        "type": "started",
        "session_id": session_id,
        "resumed_from": None,
        "live_transcription": False,
        "live_transcription_error": "stream_format_unsupported",
    }
    assert {"type": "ack", "seq": 0} in received  # still accepted...
    assert await audio_exists(chunk_key(tenant_id, session_id, 0))  # ...and stored
    assert received[-2:] == [
        {"type": "state", "status": "processing"},
        {"type": "state", "status": "failed"},
    ]
    row = await _session_row(tenant_id, session_id)
    assert (row.status, row.realtime_unavailable, row.realtime_unavailable_code) == (
        "failed",
        True,
        "stream_format_unsupported",
    )
    audit = await _audit(tenant_id)
    assert audit["session.realtime_unavailable"] == {"error": "stream_format_unsupported"}
    assert audit["session.transcription_failed"] == {
        "error_code": "stream_format_unsupported",
        "stage": "realtime",
    }
    assert await _queued(tenant_id) == [
        (
            "session.failed",
            {
                "session_id": session_id,
                "status": "failed",
                "error_code": "stream_format_unsupported",
                "error_stage": "realtime",
            },
        )
    ]
    assert enqueued.calls == []


async def test_stream_without_realtime_credentials_fails_as_realtime_unavailable(
    db_session: AsyncSession, ws_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The default catalog's realtime adapter (OpenAI) with no key configured.
    monkeypatch.setattr(asr_registry, "get_settings", lambda: Settings(OPENAI_API_KEY=""))
    tenant_id, session_id, headers = await _setup(db_session, "outcome-no-key")

    received = await _stream(ws_client, session_id, headers, codec="pcm16", sample_rate=24000)

    assert received[0]["live_transcription"] is False
    assert received[0]["live_transcription_error"] == "realtime_unavailable"
    assert received[-1] == {"type": "state", "status": "failed"}
    audit = await _audit(tenant_id)
    assert audit["session.realtime_unavailable"] == {"error": "credentials_not_configured"}
    assert audit["session.transcription_failed"]["error_code"] == "realtime_unavailable"


async def test_reconnect_keeps_the_original_reason(
    db_session: AsyncSession, ws_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First connection in an unsupported format (dropped), second in the
    live format: part of the audio has no transcript either way, and the
    session fails with the first cause."""
    tenant_id, session_id, headers = await _setup(db_session, "outcome-reconnect")
    await _stream(ws_client, session_id, headers, codec="opus", sample_rate=48000, end=False)
    opened: list[object] = []
    monkeypatch.setattr(session_stream, "realtime_asr_available", lambda codec, rate: True)
    monkeypatch.setattr(session_stream, "get_asr_realtime", lambda **kw: opened.append(kw))

    received = await _stream(ws_client, session_id, headers, codec="pcm16", sample_rate=24000)

    assert opened == []  # live transcription is not retried
    assert received[0]["resumed_from"] == 0
    assert received[0]["live_transcription_error"] == "stream_format_unsupported"
    assert received[-1] == {"type": "state", "status": "failed"}
    audit = await _audit(tenant_id)
    assert audit["session.transcription_failed"]["error_code"] == "stream_format_unsupported"


async def test_idle_timeout_of_an_untranscribable_stream_fails_with_its_reason(
    db_session: AsyncSession,
) -> None:
    tenant_id, session_id, _ = await _setup(
        db_session, "outcome-idle", status=SessionStatus.ACTIVE
    )
    async with get_session_factory()() as db:
        row = await (await TenantScopedRepository.create(db, tenant_id, ClinicalSession)).get(
            session_id
        )
        assert row is not None
        row.realtime_unavailable = True
        row.realtime_unavailable_code = "stream_format_unsupported"
        row.last_chunk_at = datetime.now(UTC) - timedelta(minutes=5)
        await db.commit()

    await session_stream._idle_watchdog(tenant_id, session_id, 0.01, realtime_provider=None)

    row = await _session_row(tenant_id, session_id)
    assert (row.status, row.stream_interrupted) == ("failed", True)
    audit = await _audit(tenant_id)
    assert audit["session.transcription_failed"] == {
        "error_code": "stream_format_unsupported",
        "stage": "realtime",
        "idle_timeout": True,
    }


async def test_idle_timeout_without_any_bridge_no_longer_leaves_processing(
    db_session: AsyncSession,
) -> None:
    """Defensive path: no bridge and no flag recorded (e.g. the flag write
    failed). Still an explicit failure, never `processing`."""
    tenant_id, session_id, _ = await _setup(
        db_session, "outcome-idle-noflag", status=SessionStatus.ACTIVE
    )
    async with get_session_factory()() as db:
        row = await (await TenantScopedRepository.create(db, tenant_id, ClinicalSession)).get(
            session_id
        )
        assert row is not None
        row.last_chunk_at = datetime.now(UTC) - timedelta(minutes=5)
        await db.commit()

    await session_stream._idle_watchdog(tenant_id, session_id, 0.01, realtime_provider=None)

    assert (await _session_row(tenant_id, session_id)).status == "failed"
    audit = await _audit(tenant_id)
    assert audit["session.transcription_failed"]["error_code"] == "realtime_unavailable"


# --- (b) no speech recognised ----------------------------------------------------------------


class _SilentTranscriber:
    """A live adapter that hears nothing: no segment is ever finalized."""

    name = "silent-realtime"
    model = "silent-model"
    timing_source: TimingSource = "audio_clock"
    locale_pack_used: str | None = None
    locale_pack_fallback = False

    def __init__(self, **_: Any) -> None:
        pass

    async def __aenter__(self) -> "_SilentTranscriber":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None

    async def append_pcm16(self, audio: bytes) -> None:
        return None

    def build_result(self) -> TranscriptResult:  # pragma: no cover -- unused by the bridge
        raise NotImplementedError


async def test_live_stream_with_no_speech_fails_instead_of_completing_empty(
    db_session: AsyncSession,
    ws_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    enqueued: EnqueueRecorder,
) -> None:
    monkeypatch.setattr(session_stream, "realtime_asr_available", lambda codec, rate: True)
    monkeypatch.setattr(session_stream, "get_asr_realtime", lambda **kw: _SilentTranscriber())
    tenant_id, session_id, headers = await _setup(db_session, "outcome-silence")

    received = await _stream(
        ws_client, session_id, headers, codec="pcm16", sample_rate=24000, chunks=2
    )

    assert received[0]["live_transcription"] is True
    assert received[-1] == {"type": "state", "status": "failed"}
    assert (await _session_row(tenant_id, session_id)).status == "failed"
    async with get_session_factory()() as db:
        transcript = await get_transcript_by_session(
            db, tenant_id=tenant_id, session_id=session_id
        )
    assert transcript is None
    audit = await _audit(tenant_id)
    assert audit["session.transcription_failed"] == {
        "error_code": "no_speech_detected",
        "stage": "realtime",
        "provider": "silent-realtime",
        "segment_count": 0,
    }
    assert "session.transcribed" not in audit
    assert await _queued(tenant_id) == [
        (
            "session.failed",
            {
                "session_id": session_id,
                "status": "failed",
                "error_code": "no_speech_detected",
                "error_stage": "realtime",
            },
        )
    ]
    assert enqueued.calls == []


class _NothingHeardASR:
    name = "silent-batch"
    model = "silent-batch-model"

    async def transcribe_file(
        self, audio: bytes, *, filename: str, language: str | None = None, locale: str | None = None
    ) -> TranscriptResult:
        return TranscriptResult(
            text="",
            language="es",
            duration_seconds=12.0,
            segments=[],
            provider=self.name,
            model=self.model,
        )


async def test_batch_audio_with_no_speech_fails_without_storing_an_empty_transcript(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, enqueued: EnqueueRecorder
) -> None:
    async def fake_download(key: str) -> bytes:
        return b"RIFF-silence"

    recorder = WebhookRecorder()
    monkeypatch.setattr(transcription_jobs, "download_audio", fake_download)
    monkeypatch.setattr(transcription_jobs, "get_asr_batch", lambda: _NothingHeardASR())
    monkeypatch.setattr(transcription_jobs, "_http_client", recorder.client)
    tenant = await make_tenant(db_session, "outcome-batch-silence")
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.PROCESSING)
    clinical_session.audio_format = "wav"
    await db_session.commit()
    await recorder.register(db_session, tenant.id)
    pool = await get_arq_pool()

    await transcription_jobs.transcribe_session_audio(
        {"job_try": 1, "max_tries": 3, "redis": pool}, tenant.id, clinical_session.id
    )

    assert (await _session_row(tenant.id, clinical_session.id)).status == "failed"
    async with get_session_factory()() as db:
        assert (
            await get_transcript_by_session(
                db, tenant_id=tenant.id, session_id=clinical_session.id
            )
            is None
        )
    assert recorder.of_type("session.failed") == [
        {
            "session_id": clinical_session.id,
            "status": "failed",
            "error_code": "no_speech_detected",
            "error_stage": "transcription",
        }
    ]
    audit = await _audit(tenant.id)
    assert audit["session.transcription_failed"] == {
        "error_code": "no_speech_detected",
        "stage": "transcription",
        "provider": "silent-batch",
    }
    assert enqueued.calls == []
    # Not a failed job: nothing is dead-lettered for it.
    dead = [json.loads(raw) for raw in await pool.lrange(DEAD_LETTER_KEY, 0, -1)]
    assert not [d for d in dead if repr(clinical_session.id) in d["args"]]
