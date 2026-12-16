"""Template output stage -- design.md D1 (idempotent, retryable stage), D8 (the
mapping engine), specs/output-templates; specs/api-platform: webhooks
(`output.ready`).

POST /v1/sessions/{id}/outputs resolves the template version, the extraction
(and note) version and an output id, audits `output.requested` and, when the
template has fields only the mapper can fill, queues this stage
(generate_output); built-ins and fully bound templates are produced inline
by the request instead (no model call). The stage builds the document with
the engine (templates/engine.py, llm.templates), stores it under the
pre-assigned output id (templates/service.py), audits `output.generated` and
sends `output.ready`.

Retries follow the note stage, through run_stage_with_dead_letter: transient
failures (rate limiting, transport, timeouts, provider 5xx, database
connection errors) are retried until the last attempt; everything else
(refusal, truncation, schema validation of the mapper's answer after the
provider's own guided retry, credentials, a missing input, a template whose
required field cannot be filled) is final at once. A final failure stores no
output -- nothing half-built or misleading -- and is recorded as an
`output.failed` audit event, webhook and dead-letter entry. A retried job
that finds its output already stored stops.

Nothing here logs or stores PHI: logs, audit details, webhook payloads and
dead-letter entries carry ids, names, counts and error codes only.
"""

import logging
from typing import Any

import httpx
from pydantic import ValidationError
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.audit import record_event
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.errors import PercivalError
from percival.extraction.models import Extraction
from percival.ingestion.models import Session
from percival.llm.base import (
    LLMProviderError,
    LLMRateLimitError,
    LLMTransportError,
)
from percival.llm.registry import get_llm
from percival.platform.queue import enqueue_stage, get_arq_pool, run_stage_with_dead_letter
from percival.platform.webhooks import dispatch_event
from percival.templates.builtins import get_builtin
from percival.templates.engine import MappingOutcome
from percival.templates.generation import (
    ResolvedTemplate,
    generate,
    load_inputs,
    resolve_template_by_id,
)
from percival.templates.models import OutputMode, TemplateOutput
from percival.templates.service import create_output, get_output, get_template_by_id

logger = logging.getLogger(__name__)

JOB_NAME = "generate_output"
# Headroom above Settings.templates_timeout_seconds for the database work and
# webhook deliveries around the mapper calls.
JOB_TIMEOUT_MARGIN_SECONDS = 180.0


class OutputGenerationError(PercivalError):
    code = "output_generation_failed"


class OutputAssemblyError(OutputGenerationError):
    code = "output_assembly_failed"


class OutputPersistenceError(OutputGenerationError):
    code = "output_persistence_failed"


class OutputStoreUnavailableError(OutputGenerationError):
    """The database dropped the connection while storing: retried."""

    code = "output_store_unavailable"


def job_id_for(session_id: str, output_id: str) -> str:
    return f"output:{session_id}:{output_id}"


def job_timeout_seconds() -> float:
    """The ARQ timeout for generate_output (platform/queue.py)."""
    return get_settings().templates_timeout_seconds + JOB_TIMEOUT_MARGIN_SECONDS


async def enqueue_output(
    tenant_id: str,
    session_id: str,
    *,
    output_id: str,
    template_name: str,
    template_id: str | None,
    extraction_id: str,
    note_id: str | None,
    job_id: str,
) -> bool:
    pool = await get_arq_pool()
    return await enqueue_stage(
        pool,
        JOB_NAME,
        tenant_id,
        session_id,
        output_id,
        template_name,
        template_id,
        extraction_id,
        note_id,
        job_id=job_id,
    )


def _http_client() -> httpx.AsyncClient:
    # Seam for tests (webhook deliveries through a mock transport).
    return httpx.AsyncClient()


def error_code(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "templates_timeout"
    if isinstance(exc, PercivalError):
        return exc.code
    return type(exc).__name__


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, LLMRateLimitError | LLMTransportError | TimeoutError | ConnectionError):
        return True
    if isinstance(exc, OperationalError | InterfaceError | OutputStoreUnavailableError):
        return True
    if type(exc) is LLMProviderError:
        return exc.upstream_status is None or exc.upstream_status >= 500
    return False


