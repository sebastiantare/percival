"""Clinical extraction pipeline stage -- design.md D1 (idempotent, retryable
stage), specs/clinical-extraction; plan 2026-11-22 WP2.

transcript (finalized) -> llm.extractor (structured output, extraction/
draft.py) -> grounding + flags + normalization (extraction/assembly.py) ->
a new immutable Extraction version (extraction/service.py), carrying the
transcript review made concurrently by llm.classifier (the passages a
professional should confirm; extraction/transcript_review.py) -> audit event
and webhook -> the default-lens note is enqueued (notes/jobs.py), when
Settings.notes_auto_enabled is on.

Enqueued two ways (enqueue_extraction):
- automatically by transcripts/finalize.py::complete_session once a
  session's transcript is finalized, on both the batch and the realtime
  path, when Settings.extraction_auto_enabled is on; job id
  "extract:<session>:auto" -- the same session never gets two automatic
  runs;
- by POST /v1/sessions/{id}/extraction/rerun; job id
  "extract:<session>:rerun:<ulid>", unique per request (ARQ refuses a job
  id while an earlier job's result is still kept, so a fixed id would turn
  a re-run within the result TTL into a silent no-op).

Retries: ARQ only retries a job that raises arq.Retry; any other exception
fails it on the spot. So transient failures (rate limiting, transport,
timeouts, provider 5xx, database connection errors) raise Retry until the
last attempt, and everything else (refusal, truncation, schema validation
after the guided retry, bad credentials, a missing transcript) is final at
once. A final failure is never silent: a failed Extraction version, an
`extraction.failed` audit event and webhook, and a dead-letter entry. The
session's own status is untouched either way. A retried job that finds a
version already stored under its job id stops (idempotency).

Nothing here logs or stores PHI: logs, audit details, dead-letter entries
and failed rows carry ids, counts and error codes only.
"""

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from typing import Any

import httpx
from arq import Retry
from pydantic import ValidationError
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from ulid import ULID

from percival.compliance.audit import record_event
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.errors import PercivalError
from percival.extraction.assembly import (
    AssembledExtraction,
    assemble_extraction,
    empty_extraction,
)
from percival.extraction.draft import EXTRACT_PROMPT, ExtractionDraft
from percival.extraction.grounding import CitedSegment
from percival.extraction.models import Extraction, ExtractionTrigger
from percival.extraction.service import (
    create_completed_extraction,
    create_failed_extraction,
    get_extraction_by_job,
)
from percival.extraction.transcript_review import review_transcript
from percival.ingestion.models import Session, SessionStatus
from percival.llm.base import (
    LLMProviderError,
    LLMRateLimitError,
    LLMResult,
    LLMTransportError,
)
from percival.llm.registry import get_llm
from percival.locale.packs import load_locale_pack
from percival.notes.jobs import enqueue_note
from percival.notes.lenses import default_lens_key
from percival.platform.queue import (
    enqueue_stage,
    get_arq_pool,
    is_final_attempt,
    record_dead_letter,
)
from percival.platform.webhooks import dispatch_event
from percival.transcripts.models import TranscriptSegment
from percival.transcripts.service import get_transcript_by_session, list_segments

logger = logging.getLogger(__name__)

JOB_NAME = "extract_session"
# Headroom above Settings.extraction_timeout_seconds for the database work
# and webhook deliveries (10 s timeout per endpoint) around the model call.
JOB_TIMEOUT_MARGIN_SECONDS = 180.0
_RETRY_BASE_DELAY_SECONDS = 15


class ExtractionError(PercivalError):
    """A failure of the extraction stage itself (not of the model)."""

    code = "extraction_failed"


class ExtractionInputError(ExtractionError):
    code = "extraction_input_missing"


class ExtractionPersistenceError(ExtractionError):
    code = "extraction_persistence_failed"


class ExtractionAssemblyError(ExtractionError):
    code = "extraction_assembly_failed"


class ExtractionStoreUnavailableError(ExtractionError):
    """The database dropped the connection while storing: retried."""

    code = "extraction_store_unavailable"


def auto_job_id(session_id: str) -> str:
    return f"extract:{session_id}:auto"


def rerun_job_id(session_id: str) -> str:
    return f"extract:{session_id}:rerun:{ULID()}"


def job_timeout_seconds() -> float:
    """The ARQ timeout for extract_session (platform/queue.py)."""
    return get_settings().extraction_timeout_seconds + JOB_TIMEOUT_MARGIN_SECONDS


