"""WP6 item 6: the audit log is append-only in the database, not just by
convention (specs/compliance-security: Immutable audit log). Triggers
reject UPDATE, DELETE and TRUNCATE on audit_events, in the style of the
immutability triggers on extractions, notes and templates. INSERT keeps
working. The test fixtures never delete audit rows (each test makes its own
tenant), so nothing in the suite needs them to."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.audit import list_recent, record_event
from percival.compliance.models import AuditEvent
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from tests.extraction_fakes import make_tenant


async def _event(db: AsyncSession, name: str) -> tuple[str, str]:
    tenant = await make_tenant(db, name)
    event = await record_event(
        db, tenant_id=tenant.id, action="session.created", resource_type="session"
    )
    await db.commit()
    return tenant.id, event.id


@pytest.mark.parametrize(
    ("label", "statement"),
    [
        ("update", "UPDATE audit_events SET action = 'tampered' WHERE id = :id"),
        ("delete", "DELETE FROM audit_events WHERE id = :id"),
        ("truncate", "TRUNCATE audit_events"),
    ],
)
async def test_audit_events_reject_update_delete_and_truncate(
    db_session: AsyncSession, label: str, statement: str
) -> None:
    tenant_id, event_id = await _event(db_session, f"audit-immutable-{label}")

    async with get_session_factory()() as db:
        await TenantScopedRepository.create(db, tenant_id, AuditEvent)
        with pytest.raises(DBAPIError, match="append-only"):
            await db.execute(text(statement), {"id": event_id})
        await db.rollback()

    async with get_session_factory()() as db:
        (event,) = await list_recent(db, tenant_id=tenant_id)
    assert (event.id, event.action) == (event_id, "session.created")


async def test_audit_events_still_accept_inserts(db_session: AsyncSession) -> None:
    tenant_id, _ = await _event(db_session, "audit-immutable-insert")
    await record_event(db_session, tenant_id=tenant_id, action="session.cancelled")
    await db_session.commit()

    async with get_session_factory()() as db:
        actions = {e.action for e in await list_recent(db, tenant_id=tenant_id)}
    assert actions == {"session.created", "session.cancelled"}