async def generate_output(
    ctx: dict[str, Any],
    tenant_id: str,
    session_id: str,
    output_id: str,
    template_name: str,
    template_id: str | None,
    extraction_id: str,
    note_id: str | None = None,
) -> None:
    job_id = ctx.get("job_id")

    async def body() -> None:
        await _run(
            tenant_id,
            session_id,
            output_id,
            template_name,
            template_id,
            extraction_id,
            note_id,
            job_id,
        )

    async def on_final_failure(exc: BaseException, code: str) -> None:
        await _record_failure(
            tenant_id,
            session_id,
            output_id,
            template_name,
            template_id,
            job_id,
            exc,
            code=code,
            job_try=int(ctx.get("job_try", 1)),
        )

    await run_stage_with_dead_letter(
        ctx,
        job_name=JOB_NAME,
        args=(tenant_id, session_id, output_id, template_name, template_id, extraction_id, note_id),
        tenant_id=tenant_id,
        fn=body,
        retryable=is_retryable,
        error_code=error_code,
        on_final_failure=on_final_failure,
    )


async def _run(
    tenant_id: str,
    session_id: str,
    output_id: str,
    template_name: str,
    template_id: str | None,
    extraction_id: str,
    note_id: str | None,
    job_id: str | None,
) -> None:
    settings = get_settings()
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        clinical_session = await repo.get(session_id)
        if clinical_session is None:
            logger.warning("Template output skipped: session %s is missing", session_id)
            return
        if await get_output(db, tenant_id=tenant_id, output_id=output_id) is not None:
            logger.warning("Output %s is already stored; nothing to do", output_id)
            return
        resolved = await resolve_template_by_id(
            db, tenant_id=tenant_id, template_id=template_id, builtin_name=template_name
        )
        inputs = await load_inputs(
            db,
            tenant_id=tenant_id,
            session_id=session_id,
            consultation_time=clinical_session.created_at,
            resolved=resolved,
            extraction_id=extraction_id,
            note_id=note_id,
        )
        # End the read transaction before the (long) mapper calls.
        await db.commit()
        try:
            outcome = await generate(
                resolved,
                clinical=inputs.clinical,
                consultation_time=inputs.consultation_time,
                note=inputs.note,
                llm=get_llm("llm.templates") if resolved.needs_model else None,
                timeout_seconds=settings.templates_timeout_seconds,
            )
        except ValidationError as exc:
            # A pydantic error's text quotes the offending input (PHI).
            raise OutputAssemblyError(
                f"Assembling output {output_id} failed ({exc.error_count()} validation error(s))."
            ) from None
        try:
            row = await store_output(
                db,
                tenant_id=tenant_id,
                output_id=output_id,
                session_id=session_id,
                resolved=resolved,
                extraction=inputs.extraction,
                note_id=inputs.note.note_id if inputs.note is not None else None,
                note_version=inputs.note.version if inputs.note is not None else None,
                mode="queued",
                job_id=job_id,
                outcome=outcome,
                actor_id=None,
            )
            await db.commit()
        except SQLAlchemyError as exc:
            await db.rollback()
            # A SQLAlchemy error's text includes the statement parameters --
            # the document, i.e. PHI.
            error_cls = (
                OutputStoreUnavailableError
                if isinstance(exc, OperationalError | InterfaceError)
                else OutputPersistenceError
            )
            raise error_cls(f"Storing output {output_id} failed ({type(exc).__name__}).") from None
        await notify_output_event(
            db, tenant_id=tenant_id, event_type="output.ready", payload=ready_payload(row)
        )


