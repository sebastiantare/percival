import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.compliance.audit import list_recent, record_event
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant


async def _make_tenant(session: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    session.add(tenant)
    await session.flush()
    return tenant


async def test_record_event_persists_fields(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "audit-record")
    event = await record_event(
        db_session,
        tenant_id=tenant.id,
        action="session.created",
        actor_type="api_key",
        actor_id="pcv_abc",
        resource_type="session",
        resource_id="sess_1",
        details={"mode": "remote"},
    )
    await db_session.commit()

    assert event.action == "session.created"
    assert event.resource_type == "session"
    assert event.details == {"mode": "remote"}


async def test_list_recent_only_returns_own_tenant(db_session: AsyncSession) -> None:
    tenant_a = await _make_tenant(db_session, "audit-list-a")
    tenant_b = await _make_tenant(db_session, "audit-list-b")
    await record_event(db_session, tenant_id=tenant_a.id, action="a.action")
    await record_event(db_session, tenant_id=tenant_b.id, action="b.action")
    await record_event(db_session, tenant_id=tenant_b.id, action="b.action.2")
    await db_session.commit()

    events_a = await list_recent(db_session, tenant_id=tenant_a.id)
    assert len(events_a) == 1
    assert events_a[0].action == "a.action"

    events_b = await list_recent(db_session, tenant_id=tenant_b.id)
    assert len(events_b) == 2


async def test_list_recent_orders_newest_first(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "audit-order")
    await record_event(db_session, tenant_id=tenant.id, action="first")
    await record_event(db_session, tenant_id=tenant.id, action="second")
    await record_event(db_session, tenant_id=tenant.id, action="third")
    await db_session.commit()

    events = await list_recent(db_session, tenant_id=tenant.id)
    assert [e.action for e in events] == ["third", "second", "first"]


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app())
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_audit_endpoint_requires_scope(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "audit-endpoint-noscope")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()

    resp = await client.get(
        "/v1/audit-events", headers={"Authorization": f"Bearer {issued.raw_key}"}
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "permission_denied"


async def test_audit_endpoint_returns_own_tenant_events(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "audit-endpoint-ok")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["audit:read"])
    await record_event(db_session, tenant_id=tenant.id, action="note.generated")
    await db_session.commit()

    resp = await client.get(
        "/v1/audit-events", headers={"Authorization": f"Bearer {issued.raw_key}"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert any(e["action"] == "note.generated" for e in body)