async def enqueue_extraction(
    tenant_id: str,
    session_id: str,
    *,
    trigger: ExtractionTrigger = "auto",
    job_id: str | None = None,
) -> str | None:
    """Queues an extraction run; returns its job id, or None when that job
    id is already queued (an automatic run enqueued twice). `job_id` lets a
    caller fix the id beforehand (the rerun endpoint audits it first)."""
    if job_id is None:
        job_id = auto_job_id(session_id) if trigger == "auto" else rerun_job_id(session_id)
    pool = await get_arq_pool()
    created = await enqueue_stage(pool, JOB_NAME, tenant_id, session_id, trigger, job_id=job_id)
    return job_id if created else None


def _http_client() -> httpx.AsyncClient:
    # Seam for tests (webhook deliveries through a mock transport).
    return httpx.AsyncClient()


def select_segments(rows: Sequence[TranscriptSegment]) -> list[TranscriptSegment]:
    """The segments the model sees. Seam for the non-clinical filter
    (specs/transcript-processing: Non-clinical content filtering, tasks
    3.4/3.5 -- not built yet): today every non-empty segment. A citation to
    a segment left out here does not resolve, so the fact citing only it is
    dropped."""
    return [row for row in rows if row.text.strip()]


def render_segments(rows: Sequence[TranscriptSegment]) -> str:
    lines = []
    for row in rows:
        speaker = f"({row.speaker_label}) " if row.speaker_label else ""
        lines.append(f"[{row.index}] {speaker}{' '.join(row.text.split())}")
    return "\n".join(lines)


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "extraction_timeout"
    if isinstance(exc, PercivalError):
        return exc.code
    return type(exc).__name__


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, LLMRateLimitError | LLMTransportError | TimeoutError | ConnectionError):
        return True
    if isinstance(exc, OperationalError | InterfaceError | ExtractionStoreUnavailableError):
        return True
    if type(exc) is LLMProviderError:
        # A non-2xx answer no subclass covers: retry server-side errors
        # (5xx, 529 overloaded), not request errors (4xx).
        return exc.upstream_status is None or exc.upstream_status >= 500
    return False


async def extract_session(
    ctx: dict[str, Any], tenant_id: str, session_id: str, trigger: ExtractionTrigger = "auto"
) -> None:
    job_id = ctx.get("job_id")
    job_try = int(ctx.get("job_try", 1))
    try:
        await _run(tenant_id, session_id, trigger, job_id)
    except Exception as exc:
        code = _error_code(exc)
        if is_retryable(exc) and not is_final_attempt(ctx):
            delay = _RETRY_BASE_DELAY_SECONDS * job_try
            logger.warning(
                "Extraction of session %s failed on attempt %d (%s); retrying in %d s",
                session_id,
                job_try,
                code,
                delay,
            )
            raise Retry(defer=delay) from exc
        logger.warning(
            "Extraction of session %s failed for good on attempt %d (%s)",
            session_id,
            job_try,
            code,
        )
        await _record_failure(
            tenant_id, session_id, trigger, job_id, exc, code=code, job_try=job_try
        )
        try:
            await record_dead_letter(
                ctx["redis"],
                job_name=JOB_NAME,
                args=(tenant_id, session_id, trigger),
                error=code,
                tenant_id=tenant_id,
            )
        except Exception as dl_exc:
            logger.error(
                "Could not dead-letter the extraction of session %s (%s)",
                session_id,
                type(dl_exc).__name__,
            )
        raise


async def _call_model(rows: Sequence[TranscriptSegment], locale: str) -> LLMResult[ExtractionDraft]:
    settings = get_settings()
    llm = get_llm("llm.extractor")
    async with asyncio.timeout(settings.extraction_timeout_seconds):
        return await llm.complete_structured(
            prompt=EXTRACT_PROMPT,
            variables={"locale": locale, "segments": render_segments(rows)},
            schema=ExtractionDraft,
        )


async def _call_models(
    rows: Sequence[TranscriptSegment],
    cited: Sequence[CitedSegment],
    locale: str,
    session_id: str,
) -> tuple[LLMResult[ExtractionDraft], dict[str, Any] | None]:
    """The extractor call and, concurrently, the transcript review
    (extraction/transcript_review.py). Only the extractor can fail the
    stage: the review never raises, and is abandoned when the extractor
    fails (a failed version carries no review)."""
    review = asyncio.create_task(
        review_transcript(render_segments(rows), cited, locale=locale, session_id=session_id)
    )
    try:
        llm_result = await _call_model(rows, locale)
    except BaseException:
        review.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await review
        raise
    return llm_result, await review


