"""Session lifecycle API -- specs/audio-ingestion: Consultation session
lifecycle, Invalid state transition rejected; specs/compliance-security:
Patient-consent tracking (POST /v1/sessions/{id}/consent, compliance/
consent.py)."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.api.deps import require_scope
from percival.compliance.audit import record_event
from percival.compliance.consent import record_consent_attested
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_db
from percival.errors import ConflictError, NotFoundError
from percival.ingestion.models import (
    ConsultationMode,
    InvalidTransitionError,
    Session,
    SessionStatus,
)
from percival.platform.auth import TenantContext

sessions_router = APIRouter(prefix="/sessions", tags=["sessions"])


class CreateSessionRequest(BaseModel):
    professional_ref: str = Field(..., min_length=1, max_length=200)
    patient_ref: str | None = Field(default=None, max_length=200)
    mode: ConsultationMode
    locale: str = Field(default="es-CL", max_length=10)
    consent_attested: bool = False
    consent_method: str | None = None


class SessionResponse(BaseModel):
    id: str
    status: str
    professional_ref: str
    patient_ref: str | None
    mode: str
    locale: str
    consent_attested: bool
    created_at: datetime
    # Added WP6 (additive): the attestation's method and time.
    consent_method: str | None = None
    consent_attested_at: datetime | None = None
    # Added WP6 (additive): why a `failed` session failed. Null for every
    # other status.
    error_code: str | None = Field(
        default=None,
        description=(
            "Set when status is `failed`: a machine-readable reason, e.g. "
            "stream_format_unsupported, realtime_unavailable, no_speech_detected, "
            "transcription_enqueue_failed, or an ASR error code such as "
            "asr_provider_unavailable. Null otherwise (and on failed sessions from before "
            "the field existed whose cause was not recorded)."
        ),
    )
    error_stage: str | None = Field(
        default=None,
        description=(
            "Set when status is `failed`: the stage that failed -- `transcription` (the batch "
            "ASR job of an upload) or `realtime` (live transcription of a stream)."
        ),
    )

    @classmethod
    def from_model(cls, session: Session) -> "SessionResponse":
        error_code, error_stage = session.failure_reason()
        return cls(
            id=session.id,
            status=session.status,
            professional_ref=session.professional_ref,
            patient_ref=session.patient_ref,
            mode=session.mode,
            locale=session.locale,
            consent_attested=session.consent_attested,
            created_at=session.created_at,
            consent_method=session.consent_method,
            consent_attested_at=session.consent_attested_at,
            error_code=error_code,
            error_stage=error_stage,
        )


class ConsentAttestationRequest(BaseModel):
    consent_method: str | None = Field(
        default=None,
        max_length=50,
        description="How consent was obtained, e.g. `verbal` or `written` (your label).",
    )


@sessions_router.post("", status_code=201)
async def create_session(
    body: CreateSessionRequest,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> SessionResponse:
    repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
    session = Session(
        tenant_id=tenant.tenant_id,
        professional_ref=body.professional_ref,
        patient_ref=body.patient_ref,
        mode=body.mode.value,
        locale=body.locale,
        status=SessionStatus.CREATED.value,
        consent_attested=body.consent_attested,
        consent_method=body.consent_method,
        consent_attested_at=datetime.now(UTC) if body.consent_attested else None,
    )
    repo.add(session)
    await db.flush()

    await record_event(
        db,
        tenant_id=tenant.tenant_id,
        action="session.created",
        actor_id=tenant.api_key_id,
        resource_type="session",
        resource_id=session.id,
        details={"mode": session.mode, "locale": session.locale},
    )
    if session.consent_attested:
        await record_consent_attested(
            db,
            tenant_id=tenant.tenant_id,
            actor_id=tenant.api_key_id,
            session_id=session.id,
            method=session.consent_method,
        )
    await db.commit()
    return SessionResponse.from_model(session)


@sessions_router.post("/{session_id}/consent")
async def attest_session_consent(
    session_id: str,
    body: ConsentAttestationRequest,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> SessionResponse:
    """Records the patient-consent attestation of a session created without
    one (specs/compliance-security: Patient-consent tracking). Required
    before audio is accepted when the tenant is `consent_required`. Allowed
    while the session is `created` or `active`; 409 once it is processing
    or ended. Idempotent: a session already attested keeps its first
    attestation (method and time) and nothing new is recorded."""
    repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
    session = await repo.get(session_id)
    if session is None:
        raise NotFoundError("Session not found.")
    if session.consent_attested:
        return SessionResponse.from_model(session)
    if session.status_enum() not in (SessionStatus.CREATED, SessionStatus.ACTIVE):
        raise ConflictError(
            f"Consent can only be attested before processing starts; the session is "
            f"{session.status!r}.",
            details={"current_status": session.status},
        )

    session.consent_attested = True
    session.consent_method = body.consent_method
    session.consent_attested_at = datetime.now(UTC)
    await record_consent_attested(
        db,
        tenant_id=tenant.tenant_id,
        actor_id=tenant.api_key_id,
        session_id=session.id,
        method=session.consent_method,
    )
    await db.commit()
    return SessionResponse.from_model(session)


@sessions_router.get("/{session_id}")
async def get_session(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> SessionResponse:
    repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
    session = await repo.get(session_id)
    if session is None:
        raise NotFoundError("Session not found.")
    return SessionResponse.from_model(session)


@sessions_router.post("/{session_id}/cancel")
async def cancel_session(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> SessionResponse:
    repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
    session = await repo.get(session_id)
    if session is None:
        raise NotFoundError("Session not found.")

    try:
        session.transition(SessionStatus.CANCELLED)
    except InvalidTransitionError as exc:
        raise ConflictError(
            str(exc),
            details={"current_status": exc.current.value, "target_status": exc.target.value},
        ) from exc

    await record_event(
        db,
        tenant_id=tenant.tenant_id,
        action="session.cancelled",
        actor_id=tenant.api_key_id,
        resource_type="session",
        resource_id=session.id,
    )
    await db.commit()
    return SessionResponse.from_model(session)
