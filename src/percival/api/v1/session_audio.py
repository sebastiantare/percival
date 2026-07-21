"""Batch audio upload -- specs/audio-ingestion: Batch audio upload."""

from typing import Annotated

from fastapi import APIRouter, Depends, UploadFile
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.api.deps import require_scope
from percival.compliance.audit import record_event
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_db
from percival.errors import ConflictError, NotFoundError, ValidationFailedError
from percival.ingestion.audio_format import UnsupportedAudioFormatError, detect_audio_format
from percival.ingestion.models import Session, SessionStatus
from percival.ingestion.storage import transient_audio_key, upload_audio
from percival.platform.auth import TenantContext
from percival.platform.queue import enqueue_stage, get_arq_pool
from percival.transcripts.jobs import JOB_NAME, job_id_for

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

    pool = await get_arq_pool()
    await enqueue_stage(
        pool, JOB_NAME, tenant.tenant_id, session.id, job_id=job_id_for(session.id)
    )

    return UploadAudioResponse(session_id=session.id, status=session.status)
