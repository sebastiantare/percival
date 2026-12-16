"""Audit log writer -- the only code path allowed to insert AuditEvent rows.

Every PHI access, processing run, sign-off, consent change, deletion, auth
failure, and admin config change should call record_event() (reads of
clinical content: record_read()). See specs/compliance-security: Immutable
audit log. The table itself refuses UPDATE and DELETE (database triggers,
migration f3a6c9d4e1b5).
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.models import AuditEvent
from percival.db.repository import TenantScopedRepository

logger = logging.getLogger(__name__)


async def record_event(
    session: AsyncSession,
    *,
    tenant_id: str,
    action: str,
    actor_type: str = "api_key",
    actor_id: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    details: dict[str, object] | None = None,
) -> AuditEvent:
    repo = await TenantScopedRepository.create(session, tenant_id, AuditEvent)
    event = AuditEvent(
        tenant_id=tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        details=details,
    )
    repo.add(event)
    await session.flush()
    return event


async def record_read(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor_id: str,
    resource_type: str,
    resource_id: str,
    session_id: str,
    details: dict[str, object] | None = None,
) -> None:
    """Audits one read of clinical content (specs/compliance-security:
    "resource access to PHI") as `<resource_type>.read` -- the resource and
    session ids and the API key that read; `details` adds versions or view
    names only, never content -- and commits.

    One INSERT and the COMMIT, nothing else: the caller has just read the
    resource through a TenantScopedRepository in this same transaction, so
    the RLS tenant GUC is already set and is not set again (call it only
    then, before anything commits that transaction). List endpoints, which
    return metadata only, do not call it."""
    repo = TenantScopedRepository(session, tenant_id, AuditEvent)
    repo.add(
        AuditEvent(
            tenant_id=tenant_id,
            actor_type="api_key",
            actor_id=actor_id,
            action=f"{resource_type}.read",
            resource_type=resource_type,
            resource_id=resource_id,
            details={"session_id": session_id, **(details or {})},
        )
    )
    await session.commit()


async def record_enqueue_failure(
    session: AsyncSession,
    *,
    tenant_id: str,
    action: str,
    session_id: str,
    job_id: str,
    error: BaseException,
) -> None:
    """Audits that a requested job could not be queued -- the error's class
    name only, never its message -- and commits. Never raises: the caller
    is already handling the queue failure."""
    try:
        await record_event(
            session,
            tenant_id=tenant_id,
            action=action,
            actor_type="system",
            resource_type="session",
            resource_id=session_id,
            details={"job_id": job_id, "error": type(error).__name__},
        )
        await session.commit()
    except Exception as audit_exc:
        await session.rollback()
        logger.error(
            "Could not audit %s for session %s (%s)", action, session_id, type(audit_exc).__name__
        )


async def list_recent(
    session: AsyncSession, *, tenant_id: str, limit: int = 100
) -> list[AuditEvent]:
    repo = await TenantScopedRepository.create(session, tenant_id, AuditEvent)
    return await repo.list(order_by=AuditEvent.created_at.desc(), limit=limit)
