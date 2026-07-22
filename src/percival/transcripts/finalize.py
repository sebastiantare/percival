"""Shared session-completion wrap-up -- runs once a transcript exists for a
session (built by either the batch ASR job, transcripts/jobs.py, or the
realtime streaming bridge, api/v1/session_stream.py): mark the session
completed, discard its audio per the zero-retention default (task 2.10),
audit-log both steps, and notify webhooks. Extracted so both callers do
this identically rather than drifting apart."""

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.audit import record_event
from percival.db.repository import TenantScopedRepository
from percival.ingestion.models import Session, SessionStatus
from percival.ingestion.storage import delete_session_audio
from percival.platform.webhooks import dispatch_event


async def complete_session(
    db: AsyncSession,
    http_client: httpx.AsyncClient,
    *,
    tenant_id: str,
    session_id: str,
    transcribed_details: dict[str, object] | None = None,
) -> int:
    """Returns the number of audio objects deleted. No-op (returns 0) if
    the session is missing or already terminal -- callers may race (e.g.
    the realtime bridge finalizing both on a clean 'end' and, redundantly,
    a lagging idle-timeout watchdog)."""
    repo = await TenantScopedRepository.create(db, tenant_id, Session)
    clinical_session = await repo.get(session_id)
    if clinical_session is None or clinical_session.is_terminal:
        return 0

    clinical_session.transition(SessionStatus.COMPLETED)
    await record_event(
        db,
        tenant_id=tenant_id,
        action="session.transcribed",
        resource_type="session",
        resource_id=session_id,
        details=transcribed_details,
    )

    deleted_count = await delete_session_audio(tenant_id, session_id)
    await record_event(
        db,
        tenant_id=tenant_id,
        action="session.audio_discarded",
        resource_type="session",
        resource_id=session_id,
        details={"deleted_count": deleted_count},
    )

    await dispatch_event(
        db,
        http_client,
        tenant_id=tenant_id,
        event_type="session.completed",
        payload={"session_id": session_id},
    )

    return deleted_count