async def _run(
    tenant_id: str, session_id: str, trigger: ExtractionTrigger, job_id: str | None
) -> None:
    settings = get_settings()
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        clinical_session = await repo.get(session_id)
        if clinical_session is None or clinical_session.status_enum() != SessionStatus.COMPLETED:
            # Only a completed session has a final transcript. Not a failure
            # of this stage: the session vanished, or was cancelled/failed.
            logger.warning(
                "Extraction skipped for session %s: session is %s",
                session_id,
                "missing" if clinical_session is None else clinical_session.status,
            )
            return
        locale = clinical_session.locale

        if job_id is not None and await get_extraction_by_job(
            db, tenant_id=tenant_id, session_id=session_id, job_id=job_id
        ):
            logger.warning("Extraction job %s already stored a version; nothing to do", job_id)
            return

        transcript = await get_transcript_by_session(db, tenant_id=tenant_id, session_id=session_id)
        if transcript is None:
            raise ExtractionInputError(f"Session {session_id} has no transcript to extract from.")
        transcript_id = transcript.id
        selected = select_segments(
            await list_segments(db, tenant_id=tenant_id, transcript_id=transcript_id)
        )
        # End the read transaction before the (long) model call: no
        # connection or lock is held while waiting on the provider.
        await db.commit()

        llm_result: LLMResult[ExtractionDraft] | None = None
        transcript_review: dict[str, Any] | None = None
        assembled: AssembledExtraction
        if not selected:
            logger.warning(
                "Transcript %s of session %s has no segments; storing an empty extraction",
                transcript_id,
                session_id,
            )
            assembled = empty_extraction()
        else:
            cited = [
                CitedSegment(
                    id=row.id, index=row.index, text=row.text, low_confidence=row.low_confidence
                )
                for row in selected
            ]
            llm_result, transcript_review = await _call_models(
                selected, cited, locale, session_id
            )
            try:
                assembled = assemble_extraction(
                    llm_result.output,
                    cited,
                    review_threshold=settings.extraction_review_confidence_threshold,
                    locale_pack=load_locale_pack(locale).pack,
                )
            except ValidationError as exc:
                # A pydantic error's text quotes the offending input (PHI).
                raise ExtractionAssemblyError(
                    f"Assembling the extraction of session {session_id} failed "
                    f"({exc.error_count()} validation error(s))."
                ) from None

        extraction = await _store(
            db,
            tenant_id=tenant_id,
            session_id=session_id,
            transcript_id=transcript_id,
            trigger=trigger,
            job_id=job_id,
            assembled=assembled,
            llm_result=llm_result,
            transcript_review=transcript_review,
        )
        await _notify(
            db,
            tenant_id=tenant_id,
            event_type="extraction.completed",
            payload=_event_payload(extraction),
        )
        if settings.notes_auto_enabled:
            await _start_note_generation(
                db, tenant_id=tenant_id, session_id=session_id, extraction_id=extraction.id
            )


async def _start_note_generation(
    db: AsyncSession, *, tenant_id: str, session_id: str, extraction_id: str
) -> None:
    """Enqueues the default-lens note for the version just stored (plan
    2026-11-22 WP3). A queue failure must not fail the extraction, which is
    already committed: it is logged and audited, and POST
    /v1/sessions/{id}/notes generates the note by hand."""
    try:
        await enqueue_note(
            tenant_id,
            session_id,
            extraction_id=extraction_id,
            lens=default_lens_key(),
            trigger="auto",
        )
    except Exception as exc:
        logger.warning(
            "Could not enqueue the note for session %s (%s); use POST /v1/sessions/{id}/notes",
            session_id,
            type(exc).__name__,
        )
        try:
            await record_event(
                db,
                tenant_id=tenant_id,
                action="note.enqueue_failed",
                actor_type="system",
                resource_type="session",
                resource_id=session_id,
                details={"extraction_id": extraction_id, "error": type(exc).__name__},
            )
            await db.commit()
        except Exception as audit_exc:
            await db.rollback()
            logger.error(
                "Could not audit the failed note enqueue for session %s (%s)",
                session_id,
                type(audit_exc).__name__,
            )


