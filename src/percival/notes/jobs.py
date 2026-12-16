"""Clinical note pipeline stage -- design.md D1 (idempotent, retryable stage)
and D2 (notes come from the extraction, never from the raw transcript),
specs/note-generation; plan 2026-11-22 WP3.

completed extraction -> facts with their paths -> llm.notes (structured
output, one schema per lens: notes/draft.py) -> citation check, provenance
and review flags (notes/assembly.py) -> a new draft note with version 1
(notes/service.py) -> audit event and webhook `note.generated`.

Enqueued two ways (enqueue_note), always naming the extraction version the
note is built from:
- automatically by extraction/jobs.py once an extraction version completes,
  with the default lens, when Settings.notes_auto_enabled is on; job id
  "note:<session>:auto:<extraction>" -- one automatic note per extraction
  version;
- by POST /v1/sessions/{id}/notes with any lens; job id
  "note:<session>:request:<ulid>", unique per request. Each request makes a
  separate note: regenerating with another lens never touches existing
  notes.

Retries mirror the extraction stage: transient failures (rate limiting,
transport, timeouts, provider 5xx, database connection errors) raise
arq.Retry until the last attempt; everything else (refusal, truncation,
schema validation after the guided retry, credentials, a missing
extraction, an unknown lens) is final at once. A final failure stores no
note; it is recorded as a `note.failed` audit event and webhook and a
dead-letter entry. A retried job that finds its note already stored stops.

Nothing here logs or stores PHI: logs, audit details, webhook payloads and
dead-letter entries carry ids, counts and error codes only.
"""

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

import httpx
from arq import Retry
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from ulid import ULID

from percival.compliance.audit import record_event
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.errors import PercivalError
from percival.extraction.models import STATUS_COMPLETED, Extraction
from percival.extraction.schema import ClinicalExtraction, FactRef, iter_facts
from percival.extraction.service import get_extraction, load_payload
from percival.ingestion.models import Session
from percival.llm.base import (
    LLMProviderError,
    LLMRateLimitError,
    LLMResult,
    LLMTransportError,
)
from percival.llm.registry import get_llm
from percival.notes.assembly import AssembledNote, assemble_note
from percival.notes.draft import (
    NOTE_PROMPT,
    build_draft_schema,
    negated_paths,
    parse_draft,
    render_facts,
    render_lens_sections,
)
from percival.notes.lenses import Lens, get_lens
from percival.notes.models import Note, NoteTrigger, NoteVersion
from percival.notes.service import create_generated_note, get_note_by_job
from percival.platform.queue import (
    enqueue_stage,
    get_arq_pool,
    is_final_attempt,
    record_dead_letter,
)
from percival.platform.webhooks import dispatch_event

logger = logging.getLogger(__name__)

JOB_NAME = "generate_note"
# Headroom above Settings.notes_timeout_seconds for the database work and
# webhook deliveries (10 s timeout per endpoint) around the model call.
JOB_TIMEOUT_MARGIN_SECONDS = 180.0
_RETRY_BASE_DELAY_SECONDS = 15


class NoteGenerationError(PercivalError):
    """A failure of the note stage itself (not of the model)."""

    code = "note_generation_failed"


class NoteInputError(NoteGenerationError):
    code = "note_input_missing"


class NotePersistenceError(NoteGenerationError):
    code = "note_persistence_failed"


class NoteAssemblyError(NoteGenerationError):
    code = "note_assembly_failed"


class NoteStoreUnavailableError(NoteGenerationError):
    """The database dropped the connection while storing: retried."""

    code = "note_store_unavailable"


def auto_job_id(session_id: str, extraction_id: str) -> str:
    return f"note:{session_id}:auto:{extraction_id}"


def request_job_id(session_id: str) -> str:
    return f"note:{session_id}:request:{ULID()}"


def job_timeout_seconds() -> float:
    """The ARQ timeout for generate_note (platform/queue.py)."""
    return get_settings().notes_timeout_seconds + JOB_TIMEOUT_MARGIN_SECONDS


async def enqueue_note(
    tenant_id: str,
    session_id: str,
    *,
    extraction_id: str,
    lens: str,
    trigger: NoteTrigger = "auto",
    job_id: str | None = None,
) -> str | None:
    """Queues a note generation; returns its job id, or None when that job
    id is already queued (the automatic note of an extraction enqueued
    twice). `job_id` lets a caller fix the id beforehand (POST
    /v1/sessions/{id}/notes audits it before enqueuing)."""
    if job_id is None:
        job_id = (
            auto_job_id(session_id, extraction_id)
            if trigger == "auto"
            else request_job_id(session_id)
        )
    pool = await get_arq_pool()
    created = await enqueue_stage(
        pool, JOB_NAME, tenant_id, session_id, extraction_id, lens, trigger, job_id=job_id
    )
    return job_id if created else None


