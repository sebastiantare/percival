"""Admin audit-log query endpoint -- specs/compliance-security: Immutable
audit log (queryable by tenant administrators for their own tenant)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.deps import require_scope
from percival.compliance.audit import list_recent
from percival.db.session import get_db
from percival.platform.auth import TenantContext

audit_router = APIRouter(prefix="/audit-events", tags=["audit"])


@audit_router.get("")
async def list_audit_events(
    tenant: Annotated[TenantContext, Depends(require_scope("audit:read"))],
    session: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=100, ge=1, le=1000),
) -> list[dict[str, object]]:
    events = await list_recent(session, tenant_id=tenant.tenant_id, limit=limit)
    return [
        {
            "id": e.id,
            "created_at": e.created_at.isoformat(),
            "actor_type": e.actor_type,
            "actor_id": e.actor_id,
            "action": e.action,
            "resource_type": e.resource_type,
            "resource_id": e.resource_id,
            "details": e.details,
        }
        for e in events
    ]