async def _store(
    db: AsyncSession,
    *,
    tenant_id: str,
    session_id: str,
    transcript_id: str,
    trigger: ExtractionTrigger,
    job_id: str | None,
    assembled: AssembledExtraction,
    llm_result: LLMResult[ExtractionDraft] | None,
    transcript_review: dict[str, Any] | None = None,
) -> Extraction:
    try:
        extraction = await create_completed_extraction(
            db,
            tenant_id=tenant_id,
            session_id=session_id,
            transcript_id=transcript_id,
            trigger=trigger,
            job_id=job_id,
            assembled=assembled,
            llm_result=llm_result,
            transcript_review=transcript_review,
        )
        await record_event(
            db,
            tenant_id=tenant_id,
            action="extraction.completed",
            actor_type="system",
            resource_type="session",
            resource_id=session_id,
            details={
                "extraction_id": extraction.id,
                "version": extraction.version,
                "trigger": trigger,
                "fact_count": extraction.fact_count,
                "needs_review_count": extraction.needs_review_count,
                "dropped_count": len(extraction.dropped_facts),
                "prompt": f"{extraction.prompt_name}@v{extraction.prompt_version}"
                if extraction.prompt_name
                else None,
                "model": extraction.model,
            },
        )
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        # A SQLAlchemy error's text includes the statement parameters -- the
        # payload, i.e. PHI. Replace it before it reaches any log (ARQ logs
        # the message of a failed job).
        error_cls = (
            ExtractionStoreUnavailableError
            if isinstance(exc, OperationalError | InterfaceError)
            else ExtractionPersistenceError
        )
        raise error_cls(
            f"Storing the extraction of session {session_id} failed ({type(exc).__name__})."
        ) from None
    return extraction


def _event_payload(extraction: Extraction) -> dict[str, object]:
    return {
        "session_id": extraction.session_id,
        "extraction_id": extraction.id,
        "version": extraction.version,
        "status": extraction.status,
        "trigger": extraction.trigger,
        "needs_review_count": extraction.needs_review_count,
        "overall_confidence": extraction.overall_confidence,
        "error_code": extraction.error_code,
    }


async def _notify(
    db: AsyncSession, *, tenant_id: str, event_type: str, payload: dict[str, object]
) -> None:
    """Webhook after the version is committed. A delivery problem never
    fails the stage: the version is stored and readable either way."""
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
    trigger: ExtractionTrigger,
    job_id: str | None,
    exc: Exception,
    *,
    code: str,
    job_try: int,
) -> None:
    llm_error = exc if isinstance(exc, LLMProviderError) else None
    try:
        async with get_session_factory()() as db:
            repo = await TenantScopedRepository.create(db, tenant_id, Session)
            if await repo.get(session_id) is None:
                logger.warning("Extraction failure of missing session %s not stored", session_id)
                return
            if job_id is not None and await get_extraction_by_job(
                db, tenant_id=tenant_id, session_id=session_id, job_id=job_id
            ):
                return
            transcript = await get_transcript_by_session(
                db, tenant_id=tenant_id, session_id=session_id
            )
            extraction = await create_failed_extraction(
                db,
                tenant_id=tenant_id,
                session_id=session_id,
                transcript_id=transcript.id if transcript is not None else None,
                trigger=trigger,
                job_id=job_id,
                error_code=code,
                provider=llm_error.provider if llm_error else None,
                profile_key=llm_error.profile_key if llm_error else None,
                requested_model=llm_error.model if llm_error else None,
                prompt=llm_error.prompt if llm_error else None,
            )
            await record_event(
                db,
                tenant_id=tenant_id,
                action="extraction.failed",
                actor_type="system",
                resource_type="session",
                resource_id=session_id,
                details={
                    "extraction_id": extraction.id,
                    "version": extraction.version,
                    "trigger": trigger,
                    "error_code": code,
                    "cause": llm_error.cause if llm_error else None,
                    "job_try": job_try,
                },
            )
            await db.commit()
            await _notify(
                db,
                tenant_id=tenant_id,
                event_type="extraction.failed",
                payload=_event_payload(extraction),
            )
    except Exception as record_exc:
        logger.error(
            "Could not record the extraction failure of session %s (%s while recording %s)",
            session_id,
            type(record_exc).__name__,
            code,
        )
