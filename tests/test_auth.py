import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.deps import get_current_tenant, require_scope
from percival.app import create_app
from percival.errors import AuthenticationError, ForbiddenError
from percival.platform.auth import authenticate, hash_key, issue_api_key, revoke_api_key
from percival.platform.models import Tenant


async def _make_tenant(session: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    session.add(tenant)
    await session.flush()
    return tenant


async def test_hash_key_is_deterministic() -> None:
    assert hash_key("pcv_abc123") == hash_key("pcv_abc123")
    assert hash_key("pcv_abc123") != hash_key("pcv_abc124")


async def test_issue_and_authenticate_roundtrip(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "roundtrip-tenant")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()

    record = await authenticate(db_session, issued.raw_key)
    assert record is not None
    assert record.tenant_id == tenant.id
    assert record.scopes == ["sessions:write"]
    assert record.last_used_at is not None


async def test_authenticate_wrong_key_returns_none(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "wrongkey-tenant")
    await issue_api_key(db_session, tenant_id=tenant.id)
    await db_session.commit()

    assert await authenticate(db_session, "pcv_not-a-real-key") is None


async def test_authenticate_revoked_key_returns_none(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "revoked-tenant")
    issued = await issue_api_key(db_session, tenant_id=tenant.id)
    await db_session.commit()

    await revoke_api_key(db_session, api_key_id=issued.api_key.id)
    await db_session.commit()

    assert await authenticate(db_session, issued.raw_key) is None


async def test_get_current_tenant_rejects_missing_header(db_session: AsyncSession) -> None:
    with pytest.raises(AuthenticationError):
        await get_current_tenant(authorization=None, session=db_session)


async def test_get_current_tenant_rejects_malformed_header(db_session: AsyncSession) -> None:
    with pytest.raises(AuthenticationError):
        await get_current_tenant(authorization="NotBearer xyz", session=db_session)


async def test_require_scope_rejects_missing_scope(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "scope-tenant")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()

    ctx = await get_current_tenant(authorization=f"Bearer {issued.raw_key}", session=db_session)
    check = require_scope("templates:manage")
    with pytest.raises(ForbiddenError):
        await check(tenant=ctx)


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app())
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_whoami_end_to_end(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "whoami-tenant")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()

    resp = await client.get("/v1/whoami", headers={"Authorization": f"Bearer {issued.raw_key}"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["tenant_id"] == tenant.id
    assert body["scopes"] == ["sessions:write"]


async def test_whoami_rejects_bad_key(client: httpx.AsyncClient) -> None:
    resp = await client.get("/v1/whoami", headers={"Authorization": "Bearer pcv_bogus"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "authentication_failed"
