"""Template outputs API -- specs/output-templates: Template-mapped output
generation, Explicit unmapped-field reporting, Per-field provenance.

POST /v1/sessions/{id}/outputs           {template, version?}: 201 inline or 202 queued
GET  /v1/sessions/{id}/outputs           the session's outputs, oldest first
GET  /v1/outputs/{output_id}             the document, unmapped_fields, provenance summary
GET  /v1/outputs/{output_id}/provenance  per-field provenance + transcript segments (?field=)

Scopes: sessions:write to generate (like notes), sessions:read to read. A
session or output of another tenant is a 404, never a 403.

Inline or queued: a built-in template or a template whose every field is
bound (x-percival-source) needs no model and is produced in the request
(201, the output in the body, `output.ready` sent by the worker). A template
with fields only the mapper can fill is queued (202 with the pre-assigned
output_id and job_id); completion is the `output.ready` / `output.failed`
webhook, after which GET /v1/outputs/{output_id} returns it (404 until then).
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.api.deps import require_scope
from percival.api.v1.session_transcript import TranscriptSegmentResponse
from percival.compliance.audit import record_enqueue_failure, record_event, record_read
from percival.db.base import new_ulid
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_db
from percival.errors import NotFoundError, ServiceUnavailableError
from percival.extraction.service import get_extraction
from percival.ingestion.models import Session
from percival.platform.auth import TenantContext
from percival.platform.webhook_jobs import publish_event
from percival.templates.engine import TemplateGenerationError
from percival.templates.generation import generate, load_inputs, resolve_template
from percival.templates.jobs import enqueue_output, job_id_for, ready_payload, store_output
from percival.templates.models import TemplateOutput
from percival.templates.schema import FieldProvenance, OutputDiscardedCitation, UnmappedField
from percival.templates.service import (
    get_output,
    get_template_by_id,
    list_session_outputs,
    load_spec,
    order_document,
)
from percival.templates.spec import TemplateSpec
from percival.transcripts.service import list_segments

outputs_router = APIRouter(tags=["outputs"])


# --- schemas ---------------------------------------------------------------------------


class OutputRequest(BaseModel):
    template: str = Field(
        min_length=1,
        max_length=64,
        description="A built-in (soap-json, note-text, full-extraction) or one of your templates.",
    )
    version: int | None = Field(default=None, ge=1, description="Default: the latest version.")


class OutputQueuedResponse(BaseModel):
    session_id: str
    output_id: str = Field(description="The id the output will have once stored.")
    status: Literal["queued"]
    job_id: str
    template: str
    template_version: int
    extraction_id: str
    extraction_version: int


class OutputSummary(BaseModel):
    id: str
    session_id: str
    template: str
    template_version: int
    builtin: bool
    extraction_id: str
    extraction_version: int
    note_id: str | None = None
    note_version: int | None = None
    mode: Literal["inline", "queued"]
    created_at: datetime
    filled_field_count: int
    unmapped_field_count: int
    needs_review_count: int


class SessionOutputsResponse(BaseModel):
    session_id: str
    outputs: list[OutputSummary]


class OutputLLMProvenance(BaseModel):
    """Which model and prompt filled the mapper fields (absent when no model
    was called)."""

    provider: str | None = None
    model: str | None = None
    requested_model: str | None = None
    profile_key: str | None = None
    prompt_name: str | None = None
    prompt_version: int | None = None


class OutputUsage(BaseModel):
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    cost_usd: float | None = None
    latency_seconds: float | None = None
    llm_attempts: int
    llm_calls: int


class OutputResponse(OutputSummary):
    status: Literal["ready"] = "ready"
    document: dict[str, Any] = Field(description="Conforms to the template's JSON Schema.")
    unmapped_fields: list[UnmappedField]
    review_fields: list[str] = Field(
        description="Filled fields a professional should check (provenance needs_review)."
    )
    discarded_citations: list[OutputDiscardedCitation]
    provenance: OutputLLMProvenance
    usage: OutputUsage


class OutputProvenanceResponse(BaseModel):
    output_id: str
    field: str | None = None
    fields: list[FieldProvenance] = Field(description="Provenance of the filled fields selected.")
    unmapped_fields: list[UnmappedField] = Field(
        description="Empty fields selected, with why they are empty."
    )
    segments: list[TranscriptSegmentResponse] = Field(
        description="The transcript segments behind the selected fields, in transcript order."
    )


# --- helpers ---------------------------------------------------------------------------


async def _require_session(db: DbAsyncSession, tenant_id: str, session_id: str) -> Session:
    repo = await TenantScopedRepository.create(db, tenant_id, Session)
    session = await repo.get(session_id)
    if session is None:
        raise NotFoundError("Session not found.")
    return session


async def _require_output(db: DbAsyncSession, tenant_id: str, output_id: str) -> TemplateOutput:
    row = await get_output(db, tenant_id=tenant_id, output_id=output_id)
    if row is None:
        raise NotFoundError("Output not found.")
    return row


def _summary_fields(row: TemplateOutput) -> dict[str, object]:
    return {
        "id": row.id,
        "session_id": row.session_id,
        "template": row.template_name,
        "template_version": row.template_version,
        "builtin": row.template_builtin,
        "extraction_id": row.extraction_id,
        "extraction_version": row.extraction_version,
        "note_id": row.note_id,
        "note_version": row.note_version,
        "mode": row.mode,
        "created_at": row.created_at,
        "filled_field_count": row.filled_field_count,
        "unmapped_field_count": row.unmapped_field_count,
        "needs_review_count": row.needs_review_count,
    }


async def _template_spec(
    db: DbAsyncSession, tenant_id: str, row: TemplateOutput
) -> TemplateSpec | None:
    """The field tree of the tenant template version that produced `row`
    (None for a built-in, whose documents are built in code order)."""
    if row.template_id is None:
        return None
    template = await get_template_by_id(db, tenant_id=tenant_id, template_id=row.template_id)
    return load_spec(template) if template is not None else None


def _output_response(row: TemplateOutput, spec: TemplateSpec | None = None) -> OutputResponse:
    """`spec`: the producing template version's field tree -- the document
    is returned in its property order (WP6), whatever order it was stored
    in (outputs stored before WP6 are alphabetical)."""
    provenance = [FieldProvenance.model_validate(p) for p in row.field_provenance]
    document = order_document(spec, row.document) if spec is not None else row.document
    return OutputResponse.model_validate(
        {
            **_summary_fields(row),
            "document": document,
            "unmapped_fields": [UnmappedField.model_validate(u) for u in row.unmapped_fields],
            "review_fields": [p.path for p in provenance if p.needs_review],
            "discarded_citations": [
                OutputDiscardedCitation.model_validate(d) for d in row.discarded_citations
            ],
            "provenance": OutputLLMProvenance(
                provider=row.provider,
                model=row.model,
                requested_model=row.requested_model,
                profile_key=row.profile_key,
                prompt_name=row.prompt_name,
                prompt_version=row.prompt_version,
            ),
            "usage": OutputUsage(
                input_tokens=row.input_tokens,
                output_tokens=row.output_tokens,
                cache_read_input_tokens=row.cache_read_input_tokens,
                cache_creation_input_tokens=row.cache_creation_input_tokens,
                cost_usd=row.cost_usd,
                latency_seconds=row.latency_seconds,
                llm_attempts=row.llm_attempts,
                llm_calls=row.llm_calls,
            ),
        }
    )


async def _audit_output_read(
    db: DbAsyncSession, tenant: TenantContext, row: TemplateOutput, **details: object
) -> None:
    """One `output.read` audit event for a read of an output's content
    (WP6): ids (and the view) only."""
    await record_read(
        db,
        tenant_id=tenant.tenant_id,
        actor_id=tenant.api_key_id,
        resource_type="output",
        resource_id=row.id,
        session_id=row.session_id,
        details=details or None,
    )


def _matches(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(f"{prefix}.") or path.startswith(f"{prefix}[")


# --- endpoints -------------------------------------------------------------------------


@outputs_router.post(
    "/sessions/{session_id}/outputs",
    status_code=201,
    tags=["sessions"],
    response_model=OutputResponse | OutputQueuedResponse,
    response_model_exclude_none=True,
    responses={
        201: {"model": OutputResponse, "description": "Produced in the request (no model needed)."},
        202: {
            "model": OutputQueuedResponse,
            "description": "Queued: the template has fields only the mapper model can fill.",
        },
    },
)
async def request_session_output(
    session_id: str,
    body: OutputRequest,
    response: Response,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> OutputResponse | OutputQueuedResponse:
    """The session's consultation in the requested template's format, built
    from its latest completed extraction (and its note, for templates that
    read one). 409 when that input does not exist yet; 422 for an unknown
    template or version. Every request makes a new output; existing outputs
    never change and keep the template version that produced them."""
    clinical_session = await _require_session(db, tenant.tenant_id, session_id)
    resolved = await resolve_template(
        db, tenant_id=tenant.tenant_id, name=body.template, version=body.version
    )
    inputs = await load_inputs(
        db,
        tenant_id=tenant.tenant_id,
        session_id=session_id,
        consultation_time=clinical_session.created_at,
        resolved=resolved,
    )
    output_id = new_ulid()
    note_id = inputs.note.note_id if inputs.note is not None else None

    if not resolved.needs_model:
        try:
            outcome = await generate(
                resolved,
                clinical=inputs.clinical,
                consultation_time=inputs.consultation_time,
                note=inputs.note,
                llm=None,
            )
        except TemplateGenerationError as exc:
            # Nothing is stored; the failure is audited and notified.
            await record_event(
                db,
                tenant_id=tenant.tenant_id,
                action="output.failed",
                actor_id=tenant.api_key_id,
                resource_type="session",
                resource_id=session_id,
                details={
                    "output_id": output_id,
                    "template": resolved.name,
                    "template_version": resolved.version,
                    "mode": "inline",
                    "error_code": exc.code,
                    "fields": (exc.details or {}).get("fields"),
                },
            )
            await publish_event(
                db,
                tenant_id=tenant.tenant_id,
                event_type="output.failed",
                payload={
                    "session_id": session_id,
                    "output_id": output_id,
                    "status": "failed",
                    "template": resolved.name,
                    "template_version": resolved.version,
                    "job_id": None,
                    "error_code": exc.code,
                },
            )
            raise
        row = await store_output(
            db,
            tenant_id=tenant.tenant_id,
            output_id=output_id,
            session_id=session_id,
            resolved=resolved,
            extraction=inputs.extraction,
            note_id=note_id,
            note_version=inputs.note.version if inputs.note is not None else None,
            mode="inline",
            job_id=None,
            outcome=outcome,
            actor_id=tenant.api_key_id,
        )
        await publish_event(
            db, tenant_id=tenant.tenant_id, event_type="output.ready", payload=ready_payload(row)
        )
        return _output_response(row, resolved.spec)

    # Audit first, then enqueue: a job never runs without its
    # output.requested event. If the queue then fails, an
    # output.enqueue_failed event follows and the client gets 503.
    job_id = job_id_for(session_id, output_id)
    await record_event(
        db,
        tenant_id=tenant.tenant_id,
        action="output.requested",
        actor_id=tenant.api_key_id,
        resource_type="session",
        resource_id=session_id,
        details={
            "output_id": output_id,
            "template": resolved.name,
            "template_version": resolved.version,
            "extraction_id": inputs.extraction.id,
            "extraction_version": inputs.extraction.version,
            "note_id": note_id,
            "job_id": job_id,
        },
    )
    await db.commit()
    try:
        await enqueue_output(
            tenant.tenant_id,
            session_id,
            output_id=output_id,
            template_name=resolved.name,
            template_id=resolved.row.id if resolved.row is not None else None,
            extraction_id=inputs.extraction.id,
            note_id=note_id,
            job_id=job_id,
        )
    except Exception as exc:
        await record_enqueue_failure(
            db,
            tenant_id=tenant.tenant_id,
            action="output.enqueue_failed",
            session_id=session_id,
            job_id=job_id,
            error=exc,
        )
        raise ServiceUnavailableError(
            "The output could not be queued; nothing was started. Try again.",
            details={"session_id": session_id},
        ) from None
    response.status_code = 202
    return OutputQueuedResponse(
        session_id=session_id,
        output_id=output_id,
        status="queued",
        job_id=job_id,
        template=resolved.name,
        template_version=resolved.version,
        extraction_id=inputs.extraction.id,
        extraction_version=inputs.extraction.version,
    )


@outputs_router.get(
    "/sessions/{session_id}/outputs", tags=["sessions"], response_model_exclude_none=True
)
async def list_outputs_of_session(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> SessionOutputsResponse:
    await _require_session(db, tenant.tenant_id, session_id)
    rows = await list_session_outputs(db, tenant_id=tenant.tenant_id, session_id=session_id)
    return SessionOutputsResponse(
        session_id=session_id,
        outputs=[OutputSummary.model_validate(_summary_fields(r)) for r in rows],
    )


@outputs_router.get("/outputs/{output_id}", response_model_exclude_none=True)
async def read_output(
    output_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> OutputResponse:
    """The document in the template's shape (keys in the order of the
    template's JSON Schema properties), every empty field with its reason,
    the fields to review, and the model/prompt/usage behind it."""
    row = await _require_output(db, tenant.tenant_id, output_id)
    response = _output_response(row, await _template_spec(db, tenant.tenant_id, row))
    await _audit_output_read(db, tenant, row)
    return response


@outputs_router.get("/outputs/{output_id}/provenance", response_model_exclude_none=True)
async def read_output_provenance(
    output_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
    field: Annotated[
        str | None,
        Query(
            max_length=300,
            description=(
                "Only this field (and anything under it), e.g. 'diagnostico.principal' or "
                "'indicaciones' or 'indicaciones[0].dosis'."
            ),
        ),
    ] = None,
) -> OutputProvenanceResponse:
    """Where each filled field was said: the extraction facts it was built
    from and the transcript segments they cite (specs/output-templates:
    Per-field provenance). An empty field is listed with its reason."""
    row = await _require_output(db, tenant.tenant_id, output_id)
    provenance = [FieldProvenance.model_validate(p) for p in row.field_provenance]
    unmapped = [UnmappedField.model_validate(u) for u in row.unmapped_fields]
    if field is not None:
        provenance = [p for p in provenance if _matches(p.path, field)]
        unmapped = [u for u in unmapped if _matches(u.path, field)]
        if not provenance and not unmapped:
            raise NotFoundError(f"Field {field!r} is not a field of this output.")
    span_ids = {span for p in provenance for span in p.spans}
    segments: list[TranscriptSegmentResponse] = []
    extraction = await get_extraction(
        db, tenant_id=tenant.tenant_id, extraction_id=row.extraction_id
    )
    if span_ids and extraction is not None and extraction.transcript_id is not None:
        segments = [
            TranscriptSegmentResponse.from_model(s)
            for s in await list_segments(
                db, tenant_id=tenant.tenant_id, transcript_id=extraction.transcript_id
            )
            if s.id in span_ids
        ]
    await _audit_output_read(db, tenant, row, view="provenance")
    return OutputProvenanceResponse(
        output_id=row.id,
        field=field,
        fields=provenance,
        unmapped_fields=unmapped,
        segments=segments,
    )