async def store_output(
    db: AsyncSession,
    *,
    tenant_id: str,
    output_id: str,
    session_id: str,
    resolved: ResolvedTemplate,
    extraction: Extraction,
    note_id: str | None,
    note_version: int | None,
    mode: OutputMode,
    job_id: str | None,
    outcome: MappingOutcome,
    actor_id: str | None,
) -> TemplateOutput:
    """Stores the output and its `output.generated` audit event (flushes;
    the caller commits). The note is recorded only when the output read it."""
    used_note = outcome.note_used
    row = await create_output(
        db,
        tenant_id=tenant_id,
        output_id=output_id,
        session_id=session_id,
        template_name=resolved.name,
        template_version=resolved.version,
        template=resolved.row,
        extraction=extraction,
        note_id=note_id if used_note else None,
        note_version=note_version if used_note else None,
        mode=mode,
        job_id=job_id,
        outcome=outcome,
    )
    await record_event(
        db,
        tenant_id=tenant_id,
        action="output.generated",
        actor_type="api_key" if actor_id else "system",
        actor_id=actor_id,
        resource_type="output",
        resource_id=row.id,
        details={
            "output_id": row.id,
            "session_id": session_id,
            "template": row.template_name,
            "template_version": row.template_version,
            "builtin": row.template_builtin,
            "extraction_id": row.extraction_id,
            "extraction_version": row.extraction_version,
            "note_id": row.note_id,
            "note_version": row.note_version,
            "mode": mode,
            "filled_field_count": row.filled_field_count,
            "unmapped_field_count": row.unmapped_field_count,
            "needs_review_count": row.needs_review_count,
            "discarded_citation_count": len(row.discarded_citations),
            "llm_calls": row.llm_calls,
            "prompt": f"{row.prompt_name}@v{row.prompt_version}" if row.prompt_name else None,
            "model": row.model,
        },
    )
    return row


def ready_payload(row: TemplateOutput) -> dict[str, object]:
    return {
        "session_id": row.session_id,
        "output_id": row.id,
        "status": "ready",
        "template": row.template_name,
        "template_version": row.template_version,
        "builtin": row.template_builtin,
        "extraction_id": row.extraction_id,
        "extraction_version": row.extraction_version,
        "note_id": row.note_id,
        "note_version": row.note_version,
        "mode": row.mode,
        "job_id": row.job_id,
        "filled_field_count": row.filled_field_count,
        "unmapped_field_count": row.unmapped_field_count,
        "needs_review_count": row.needs_review_count,
    }


async def notify_output_event(
    db: AsyncSession, *, tenant_id: str, event_type: str, payload: dict[str, object]
) -> None:
    """Webhook after the change is committed. A delivery problem never fails
    the stage: the output is stored and readable either way."""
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
    output_id: str,
    template_name: str,
    template_id: str | None,
    job_id: str | None,
    exc: BaseException,
    *,
    code: str,
    job_try: int,
) -> None:
    llm_error = exc if isinstance(exc, LLMProviderError) else None
    payload: dict[str, object] = {
        "session_id": session_id,
        "output_id": output_id,
        "status": "failed",
        "template": template_name,
        "job_id": job_id,
        "error_code": code,
    }
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        if await repo.get(session_id) is None:
            logger.warning("Output failure of missing session %s not recorded", session_id)
            return
        if await get_output(db, tenant_id=tenant_id, output_id=output_id) is not None:
            return
        version: int | None = None
        if template_id is not None:
            template = await get_template_by_id(db, tenant_id=tenant_id, template_id=template_id)
            version = template.version if template is not None else None
        elif (builtin := get_builtin(template_name)) is not None:
            version = builtin.version
        payload["template_version"] = version
        details: dict[str, object] = {
            "output_id": output_id,
            "template": template_name,
            "template_version": version,
            "template_id": template_id,
            "job_id": job_id,
            "error_code": code,
            "cause": llm_error.cause if llm_error else None,
            "prompt": str(llm_error.prompt) if llm_error and llm_error.prompt else None,
            "job_try": job_try,
        }
        fields = getattr(exc, "paths", None)
        if isinstance(fields, list):
            details["fields"] = fields  # field paths of the template, no values
        await record_event(
            db,
            tenant_id=tenant_id,
            action="output.failed",
            actor_type="system",
            resource_type="session",
            resource_id=session_id,
            details=details,
        )
        await db.commit()
        await notify_output_event(
            db, tenant_id=tenant_id, event_type="output.failed", payload=payload
        )
