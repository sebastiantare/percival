"""Batch transcription stage failure handling (transcripts/jobs.py,
platform/queue.py; WP4a item 1) against the real Postgres and Redis, with
the ASR provider and the audio download replaced by fakes.

ARQ 0.28 retries a job only when it raises arq.Retry; any other exception
fails it at once, and a job that outlives its ARQ timeout is cancelled
without its handlers running. These tests pin the consequences: transient
failures retry, terminal ones (and exhausted retries, and timeouts) mark
the session failed with an audit event, a session.failed webhook and a
dead-letter entry -- none of them carrying PHI. One test drives a real ARQ
worker (burst mode, private queue) to show the first-try case end to end.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest
from arq import Retry
from arq.connections import ArqRedis
from arq.worker import Worker, func
from botocore.exceptions import ClientError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from ulid import ULID

from percival.api.v1 import session_audio
from percival.app import create_app
from percival.asr.base import ASRProviderError, ASRTransientError
from percival.asr.models import TranscriptResult
from percival.compliance.audit import list_recent
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
from percival.platform.auth import issue_api_key
from percival.platform.queue import DEAD_LETTER_KEY, WorkerSettings, get_arq_pool
from percival.transcripts import finalize
from percival.transcripts import jobs as transcription_jobs
from percival.transcripts.jobs import (
    JOB_NAME,
    TranscriptionInputError,
    TranscriptionPersistenceError,
    transcribe_session_audio,
)
from percival.transcripts.models import TranscriptSegment
from tests.extraction_fakes import WebhookRecorder, make_session, make_tenant, transcript_result

PHI = "paciente-con-dolor-toracico"


class _ScriptedASR:
    name = "fake-batch"
    model = "fake-batch-model"

    def __init__(self, outcome: BaseException | Callable[[], Awaitable[TranscriptResult]]) -> None:
        self._outcome = outcome
        self.calls = 0

    async def transcribe_file(
        self, audio: bytes, *, filename: str, language: str | None = None, locale: str | None = None
    ) -> TranscriptResult:
        self.calls += 1
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return await self._outcome()


@pytest.fixture
async def pool() -> ArqRedis:
    return await get_arq_pool()


@pytest.fixture
async def dead_letters(pool: ArqRedis) -> AsyncIterator[list[dict[str, Any]]]:
    """Collects (and removes) the dead-letter entries this stage writes."""
    collected: list[dict[str, Any]] = []
    yield collected
    for raw in await pool.lrange(DEAD_LETTER_KEY, 0, -1):  # type: ignore[misc]
        entry = json.loads(raw)
        if entry["job_name"] == JOB_NAME:
            await pool.lrem(DEAD_LETTER_KEY, 0, raw)  # type: ignore[misc]


async def _dead_letters_of(pool: ArqRedis, tenant_id: str) -> list[dict[str, Any]]:
    entries = [json.loads(raw) for raw in await pool.lrange(DEAD_LETTER_KEY, 0, -1)]  # type: ignore[misc]
    return [e for e in entries if e["job_name"] == JOB_NAME and e["tenant_id"] == tenant_id]


@pytest.fixture
def webhooks(monkeypatch: pytest.MonkeyPatch) -> WebhookRecorder:
    recorder = WebhookRecorder()
    monkeypatch.setattr(transcription_jobs, "_http_client", recorder.client)
    return recorder


@pytest.fixture(autouse=True)
def _fake_download(monkeypatch: pytest.MonkeyPatch) -> None:
    async def download(key: str) -> bytes:
        return b"RIFF-fake-audio"

    monkeypatch.setattr(transcription_jobs, "download_audio", download)


@pytest.fixture(autouse=True)
def _no_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    async def enqueue(*args: Any, **kwargs: Any) -> str:
        return "extract:test"

    monkeypatch.setattr(finalize, "enqueue_extraction", enqueue)


def _use_asr(monkeypatch: pytest.MonkeyPatch, asr: _ScriptedASR) -> _ScriptedASR:
    monkeypatch.setattr(transcription_jobs, "get_asr_batch", lambda: asr)
    return asr


async def _processing_session(
    db: AsyncSession, name: str, webhooks: WebhookRecorder | None = None
) -> tuple[str, str]:
    tenant = await make_tenant(db, name)
    clinical_session = await make_session(db, tenant.id, status=SessionStatus.PROCESSING)
    clinical_session.audio_format = "wav"
    await db.commit()
    if webhooks is not None:
        await webhooks.register(db, tenant.id)
    return tenant.id, clinical_session.id


def _ctx(pool: ArqRedis, job_try: int) -> dict[str, Any]:
    # What ARQ really passes: no max_tries (platform/queue.py).
    return {"job_id": "transcribe:test", "job_try": job_try, "redis": pool}


async def _status(tenant_id: str, session_id: str) -> str:
    async with get_session_factory()() as db:
        row = await (await TenantScopedRepository.create(db, tenant_id, ClinicalSession)).get(
            session_id
        )
        assert row is not None
        return row.status


async def _failure_events(tenant_id: str) -> list[dict[str, Any]]:
    async with get_session_factory()() as db:
        events = await list_recent(db, tenant_id=tenant_id)
    return [e.details or {} for e in events if e.action == "session.transcription_failed"]


async def test_terminal_failure_on_the_first_attempt_fails_the_session(
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
    webhooks: WebhookRecorder,
    dead_letters: list[dict[str, Any]],
) -> None:
    """Before WP4a a first-try failure left the session in processing, with
    no audit entry and no dead letter: ARQ does not retry it, and the job
    believed a later attempt would come."""
    tenant_id, session_id = await _processing_session(db_session, "tx-terminal", webhooks)
    _use_asr(monkeypatch, _ScriptedASR(ASRProviderError(f"HTTP 400: {PHI}")))

    with pytest.raises(ASRProviderError):
        await transcribe_session_audio(_ctx(pool, 1), tenant_id, session_id)

    assert await _status(tenant_id, session_id) == "failed"
    (details,) = await _failure_events(tenant_id)
    assert details == {"error_code": "asr_provider_error", "stage": "transcription", "job_try": 1}
    assert webhooks.of_type("session.failed") == [
        {
            "session_id": session_id,
            "status": "failed",
            "error_code": "asr_provider_error",
            "error_stage": "transcription",
        }
    ]
    (entry,) = await _dead_letters_of(pool, tenant_id)
    assert entry["error"] == "asr_provider_error"
    everything = json.dumps([details, webhooks.events, entry])
    assert PHI not in everything


async def test_transient_failure_retries_then_fails_on_the_last_attempt(
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
    dead_letters: list[dict[str, Any]],
) -> None:
    tenant_id, session_id = await _processing_session(db_session, "tx-transient")
    _use_asr(monkeypatch, _ScriptedASR(ASRTransientError("HTTP 429 (test)")))

    with pytest.raises(Retry):
        await transcribe_session_audio(_ctx(pool, 1), tenant_id, session_id)
    assert await _status(tenant_id, session_id) == "processing"
    assert await _failure_events(tenant_id) == []
    assert await _dead_letters_of(pool, tenant_id) == []

    with pytest.raises(ASRTransientError):
        await transcribe_session_audio(_ctx(pool, 3), tenant_id, session_id)
    assert await _status(tenant_id, session_id) == "failed"
    (details,) = await _failure_events(tenant_id)
    assert details["error_code"] == "asr_provider_unavailable" and details["job_try"] == 3
    (entry,) = await _dead_letters_of(pool, tenant_id)
    assert entry["error"] == "asr_provider_unavailable"


async def test_slow_attempt_times_out_inside_the_job(
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
    dead_letters: list[dict[str, Any]],
) -> None:
    """The worker's own timeout would cancel the job without running any
    handler; the stage's shorter limit turns a hang into a TimeoutError it
    handles (retry, then failed)."""
    tenant_id, session_id = await _processing_session(db_session, "tx-timeout")
    monkeypatch.setattr(get_settings(), "transcription_timeout_seconds", 0.05)

    async def never() -> TranscriptResult:
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    _use_asr(monkeypatch, _ScriptedASR(never))

    with pytest.raises(Retry):
        await transcribe_session_audio(_ctx(pool, 1), tenant_id, session_id)
    with pytest.raises(TimeoutError):
        await transcribe_session_audio(_ctx(pool, 3), tenant_id, session_id)

    assert await _status(tenant_id, session_id) == "failed"
    (details,) = await _failure_events(tenant_id)
    assert details["error_code"] == "transcription_timeout"
    assert transcription_jobs.job_timeout_seconds() > 0.05  # ARQ's limit sits above it


async def test_audio_missing_from_storage_is_final_at_once(
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
    dead_letters: list[dict[str, Any]],
) -> None:
    tenant_id, session_id = await _processing_session(db_session, "tx-no-audio")

    async def missing(key: str) -> bytes:
        raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "gone"}}, "GetObject")

    monkeypatch.setattr(transcription_jobs, "download_audio", missing)
    asr = _use_asr(monkeypatch, _ScriptedASR(ASRProviderError("unused")))

    with pytest.raises(TranscriptionInputError):
        await transcribe_session_audio(_ctx(pool, 1), tenant_id, session_id)

    assert asr.calls == 0
    assert await _status(tenant_id, session_id) == "failed"
    (details,) = await _failure_events(tenant_id)
    assert details["error_code"] == "transcription_input_missing"


async def test_database_error_text_never_reaches_audit_or_the_job_error(
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
    dead_letters: list[dict[str, Any]],
) -> None:
    """WP4a item 2: the old handler wrote str(exc) into the audit details --
    for a SQLAlchemy error that is the statement and its parameters, i.e.
    the transcript."""
    tenant_id, session_id = await _processing_session(db_session, "tx-db-error")

    async def good_result() -> TranscriptResult:
        return transcript_result([f"Tengo {PHI}."])

    _use_asr(monkeypatch, _ScriptedASR(good_result))

    async def broken_persist(*args: Any, **kwargs: Any) -> None:
        raise IntegrityError(
            "INSERT INTO transcripts (text) VALUES (%(text)s)", {"text": PHI}, Exception("boom")
        )

    monkeypatch.setattr(transcription_jobs, "persist_transcript", broken_persist)

    with pytest.raises(TranscriptionPersistenceError) as raised:
        await transcribe_session_audio(_ctx(pool, 1), tenant_id, session_id)

    assert PHI not in str(raised.value)
    (details,) = await _failure_events(tenant_id)
    assert details["error_code"] == "transcription_persistence_failed"
    assert PHI not in json.dumps(details)
    assert PHI not in json.dumps(await _dead_letters_of(pool, tenant_id))


async def test_engine_hides_statement_parameters_in_errors(db_session: AsyncSession) -> None:
    """hide_parameters on the engine: a database error's text no longer
    lists the bound values (here a segment's text) -- that text reaches
    logs through ARQ and tracebacks."""
    tenant = await make_tenant(db_session, "tx-hide-params")
    await db_session.commit()
    repo = await TenantScopedRepository.create(db_session, tenant.id, TranscriptSegment)
    repo.add(
        TranscriptSegment(
            tenant_id=tenant.id,
            transcript_id=str(ULID()),  # no such transcript: FK violation
            index=0,
            text=PHI,
            start_seconds=0.0,
            end_seconds=1.0,
            words=[],
        )
    )
    with pytest.raises(IntegrityError) as raised:
        await db_session.flush()
    await db_session.rollback()

    assert PHI not in str(raised.value)
    assert "hide_parameters" in str(raised.value)


async def test_completed_session_is_left_alone(
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
    dead_letters: list[dict[str, Any]],
) -> None:
    tenant = await make_tenant(db_session, "tx-completed")
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.COMPLETED)
    clinical_session.audio_format = "wav"
    await db_session.commit()
    asr = _use_asr(monkeypatch, _ScriptedASR(ASRProviderError("unused")))

    await transcribe_session_audio(_ctx(pool, 1), tenant.id, clinical_session.id)

    assert asr.calls == 0
    assert await _status(tenant.id, clinical_session.id) == "completed"


async def test_real_worker_records_a_first_try_failure(
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
    dead_letters: list[dict[str, Any]],
) -> None:
    """Through ARQ itself (burst worker on a private queue, the stage as
    WorkerSettings registers it): one run, no retry, session failed."""
    tenant_id, session_id = await _processing_session(db_session, "tx-real-worker")
    asr = _use_asr(monkeypatch, _ScriptedASR(ASRProviderError("HTTP 401 (test)")))
    queue = f"percival:test:{ULID()}"
    (registered,) = [f for f in map(func, WorkerSettings.functions) if f.name == JOB_NAME]

    job = await pool.enqueue_job(
        JOB_NAME, tenant_id, session_id, _job_id=f"transcribe:{session_id}", _queue_name=queue
    )
    assert job is not None
    worker = Worker(
        functions=[registered],
        queue_name=queue,
        redis_pool=pool,
        burst=True,
        handle_signals=False,
        poll_delay=0.05,
    )
    await asyncio.wait_for(worker.async_run(), timeout=30)

    assert (worker.jobs_failed, worker.jobs_retried, asr.calls) == (1, 0, 1)
    assert await _status(tenant_id, session_id) == "failed"
    (details,) = await _failure_events(tenant_id)
    assert details["error_code"] == "asr_provider_error"
    await pool.delete(f"arq:result:transcribe:{session_id}")


# --- the upload endpoint ---------------------------------------------------------------------


async def test_upload_whose_job_cannot_be_queued_fails_the_session(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The upload commits PROCESSING before enqueuing; a queue failure used
    to leave the session processing with no job to move it on."""

    async def redis_down() -> ArqRedis:
        raise ConnectionError("redis is down (test)")

    monkeypatch.setattr(session_audio, "get_arq_pool", redis_down)
    tenant = await make_tenant(db_session, "tx-upload-enqueue")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.CREATED)
    await db_session.commit()

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            f"/v1/sessions/{clinical_session.id}/audio",
            files={"file": ("audio.wav", b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 100)},
            headers={"Authorization": f"Bearer {issued.raw_key}"},
        )

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "service_unavailable"
    assert await _status(tenant.id, clinical_session.id) == "failed"
    (details,) = await _failure_events(tenant.id)
    assert details == {
        "error_code": "transcription_enqueue_failed",
        "stage": "transcription",
        "error": "ConnectionError",
    }
