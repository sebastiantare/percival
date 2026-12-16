"""Note generation chained after extraction -- extraction/jobs.py enqueues the
default-lens note once an extraction version completes (plan 2026-11-22
WP3), switchable with Settings.notes_auto_enabled. Also: enqueue failures,
the real ARQ enqueue and the worker registration."""

from collections.abc import Iterator

import pytest
from arq.connections import ArqRedis
from arq.constants import default_queue_name, job_key_prefix
from arq.worker import func
from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.audit import list_recent
from percival.config import get_settings
from percival.db.session import get_session_factory
from percival.extraction import jobs as extraction_jobs
from percival.extraction.service import get_latest_extraction
from percival.llm.base import LLMRefusalError
from percival.llm.fake_provider import FakeLLMProvider, FakeRefusal
from percival.llm.registry import override_llm
from percival.notes.jobs import (
    JOB_NAME,
    auto_job_id,
    enqueue_note,
    generate_note,
)
from percival.notes.service import list_session_notes
from percival.platform.queue import WorkerSettings, get_arq_pool
from tests.extraction_fakes import (
    make_session,
    make_tenant,
    make_transcript,
    purge_extraction_dead_letters,
    transcript_result,
)
from tests.notes_fakes import (
    CONSULTATION,
    EXTRACT_PROMPT_NAME,
    NOTE_PROMPT_NAME,
    consultation_draft,
    soap_draft,
)


class NoteEnqueueRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str, str]] = []

    async def __call__(
        self, tenant_id: str, session_id: str, *, extraction_id: str, lens: str, trigger: str
    ) -> str:
        self.calls.append((tenant_id, session_id, extraction_id, lens, trigger))
        return auto_job_id(session_id, extraction_id)


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> NoteEnqueueRecorder:
    recorder = NoteEnqueueRecorder()
    monkeypatch.setattr(extraction_jobs, "enqueue_note", recorder)
    return recorder


@pytest.fixture
async def pool() -> ArqRedis:
    return await get_arq_pool()


@pytest.fixture
def fake_llm() -> Iterator[FakeLLMProvider]:
    fake = FakeLLMProvider()
    fake.script(EXTRACT_PROMPT_NAME, consultation_draft())
    fake.script(NOTE_PROMPT_NAME, soap_draft())
    with override_llm(fake, "llm.extractor", "llm.notes"):
        yield fake


async def _completed_session(db: AsyncSession, name: str) -> tuple[str, str]:
    tenant = await make_tenant(db, name)
    clinical_session = await make_session(db, tenant.id)
    await db.commit()
    await make_transcript(db, tenant.id, clinical_session.id, transcript_result(CONSULTATION))
    return tenant.id, clinical_session.id


async def _extract(pool: ArqRedis, tenant_id: str, session_id: str) -> None:
    await extraction_jobs.extract_session(
        {
            "job_try": 1,
            "max_tries": 3,
            "redis": pool,
            "job_id": extraction_jobs.auto_job_id(session_id),
        },
        tenant_id,
        session_id,
    )


async def test_extraction_completion_generates_the_default_lens_note(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    enqueued: NoteEnqueueRecorder,
) -> None:
    """Scenario: Note generated after session end, with auto-generation on
    (the default): extraction completes -> SOAP note job enqueued -> the job
    stores the note."""
    assert get_settings().notes_auto_enabled is True
    tenant_id, session_id = await _completed_session(db_session, "note-chain")

    await _extract(pool, tenant_id, session_id)

    async with get_session_factory()() as db:
        extraction = await get_latest_extraction(db, tenant_id=tenant_id, session_id=session_id)
    assert extraction is not None and extraction.status == "completed"
    assert enqueued.calls == [(tenant_id, session_id, extraction.id, "soap", "auto")]

    # ...and running the chained job turns that extraction into a note.
    _, _, extraction_id, lens, trigger = enqueued.calls[0]
    await generate_note(
        {
            "job_try": 1,
            "max_tries": 3,
            "redis": pool,
            "job_id": auto_job_id(session_id, extraction_id),
        },
        tenant_id,
        session_id,
        extraction_id,
        lens,
        "auto",
    )
    async with get_session_factory()() as db:
        (note,) = await list_session_notes(db, tenant_id=tenant_id, session_id=session_id)
    assert (note.lens, note.trigger, note.status) == ("soap", "auto", "draft")
    assert note.extraction_id == extraction.id and note.title == "Cefalea tensional"
    assert trigger == "auto"