def _http_client() -> httpx.AsyncClient:
    # Seam for tests (webhook deliveries through a mock transport).
    return httpx.AsyncClient()


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "note_timeout"
    if isinstance(exc, PercivalError):
        return exc.code
    return type(exc).__name__


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, LLMRateLimitError | LLMTransportError | TimeoutError | ConnectionError):
        return True
    if isinstance(exc, OperationalError | InterfaceError | NoteStoreUnavailableError):
        return True
    if type(exc) is LLMProviderError:
        # A non-2xx answer no subclass covers: retry server-side errors
        # (5xx, 529 overloaded), not request errors (4xx).
        return exc.upstream_status is None or exc.upstream_status >= 500
    return False


async def generate_note(
    ctx: dict[str, Any],
    tenant_id: str,
    session_id: str,
    extraction_id: str,
    lens: str,
    trigger: NoteTrigger = "auto",
) -> None:
    job_id = ctx.get("job_id")
    job_try = int(ctx.get("job_try", 1))
    try:
        await _run(tenant_id, session_id, extraction_id, lens, trigger, job_id)
    except Exception as exc:
        code = _error_code(exc)
        if is_retryable(exc) and not is_final_attempt(ctx):
            delay = _RETRY_BASE_DELAY_SECONDS * job_try
            logger.warning(
                "Note generation for session %s failed on attempt %d (%s); retrying in %d s",
                session_id,
                job_try,
                code,
                delay,
            )
            raise Retry(defer=delay) from exc
        logger.warning(
            "Note generation for session %s failed for good on attempt %d (%s)",
            session_id,
            job_try,
            code,
        )
        await _record_failure(
            tenant_id,
            session_id,
            extraction_id,
            lens,
            trigger,
            job_id,
            exc,
            code=code,
            job_try=job_try,
        )
        try:
            await record_dead_letter(
                ctx["redis"],
                job_name=JOB_NAME,
                args=(tenant_id, session_id, extraction_id, lens, trigger),
                error=code,
                tenant_id=tenant_id,
            )
        except Exception as dl_exc:
            logger.error(
                "Could not dead-letter the note generation for session %s (%s)",
                session_id,
                type(dl_exc).__name__,
            )
        raise


async def _call_model(
    lens: Lens, clinical: ClinicalExtraction, facts: Sequence[FactRef], locale: str
) -> LLMResult[BaseModel]:
    settings = get_settings()
    llm = get_llm("llm.notes")
    async with asyncio.timeout(settings.notes_timeout_seconds):
        return await llm.complete_structured(
            prompt=NOTE_PROMPT,
            variables={
                "locale": locale,
                "lens_name": lens.name,
                "lens_instruction": lens.instruction,
                "sections": render_lens_sections(lens),
                "facts": render_facts(facts, negated=negated_paths(clinical)),
            },
            schema=build_draft_schema(lens),
        )


async def _load_extraction(
    db: AsyncSession, *, tenant_id: str, session_id: str, extraction_id: str
) -> tuple[Extraction, ClinicalExtraction]:
    extraction = await get_extraction(db, tenant_id=tenant_id, extraction_id=extraction_id)
    if extraction is None or extraction.session_id != session_id:
        raise NoteInputError(
            f"Extraction {extraction_id} does not exist for session {session_id}."
        )
    clinical = load_payload(extraction) if extraction.status == STATUS_COMPLETED else None
    if clinical is None:
        raise NoteInputError(f"Extraction {extraction_id} did not complete; no note can be built.")
    return extraction, clinical


async def _run(
    tenant_id: str,
    session_id: str,
    extraction_id: str,
    lens_key: str,
    trigger: NoteTrigger,
    job_id: str | None,
) -> None:
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        clinical_session = await repo.get(session_id)
        if clinical_session is None:
            logger.warning("Note generation skipped: session %s is missing", session_id)
            return
        locale = clinical_session.locale

        if job_id is not None and await get_note_by_job(
            db, tenant_id=tenant_id, session_id=session_id, job_id=job_id
        ):
            logger.warning("Note job %s already stored a note; nothing to do", job_id)
            return

        lens = get_lens(lens_key)
        extraction, clinical = await _load_extraction(
            db, tenant_id=tenant_id, session_id=session_id, extraction_id=extraction_id
        )
        facts = list(iter_facts(clinical))
        # End the read transaction before the (long) model call: no
        # connection or lock is held while waiting on the provider.
        await db.commit()

        llm_result: LLMResult[BaseModel] | None = None
        try:
            if not facts:
                logger.warning(
                    "Extraction %s of session %s has no facts; storing an empty %s note",
                    extraction_id,
                    session_id,
                    lens.key,
                )
                assembled = assemble_note(lens, None, clinical)
            else:
                llm_result = await _call_model(lens, clinical, facts, locale)
                assembled = assemble_note(lens, parse_draft(llm_result.output, lens), clinical)
        except ValidationError as exc:
            # A pydantic error's text quotes the offending input (PHI).
            raise NoteAssemblyError(
                f"Assembling the note of session {session_id} failed "
                f"({exc.error_count()} validation error(s))."
            ) from None

        note, version = await _store(
            db,
            tenant_id=tenant_id,
            session_id=session_id,
            extraction=extraction,
            lens=lens,
            trigger=trigger,
            job_id=job_id,
            assembled=assembled,
            llm_result=llm_result,
        )
        await notify_note_event(
            db,
            tenant_id=tenant_id,
            event_type="note.generated",
            payload=generated_event_payload(note, version),
        )


