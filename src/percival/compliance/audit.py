"""Audit log writer -- the only code path allowed to insert AuditEvent rows.

Every PHI access, processing run, sign-off, consent change, deletion, auth
failure, and admin config change should call record_event(). See
specs/compliance-security: Immutable audit log.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.models import AuditEvent
from percival.db.repository import TenantScopedRepository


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


async def list_recent(
    session: AsyncSession, *, tenant_id: str, limit: int = 100
) -> list[AuditEvent]:
    repo = await TenantScopedRepository.create(session, tenant_id, AuditEvent)
    return await repo.list(order_by=AuditEvent.created_at.desc(), limit=limit)