async def test_auto_notes_can_be_switched_off(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    enqueued: NoteEnqueueRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "notes_auto_enabled", False)
    tenant_id, session_id = await _completed_session(db_session, "note-chain-off")

    await _extract(pool, tenant_id, session_id)

    assert enqueued.calls == []


async def test_failed_extraction_does_not_start_a_note(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    enqueued: NoteEnqueueRecorder,
) -> None:
    tenant_id, session_id = await _completed_session(db_session, "note-chain-failed")
    fake_llm.script(EXTRACT_PROMPT_NAME, FakeRefusal())

    with pytest.raises(LLMRefusalError):
        await _extract(pool, tenant_id, session_id)
    await purge_extraction_dead_letters(pool)

    assert enqueued.calls == []


async def test_note_enqueue_failure_is_audited_and_the_extraction_stands(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken_enqueue(*args: object, **kwargs: object) -> str:
        raise ConnectionError("redis is down (test)")

    monkeypatch.setattr(extraction_jobs, "enqueue_note", broken_enqueue)
    tenant_id, session_id = await _completed_session(db_session, "note-chain-broken")

    await _extract(pool, tenant_id, session_id)

    async with get_session_factory()() as db:
        extraction = await get_latest_extraction(db, tenant_id=tenant_id, session_id=session_id)
        events = await list_recent(db, tenant_id=tenant_id)
    assert extraction is not None and extraction.status == "completed"
    (failed,) = [e for e in events if e.action == "note.enqueue_failed"]
    assert failed.details == {"extraction_id": extraction.id, "error": "ConnectionError"}


async def test_enqueue_note_queues_the_registered_job(
    db_session: AsyncSession, pool: ArqRedis
) -> None:
    tenant = await make_tenant(db_session, "note-enqueue")
    clinical_session = await make_session(db_session, tenant.id)
    await db_session.commit()
    extraction_id = "01JEXTRACTIONFORTHEQUEUE00"
    created: list[str] = []
    try:
        auto = await enqueue_note(
            tenant.id, clinical_session.id, extraction_id=extraction_id, lens="soap"
        )
        assert auto == auto_job_id(clinical_session.id, extraction_id)
        created.append(auto)
        # One automatic note per extraction version.
        assert (
            await enqueue_note(
                tenant.id, clinical_session.id, extraction_id=extraction_id, lens="soap"
            )
            is None
        )
        first = await enqueue_note(
            tenant.id,
            clinical_session.id,
            extraction_id=extraction_id,
            lens="gastroenterology",
            trigger="request",
        )
        second = await enqueue_note(
            tenant.id,
            clinical_session.id,
            extraction_id=extraction_id,
            lens="gastroenterology",
            trigger="request",
        )
        assert first is not None and second is not None and first != second
        assert first.startswith(f"note:{clinical_session.id}:request:")
        created += [first, second]
        for job_id in created:
            assert await pool.exists(job_key_prefix + job_id) == 1
    finally:
        for job_id in created:
            await pool.delete(job_key_prefix + job_id)
            await pool.zrem(default_queue_name, job_id)


def test_worker_registers_generate_note_with_a_long_timeout() -> None:
    functions = {f.name: f for f in map(func, WorkerSettings.functions)}
    assert JOB_NAME in functions
    timeout = functions[JOB_NAME].timeout_s
    assert timeout is not None and timeout > get_settings().notes_timeout_seconds