async def _store(
    db: AsyncSession,
    *,
    tenant_id: str,
    session_id: str,
    extraction: Extraction,
    lens: Lens,
    trigger: NoteTrigger,
    job_id: str | None,
    assembled: AssembledNote,
    llm_result: LLMResult[BaseModel] | None,
) -> tuple[Note, NoteVersion]:
    try:
        note, version = await create_generated_note(
            db,
            tenant_id=tenant_id,
            session_id=session_id,
            extraction=extraction,
            lens=lens,
            trigger=trigger,
            job_id=job_id,
            assembled=assembled,
            llm_result=llm_result,
        )
        await record_event(
            db,
            tenant_id=tenant_id,
            action="note.generated",
            actor_type="system",
            resource_type="note",
            resource_id=note.id,
            details={
                "note_id": note.id,
                "session_id": session_id,
                "version": version.version,
                "lens": note.lens,
                "lens_version": note.lens_version,
                "extraction_id": note.extraction_id,
                "extraction_version": note.extraction_version,
                "trigger": trigger,
                "section_count": len(assembled.sections),
                "empty_section_count": sum(1 for s in assembled.sections if not s.content),
                "needs_review_count": note.needs_review_count,
                "discarded_citation_count": len(assembled.discarded),
                "uncited_fact_count": len(assembled.uncited_facts),
                "prompt": f"{version.prompt_name}@v{version.prompt_version}"
                if version.prompt_name
                else None,
                "model": version.model,
            },
        )
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        # A SQLAlchemy error's text includes the statement parameters -- the
        # note text, i.e. PHI. Replace it before it reaches any log (ARQ logs
        # the message of a failed job).
        error_cls = (
            NoteStoreUnavailableError
            if isinstance(exc, OperationalError | InterfaceError)
            else NotePersistenceError
        )
        raise error_cls(
            f"Storing the note of session {session_id} failed ({type(exc).__name__})."
        ) from None
    return note, version


def generated_event_payload(note: Note, version: NoteVersion) -> dict[str, object]:
    return {
        "session_id": note.session_id,
        "note_id": note.id,
        "version": version.version,
        "status": note.status,
        "lens": note.lens,
        "lens_version": note.lens_version,
        "extraction_id": note.extraction_id,
        "extraction_version": note.extraction_version,
        "trigger": note.trigger,
        "job_id": note.job_id,
        "needs_review_count": note.needs_review_count,
    }


def signed_event_payload(note: Note) -> dict[str, object]:
    return {
        "session_id": note.session_id,
        "note_id": note.id,
        "version": note.signed_version,
        "status": note.status,
        "lens": note.lens,
        "signed_by": note.signed_by,
        "signed_at": note.signed_at.isoformat() if note.signed_at else None,
    }


async def notify_note_event(
    db: AsyncSession, *, tenant_id: str, event_type: str, payload: dict[str, object]
) -> None:
    """Webhook after the change is committed. A delivery problem never fails
    the stage or the request: the note is stored and readable either way."""
    try:
        async with _http_client() as http_client:
            await dispatch_event(
                db, http_client, tenant_id=tenant_id, event_type=event_type, payload=payload
            )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.warning(
            "Could not dispatch %s for session %s (%s)",
            event_type,
            payload.get("session_id"),
            type(exc).__name__,
        )


async def _record_failure(
    tenant_id: str,
    session_id: str,
    extraction_id: str,
    lens: str,
    trigger: NoteTrigger,
    job_id: str | None,
    exc: Exception,
    *,
    code: str,
    job_try: int,
) -> None:
    llm_error = exc if isinstance(exc, LLMProviderError) else None
    payload: dict[str, object] = {
        "session_id": session_id,
        "status": "failed",
        "lens": lens,
        "extraction_id": extraction_id,
        "trigger": trigger,
        "job_id": job_id,
        "error_code": code,
    }
    try:
        async with get_session_factory()() as db:
            repo = await TenantScopedRepository.create(db, tenant_id, Session)
            if await repo.get(session_id) is None:
                logger.warning("Note failure of missing session %s not recorded", session_id)
                return
            if job_id is not None and await get_note_by_job(
                db, tenant_id=tenant_id, session_id=session_id, job_id=job_id
            ):
                return
            await record_event(
                db,
                tenant_id=tenant_id,
                action="note.failed",
                actor_type="system",
                resource_type="session",
                resource_id=session_id,
                details={
                    "lens": lens,
                    "extraction_id": extraction_id,
                    "trigger": trigger,
                    "job_id": job_id,
                    "error_code": code,
                    "cause": llm_error.cause if llm_error else None,
                    "prompt": str(llm_error.prompt) if llm_error and llm_error.prompt else None,
                    "job_try": job_try,
                },
            )
            await db.commit()
            await notify_note_event(
                db, tenant_id=tenant_id, event_type="note.failed", payload=payload
            )
    except Exception as record_exc:
        logger.error(
            "Could not record the note failure of session %s (%s while recording %s)",
            session_id,
            type(record_exc).__name__,
            code,
        )
