"""Session lifecycle API -- specs/audio-ingestion: Consultation session
lifecycle, Invalid state transition rejected."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.api.deps import require_scope
from percival.compliance.audit import record_event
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

    @classmethod
    def from_model(cls, session: Session) -> "SessionResponse":
        return cls(
            id=session.id,
            status=session.status,
            professional_ref=session.professional_ref,
            patient_ref=session.patient_ref,
            mode=session.mode,
            locale=session.locale,
            consent_attested=session.consent_attested,
            created_at=session.created_at,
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
