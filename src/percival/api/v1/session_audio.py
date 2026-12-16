"""Batch audio upload -- specs/audio-ingestion: Batch audio upload. A
consent_required tenant's session without a consent attestation is refused
with 409 `consent_required` before the file is read (compliance/consent.py)."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, UploadFile
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.api.deps import require_scope
from percival.compliance.audit import record_event
from percival.compliance.consent import (
    CONSENT_REQUIRED_MESSAGE,
    ConsentRequiredError,
    consent_missing,
    record_consent_missing,
)
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_db
from percival.errors import (
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationFailedError,
)
from percival.ingestion.audio_format import UnsupportedAudioFormatError, detect_audio_format
from percival.ingestion.models import FailureStage, Session, SessionStatus
from percival.ingestion.storage import transient_audio_key, upload_audio
from percival.platform.auth import TenantContext
from percival.platform.queue import enqueue_stage, get_arq_pool
from percival.transcripts.finalize import fail_session
from percival.transcripts.jobs import JOB_NAME, job_id_for

logger = logging.getLogger(__name__)

session_audio_router = APIRouter(prefix="/sessions", tags=["sessions"])

_SNIFF_BYTES = 32


class UploadAudioResponse(BaseModel):
    session_id: str
    status: str


@session_audio_router.post("/{session_id}/audio", status_code=202)
async def upload_session_audio(
    session_id: str,
    file: UploadFile,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> UploadAudioResponse:
    repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
    session = await repo.get(session_id)
    if session is None:
        raise NotFoundError("Session not found.")
    if session.status_enum() != SessionStatus.CREATED:
        raise ConflictError(
            f"Session must be in 'created' state to accept a batch upload, "
            f"got {session.status!r}.",
            details={"current_status": session.status},
        )
    # specs/compliance-security: a consent_required tenant's session needs
    # its attestation before any audio is stored or processed.
    if await consent_missing(db, tenant_id=tenant.tenant_id, attested=session.consent_attested):
        await record_consent_missing(
            db,
            tenant_id=tenant.tenant_id,
            actor_id=tenant.api_key_id,
            session_id=session.id,
            via="upload",
        )
        await db.commit()
        raise ConsentRequiredError(CONSENT_REQUIRED_MESSAGE, details={"session_id": session.id})

    settings = get_settings()
    body = await file.read()
    if len(body) > settings.max_audio_upload_bytes:
        raise ValidationFailedError(
            f"File exceeds the maximum upload size of "
            f"{settings.max_audio_upload_bytes} bytes.",
            details={"size_bytes": len(body), "max_bytes": settings.max_audio_upload_bytes},
        )

    try:
        audio_format = detect_audio_format(body[:_SNIFF_BYTES])
    except UnsupportedAudioFormatError as exc:
        raise ValidationFailedError(str(exc)) from exc

    key = transient_audio_key(tenant.tenant_id, session.id, audio_format.extension)
    await upload_audio(key, body, content_type=audio_format.content_type)

    session.audio_format = audio_format.extension
    session.transition(SessionStatus.PROCESSING)
    await record_event(
        db,
        tenant_id=tenant.tenant_id,
        action="session.audio_uploaded",
        actor_id=tenant.api_key_id,
        resource_type="session",
        resource_id=session.id,
        details={"format": audio_format.extension, "size_bytes": len(body)},
    )
    await db.commit()

    try:
        pool = await get_arq_pool()
        await enqueue_stage(
            pool, JOB_NAME, tenant.tenant_id, session.id, job_id=job_id_for(session.id)
        )
    except Exception as exc:
        # The session is already PROCESSING; without a job nothing would
        # ever move it on. Fail it explicitly (audit + session.failed).
        logger.warning(
            "Could not enqueue the transcription of session %s (%s); session marked failed",
            session_id,
            type(exc).__name__,
        )
        await fail_session(
            db,
            None,
            tenant_id=tenant.tenant_id,
            session_id=session_id,
            error_code="transcription_enqueue_failed",
            stage=FailureStage.TRANSCRIPTION,
            details={"error": type(exc).__name__},
        )
        raise ServiceUnavailableError(
            "The audio was received but transcription could not be queued; the session is "
            "marked failed. Create a new session and upload again.",
            details={"session_id": session_id},
        ) from None

    return UploadAudioResponse(session_id=session.id, status=session.status)
