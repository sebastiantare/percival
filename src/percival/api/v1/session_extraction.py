"""Clinical extraction API -- specs/clinical-extraction: Canonical clinical
data model, Provenance on every extracted fact, Regenerable extraction;
plan 2026-11-22 WP2.

GET  /v1/sessions/{id}/extraction            latest version (?version=N for one)
GET  /v1/sessions/{id}/extraction/versions   every version, oldest first
POST /v1/sessions/{id}/extraction/rerun      202; queues a new version

A session of another tenant is a 404, never a 403 (repository returns
None). Span ids in the payload are transcript segment ids, resolvable
through GET /v1/sessions/{id}/transcript.
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.api.deps import require_scope
from percival.compliance.audit import record_enqueue_failure, record_event, record_read
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_db
from percival.errors import ConflictError, NotFoundError, ServiceUnavailableError
from percival.extraction.jobs import enqueue_extraction, rerun_job_id
from percival.extraction.models import Extraction
from percival.extraction.schema import ClinicalExtraction
from percival.extraction.service import (
    get_extraction_version,
    get_latest_extraction,
    list_extractions,
    load_payload,
)
from percival.extraction.transcript_review import issue_count
from percival.ingestion.models import Session, SessionStatus
from percival.platform.auth import TenantContext
from percival.transcripts.service import get_transcript_by_session

session_extraction_router = APIRouter(prefix="/sessions", tags=["sessions"])


class ExtractionSummary(BaseModel):
    fact_count: int
    needs_review_count: int
    dropped_count: int
    # Mean fact confidence scaled by the share of facts that survived the
    # grounding check; absent when nothing was extracted.
    overall_confidence: float | None = None
    # Transcript passages to confirm (transcript_review.issues); 0 when no
    # review was made.
    transcript_issue_count: int = 0


class ExtractionProvenance(BaseModel):
    """Which model and prompt produced the version (absent when no model
    was called, e.g. an empty transcript)."""

    provider: str | None = None
    model: str | None = None
    requested_model: str | None = None
    profile_key: str | None = None
    prompt_name: str | None = None
    prompt_version: int | None = None


class ExtractionUsage(BaseModel):
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    cost_usd: float | None = None
    latency_seconds: float | None = None
    llm_attempts: int


class DroppedFactResponse(BaseModel):
    """A fact the grounding check removed: where it was and why (never its value)."""

    path: str
    reason: str


class TranscriptIssueResponse(BaseModel):
    """One passage of the transcript to confirm before relying on it."""

    segment_ids: list[str]
    kind: Literal["answer_mismatch", "unintelligible", "contradiction", "implausible_value"]
    # One sentence for the professional, in the transcript's language. It
    # quotes the transcript: treat it as clinical text.
    message: str
    confidence: float


class TranscriptReviewResponse(BaseModel):
    """The review of the transcript made alongside this extraction version:
    the passages a professional should confirm. `failed` means the review
    could not be made (the extraction itself is unaffected)."""

    status: Literal["completed", "failed"]
    error_code: str | None = None
    # Warnings below this confidence are not listed (suppressed_count).
    confidence_threshold: float
    issues: list[TranscriptIssueResponse]
    suppressed_count: int
    provenance: ExtractionProvenance
    usage: ExtractionUsage


class ExtractionVersionResponse(BaseModel):
    id: str
    session_id: str
    transcript_id: str | None = None
    version: int
    status: Literal["completed", "failed"]
    trigger: Literal["auto", "rerun"]
    created_at: datetime
    error_code: str | None = None
    summary: ExtractionSummary
    provenance: ExtractionProvenance


class ExtractionResponse(ExtractionVersionResponse):
    payload: ClinicalExtraction | None = None
    dropped_facts: list[DroppedFactResponse]
    usage: ExtractionUsage
    # Absent when no review was attempted (switched off, no credentials for
    # the llm.classifier role, a failed version, or a version older than it).
    transcript_review: TranscriptReviewResponse | None = None


class ExtractionVersionsResponse(BaseModel):
    session_id: str
    versions: list[ExtractionVersionResponse]


class ExtractionRerunResponse(BaseModel):
    session_id: str
    status: Literal["queued"]
    job_id: str


def _version_fields(row: Extraction) -> dict[str, object]:
    return {
        "id": row.id,
        "session_id": row.session_id,
        "transcript_id": row.transcript_id,
        "version": row.version,
        "status": row.status,
        "trigger": row.trigger,
        "created_at": row.created_at,
        "error_code": row.error_code,
        "summary": ExtractionSummary(
            fact_count=row.fact_count,
            needs_review_count=row.needs_review_count,
            dropped_count=len(row.dropped_facts),
            overall_confidence=row.overall_confidence,
            transcript_issue_count=issue_count(row.transcript_review),
        ),
        "provenance": ExtractionProvenance(
            provider=row.provider,
            model=row.model,
            requested_model=row.requested_model,
            profile_key=row.profile_key,
            prompt_name=row.prompt_name,
            prompt_version=row.prompt_version,
        ),
    }


def _to_response(row: Extraction) -> ExtractionResponse:
    return ExtractionResponse.model_validate(
        {
            **_version_fields(row),
            "payload": load_payload(row),
            "dropped_facts": [DroppedFactResponse(**d) for d in row.dropped_facts],
            "usage": ExtractionUsage(
                input_tokens=row.input_tokens,
                output_tokens=row.output_tokens,
                cache_read_input_tokens=row.cache_read_input_tokens,
                cache_creation_input_tokens=row.cache_creation_input_tokens,
                cost_usd=row.cost_usd,
                latency_seconds=row.latency_seconds,
                llm_attempts=row.llm_attempts,
            ),
            "transcript_review": row.transcript_review,
        }
    )


async def _require_session(db: DbAsyncSession, tenant_id: str, session_id: str) -> Session:
    repo = await TenantScopedRepository.create(db, tenant_id, Session)
    session = await repo.get(session_id)
    if session is None:
        raise NotFoundError("Session not found.")
    return session


@session_extraction_router.get(
    "/{session_id}/extraction",
    # Absent information is an absent field (specs/clinical-extraction:
    # Canonical clinical data model) -- also in the response.
    response_model_exclude_none=True,
)
async def get_session_extraction(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
    version: Annotated[int | None, Query(ge=1, description="A specific version.")] = None,
) -> ExtractionResponse:
    """The latest extraction version of the session (completed or failed),
    or the one named by `version`."""
    await _require_session(db, tenant.tenant_id, session_id)
    if version is None:
        row = await get_latest_extraction(db, tenant_id=tenant.tenant_id, session_id=session_id)
        if row is None:
            raise NotFoundError("No extraction exists for this session yet.")
    else:
        row = await get_extraction_version(
            db, tenant_id=tenant.tenant_id, session_id=session_id, version=version
        )
        if row is None:
            raise NotFoundError(f"Extraction version {version} does not exist for this session.")
    await record_read(
        db,
        tenant_id=tenant.tenant_id,
        actor_id=tenant.api_key_id,
        resource_type="extraction",
        resource_id=row.id,
        session_id=session_id,
        details={"version": row.version},
    )
    return _to_response(row)


@session_extraction_router.get(
    "/{session_id}/extraction/versions", response_model_exclude_none=True
)
async def list_session_extraction_versions(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> ExtractionVersionsResponse:
    await _require_session(db, tenant.tenant_id, session_id)
    rows = await list_extractions(db, tenant_id=tenant.tenant_id, session_id=session_id)
    return ExtractionVersionsResponse(
        session_id=session_id,
        versions=[ExtractionVersionResponse.model_validate(_version_fields(r)) for r in rows],
    )


@session_extraction_router.post("/{session_id}/extraction/rerun", status_code=202)
async def rerun_session_extraction(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> ExtractionRerunResponse:
    """Queues a new extraction of the session's finalized transcript (e.g.
    after a model upgrade). Produces a new immutable version; earlier
    versions stay retrievable. Completion is signalled by the
    extraction.completed / extraction.failed webhooks."""
    session = await _require_session(db, tenant.tenant_id, session_id)
    if session.status_enum() != SessionStatus.COMPLETED:
        raise ConflictError(
            f"Session must be 'completed' to extract, got {session.status!r}.",
            details={"current_status": session.status},
        )
    transcript = await get_transcript_by_session(
        db, tenant_id=tenant.tenant_id, session_id=session_id
    )
    if transcript is None:
        raise ConflictError("The session has no transcript to extract from.")

    # Audit first (with the job id), then enqueue: a job never runs without
    # its audit event. A queue failure is audited too and answered 503.
    job_id = rerun_job_id(session_id)
    await record_event(
        db,
        tenant_id=tenant.tenant_id,
        action="extraction.rerun_requested",
        actor_id=tenant.api_key_id,
        resource_type="session",
        resource_id=session_id,
        details={"job_id": job_id},
    )
    await db.commit()

    try:
        queued = await enqueue_extraction(
            tenant.tenant_id, session_id, trigger="rerun", job_id=job_id
        )
    except Exception as exc:
        await record_enqueue_failure(
            db,
            tenant_id=tenant.tenant_id,
            action="extraction.enqueue_failed",
            session_id=session_id,
            job_id=job_id,
            error=exc,
        )
        raise ServiceUnavailableError(
            "The extraction could not be queued; nothing was started. Try again.",
            details={"session_id": session_id},
        ) from None
    if queued is None:  # pragma: no cover -- rerun job ids are unique per request
        raise ConflictError("An identical extraction run is already queued.")
    return ExtractionRerunResponse(session_id=session_id, status="queued", job_id=job_id)
