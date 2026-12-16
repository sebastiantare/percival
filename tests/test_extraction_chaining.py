"""Extraction chained after transcript finalization -- transcripts/finalize.py
complete_session(), shared by the batch job (transcripts/jobs.py) and both
realtime completions in api/v1/session_stream.py (clean 'end', idle
timeout). Also: the transcript.ready webhook, the auto-extraction switch,
enqueue failures, the real ARQ enqueue and the worker registration."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any

import httpx
import pytest
from arq.connections import ArqRedis
from arq.constants import default_queue_name, job_key_prefix
from arq.worker import func
from httpx_ws import aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.v1 import session_stream
from percival.app import create_app
from percival.asr.models import TimingSource, TranscriptResult, TranscriptSegment
from percival.compliance.audit import list_recent
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.extraction.jobs import (
    JOB_NAME,
    auto_job_id,
    enqueue_extraction,
    extract_session,
)
from percival.extraction.service import get_latest_extraction
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
from percival.ingestion.streaming import encode_chunk_frame
from percival.llm.fake_provider import FakeLLMProvider
from percival.llm.registry import override_llm
from percival.platform.auth import issue_api_key
from percival.platform.queue import WorkerSettings, get_arq_pool
from percival.transcripts import finalize
from percival.transcripts import jobs as transcription_jobs
from percival.transcripts.finalize import complete_session
from percival.transcripts.service import (
    append_segment,
    get_or_create_transcript,
    get_transcript_by_session,
)
from tests.extraction_fakes import (
    WebhookRecorder,
    draft,
    fact,
    make_session,
    make_tenant,
    make_transcript,
    transcript_result,
)


class EnqueueRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(self, tenant_id: str, session_id: str, *, trigger: str = "auto") -> str:
        self.calls.append((tenant_id, session_id, trigger))
        return auto_job_id(session_id)


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> EnqueueRecorder:
    recorder = EnqueueRecorder()
    monkeypatch.setattr(finalize, "enqueue_extraction", recorder)
    return recorder


async def _session_status(tenant_id: str, session_id: str) -> str:
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, ClinicalSession)
        row = await repo.get(session_id)
        assert row is not None
        return row.status


# --- complete_session ------------------------------------------------------------


async def test_complete_session_commits_then_notifies_and_enqueues_extraction(
    db_session: AsyncSession, enqueued: EnqueueRecorder
) -> None:
    tenant = await make_tenant(db_session, "chain-complete")
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.PROCESSING)
    await db_session.commit()
    transcript = await make_transcript(
        db_session, tenant.id, clinical_session.id, transcript_result(["hola", "me duele"])
    )
    webhooks = WebhookRecorder()
    await webhooks.register(db_session, tenant.id)

    status_seen_by_receiver: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        # The receiver reads the session as soon as the webhook arrives: the
        # completion must already be committed.
        status_seen_by_receiver.append(await _session_status(tenant.id, clinical_session.id))
        return webhooks._handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        await complete_session(
            db_session, http_client, tenant_id=tenant.id, session_id=clinical_session.id
        )

    assert [kind for kind, _ in webhooks.events] == ["transcript.ready", "session.completed"]
    assert webhooks.of_type("transcript.ready") == [
        {"session_id": clinical_session.id, "transcript_id": transcript.id, "segment_count": 2}
    ]
    assert status_seen_by_receiver == ["completed", "completed"]
    assert enqueued.calls == [(tenant.id, clinical_session.id, "auto")]


async def test_auto_extraction_can_be_switched_off(
    db_session: AsyncSession, enqueued: EnqueueRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "extraction_auto_enabled", False)
    tenant = await make_tenant(db_session, "chain-off")
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.PROCESSING)
    await db_session.commit()
    await make_transcript(db_session, tenant.id, clinical_session.id, transcript_result(["hola"]))

    async with httpx.AsyncClient() as http_client:
        await complete_session(
            db_session, http_client, tenant_id=tenant.id, session_id=clinical_session.id
        )

    assert enqueued.calls == []
    assert await _session_status(tenant.id, clinical_session.id) == "completed"


async def test_no_transcript_fails_the_session_with_no_speech_detected(
    db_session: AsyncSession, enqueued: EnqueueRecorder
) -> None:
    """WP4b loose end (b): a session whose transcription recognised nothing
    (e.g. a realtime stream of silence) used to complete with no transcript.
    Now it fails explicitly: audit event, session.failed webhook, no
    extraction."""
    tenant = await make_tenant(db_session, "chain-no-transcript")
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.PROCESSING)
    await db_session.commit()
    webhooks = WebhookRecorder()
    await webhooks.register(db_session, tenant.id)

    async with webhooks.client() as http_client:
        deleted = await complete_session(
            db_session,
            http_client,
            tenant_id=tenant.id,
            session_id=clinical_session.id,
            transcribed_details={"provider": "fake-realtime"},
        )

    assert deleted == 0
    assert [kind for kind, _ in webhooks.events] == ["session.failed"]
    assert webhooks.of_type("session.failed") == [
        {
            "session_id": clinical_session.id,
            "status": "failed",
            "error_code": "no_speech_detected",
            "error_stage": "transcription",  # complete_session's default stage
        }
    ]
    assert enqueued.calls == []
    assert await _session_status(tenant.id, clinical_session.id) == "failed"
    events = await list_recent(db_session, tenant_id=tenant.id)
    (failed,) = [e for e in events if e.action == "session.transcription_failed"]
    assert failed.details == {
        "error_code": "no_speech_detected",
        "stage": "transcription",
        "provider": "fake-realtime",
        "segment_count": 0,
    }
    assert not [e for e in events if e.action == "session.transcribed"]


async def test_enqueue_failure_is_audited_and_does_not_fail_completion(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_enqueue(*args: Any, **kwargs: Any) -> str:
        raise ConnectionError("redis is down (test)")

    monkeypatch.setattr(finalize, "enqueue_extraction", broken_enqueue)
    tenant = await make_tenant(db_session, "chain-enqueue-fails")
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.PROCESSING)
    await db_session.commit()
    await make_transcript(db_session, tenant.id, clinical_session.id, transcript_result(["hola"]))

    async with httpx.AsyncClient() as http_client:
        await complete_session(
            db_session, http_client, tenant_id=tenant.id, session_id=clinical_session.id
        )

    assert await _session_status(tenant.id, clinical_session.id) == "completed"
    events = await list_recent(db_session, tenant_id=tenant.id)
    (failed,) = [e for e in events if e.action == "extraction.enqueue_failed"]
    assert failed.details == {"error": "ConnectionError"}


# --- batch path -------------------------------------------------------------------


class _FakeBatchASR:
    name = "fake-batch"
    model = "fake-batch-model"

    async def transcribe_file(
        self, audio: bytes, *, filename: str, language: str | None = None, locale: str | None = None
    ) -> TranscriptResult:
        return transcript_result(["Me duele la cabeza hace dos días."])


async def test_batch_transcription_job_chains_extraction(
    db_session: AsyncSession, enqueued: EnqueueRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_download(key: str) -> bytes:
        return b"RIFF-fake-audio"

    monkeypatch.setattr(transcription_jobs, "download_audio", fake_download)
    monkeypatch.setattr(transcription_jobs, "get_asr_batch", lambda: _FakeBatchASR())
    tenant = await make_tenant(db_session, "chain-batch")
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.PROCESSING)
    clinical_session.audio_format = "wav"
    await db_session.commit()
    pool = await get_arq_pool()

    await transcription_jobs.transcribe_session_audio(
        {"job_try": 1, "max_tries": 3, "redis": pool}, tenant.id, clinical_session.id
    )

    assert await _session_status(tenant.id, clinical_session.id) == "completed"
    assert enqueued.calls == [(tenant.id, clinical_session.id, "auto")]

    # ...and running the chained job turns that transcript into a version.
    fake = FakeLLMProvider().script(
        "clinical.extract", draft(chief_complaint=[fact("dolor de cabeza", 0)])
    )
    with override_llm(fake, "llm.extractor"):
        await extract_session(
            {
                "job_try": 1,
                "max_tries": 3,
                "redis": pool,
                "job_id": auto_job_id(clinical_session.id),
            },
            tenant.id,
            clinical_session.id,
        )
    async with get_session_factory()() as db:
        row = await get_latest_extraction(db, tenant_id=tenant.id, session_id=clinical_session.id)
    assert row is not None and row.status == "completed" and row.fact_count == 1


# --- realtime paths -----------------------------------------------------------------


async def test_realtime_idle_timeout_completion_chains_extraction(
    db_session: AsyncSession, enqueued: EnqueueRecorder
) -> None:
    tenant = await make_tenant(db_session, "chain-idle")
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.ACTIVE)
    clinical_session.last_chunk_at = datetime.now(UTC) - timedelta(minutes=5)
    await db_session.commit()
    transcript = await get_or_create_transcript(
        db_session,
        tenant_id=tenant.id,
        session_id=clinical_session.id,
        provider="fake-realtime",
        model="fake-realtime-model",
    )
    await append_segment(
        db_session,
        tenant_id=tenant.id,
        transcript=transcript,
        segment=TranscriptSegment(
            index=0,
            text="tengo tos",
            start_seconds=0.0,
            end_seconds=1.0,
            words=[],
            confidence=None,
            low_confidence=False,
        ),
    )
    await db_session.commit()

    await session_stream._idle_watchdog(
        tenant.id, clinical_session.id, 0.01, realtime_provider="fake-realtime"
    )

    assert await _session_status(tenant.id, clinical_session.id) == "completed"
    assert enqueued.calls == [(tenant.id, clinical_session.id, "auto")]


class _FakeRealtimeTranscriber:
    """Stands in for the asr.realtime adapter: the first audio chunk yields
    one final segment."""

    name = "fake-realtime"
    model = "fake-realtime-model"
    timing_source: TimingSource = "audio_clock"
    locale_pack_used: str | None = None
    locale_pack_fallback = False

    def __init__(self, *, on_final_segment: Any = None, **_: Any) -> None:
        self._on_final_segment = on_final_segment
        self._emitted = False

    async def __aenter__(self) -> "_FakeRealtimeTranscriber":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None

    async def append_pcm16(self, audio: bytes) -> None:
        if not self._emitted and self._on_final_segment is not None:
            self._emitted = True
            await self._on_final_segment(
                TranscriptSegment(
                    index=0,
                    text="me duele la garganta",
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


async def test_realtime_clean_end_chains_extraction(
    db_session: AsyncSession,
    enqueued: EnqueueRecorder,
    monkeypatch: pytest.MonkeyPatch,
    ws_client: httpx.AsyncClient,
) -> None:
    monkeypatch.setattr(session_stream, "realtime_asr_available", lambda codec, rate: True)
    monkeypatch.setattr(
        session_stream, "get_asr_realtime", lambda **kw: _FakeRealtimeTranscriber(**kw)
    )
    tenant = await make_tenant(db_session, "chain-realtime-end")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.CREATED)
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    url = f"ws://test/v1/sessions/{clinical_session.id}/stream"

    received: list[dict[str, Any]] = []
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 24000})
        assert (await ws.receive_json())["type"] == "started"
        await ws.send_bytes(encode_chunk_frame(0, b"\x00\x00" * 2400))

        async def receive_until_completed() -> None:
            while True:
                message = await ws.receive_json()
                received.append(message)
                if message.get("type") == "ack":
                    await ws.send_json({"type": "end"})
                if message.get("type") == "state" and message.get("status") == "completed":
                    return

        await asyncio.wait_for(receive_until_completed(), timeout=20)

    assert any(m.get("type") == "transcript" and m.get("partial") is False for m in received)
    assert await _session_status(tenant.id, clinical_session.id) == "completed"
    async with get_session_factory()() as db:
        transcript = await get_transcript_by_session(
            db, tenant_id=tenant.id, session_id=clinical_session.id
        )
    assert transcript is not None and transcript.provider == "fake-realtime"
    assert enqueued.calls == [(tenant.id, clinical_session.id, "auto")]


# --- the queue itself -----------------------------------------------------------------


@pytest.fixture
async def pool() -> ArqRedis:
    return await get_arq_pool()


async def test_enqueue_extraction_queues_the_registered_job(
    db_session: AsyncSession, pool: ArqRedis
) -> None:
    tenant = await make_tenant(db_session, "chain-enqueue")
    clinical_session = await make_session(db_session, tenant.id)
    await db_session.commit()
    created: list[str] = []
    try:
        auto = await enqueue_extraction(tenant.id, clinical_session.id)
        assert auto == auto_job_id(clinical_session.id)
        created.append(auto)
        # The automatic run is enqueued at most once per session.
        assert await enqueue_extraction(tenant.id, clinical_session.id) is None
        first = await enqueue_extraction(tenant.id, clinical_session.id, trigger="rerun")
        second = await enqueue_extraction(tenant.id, clinical_session.id, trigger="rerun")
        assert first is not None and second is not None and first != second
        created += [first, second]
        for job_id in created:
            assert await pool.exists(job_key_prefix + job_id) == 1
    finally:
        for job_id in created:
            await pool.delete(job_key_prefix + job_id)
            await pool.zrem(default_queue_name, job_id)


def test_worker_registers_extract_session_with_a_long_timeout() -> None:
    functions = {f.name: f for f in map(func, WorkerSettings.functions)}
    assert {"transcribe_session_audio", JOB_NAME} <= set(functions)
    timeout = functions[JOB_NAME].timeout_s
    assert timeout is not None and timeout > get_settings().extraction_timeout_seconds > 300
