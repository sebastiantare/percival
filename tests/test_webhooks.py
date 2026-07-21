import hashlib
import hmac
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant
from percival.platform.webhooks import (
    InvalidWebhookUrlError,
    compute_backoff_delay,
    deliver_once,
    dispatch_event,
    is_within_retry_window,
    register_endpoint,
    sign_payload,
)


async def _make_tenant(session: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    session.add(tenant)
    await session.flush()
    return tenant


async def test_register_endpoint_rejects_non_https(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "webhook-http-reject")
    with pytest.raises(InvalidWebhookUrlError):
        await register_endpoint(
            db_session, tenant_id=tenant.id, url="http://example.com/webhook"
        )


async def test_register_endpoint_accepts_https(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "webhook-https-ok")
    endpoint = await register_endpoint(
        db_session, tenant_id=tenant.id, url="https://example.com/webhook", event_types=["a"]
    )
    await db_session.commit()

    assert endpoint.url == "https://example.com/webhook"
    assert len(endpoint.secret) == 64  # 32 bytes hex-encoded
    assert endpoint.event_types == ["a"]


def test_sign_payload_matches_manual_hmac() -> None:
    secret = "s3cr3t"
    body = b'{"a":1}'
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert sign_payload(secret, body) == expected


def test_compute_backoff_delay_grows_and_caps() -> None:
    d1 = compute_backoff_delay(1)
    d2 = compute_backoff_delay(2)
    d3 = compute_backoff_delay(3)
    assert d1 < d2 < d3
    huge = compute_backoff_delay(30)
    assert huge == timedelta(hours=6)  # capped


def test_is_within_retry_window() -> None:
    now = datetime.now(UTC)
    assert is_within_retry_window(now - timedelta(hours=23), now=now) is True
    assert is_within_retry_window(now - timedelta(hours=25), now=now) is False


async def test_deliver_once_success_records_delivery(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "webhook-deliver-ok")
    endpoint = await register_endpoint(
        db_session, tenant_id=tenant.id, url="https://receiver.example/hook"
    )
    await db_session.commit()

    received: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        received["signature"] = request.headers.get("x-percival-signature")
        received["body"] = request.content
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        delivery = await deliver_once(
            db_session,
            client,
            endpoint=endpoint,
            event_type="session.completed",
            payload={"session_id": "sess_1"},
        )
    await db_session.commit()

    assert delivery.status == "success"
    assert delivery.attempt_count == 1
    assert delivery.response_status == 200
    assert delivery.next_retry_at is None
    expected_sig = sign_payload(endpoint.secret, received["body"])  # type: ignore[arg-type]
    assert received["signature"] == expected_sig


async def test_deliver_once_failure_schedules_retry(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "webhook-deliver-fail")
    endpoint = await register_endpoint(
        db_session, tenant_id=tenant.id, url="https://receiver.example/hook"
    )
    await db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        delivery = await deliver_once(
            db_session,
            client,
            endpoint=endpoint,
            event_type="session.completed",
            payload={"session_id": "sess_2"},
        )
    await db_session.commit()

    assert delivery.status == "failed"
    assert delivery.response_status == 500
    assert delivery.next_retry_at is not None
    assert delivery.next_retry_at > datetime.now(UTC)


async def test_deliver_once_network_error_marks_failed(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "webhook-deliver-neterror")
    endpoint = await register_endpoint(
        db_session, tenant_id=tenant.id, url="https://unreachable.example/hook"
    )
    await db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        delivery = await deliver_once(
            db_session,
            client,
            endpoint=endpoint,
            event_type="session.completed",
            payload={},
        )
    await db_session.commit()

    assert delivery.status == "failed"
    assert delivery.response_status is None
    assert "connection refused" in (delivery.response_snippet or "")


async def test_dispatch_event_only_sends_to_subscribed_endpoints(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "webhook-dispatch-filter")
    subscribed = await register_endpoint(
        db_session,
        tenant_id=tenant.id,
        url="https://subscribed.example/hook",
        event_types=["note.generated"],
    )
    unsubscribed = await register_endpoint(
        db_session,
        tenant_id=tenant.id,
        url="https://unsubscribed.example/hook",
        event_types=["session.completed"],
    )
    catch_all = await register_endpoint(
        db_session, tenant_id=tenant.id, url="https://catchall.example/hook", event_types=[]
    )
    await db_session.commit()

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        deliveries = await dispatch_event(
            db_session,
            client,
            tenant_id=tenant.id,
            event_type="note.generated",
            payload={"note_id": "n1"},
        )
    await db_session.commit()

    delivered_endpoint_ids = {d.endpoint_id for d in deliveries}
    assert subscribed.id in delivered_endpoint_ids
    assert catch_all.id in delivered_endpoint_ids
    assert unsubscribed.id not in delivered_endpoint_ids
    assert len(calls) == 2


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app())
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_create_webhook_endpoint_requires_scope(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "webhook-api-noscope")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()

    resp = await client.post(
        "/v1/webhooks",
        json={"url": "https://example.com/hook"},
        headers={"Authorization": f"Bearer {issued.raw_key}"},
    )
    assert resp.status_code == 403


async def test_create_webhook_endpoint_rejects_http_url(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "webhook-api-http")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["webhooks:manage"])
    await db_session.commit()

    resp = await client.post(
        "/v1/webhooks",
        json={"url": "http://example.com/hook"},
        headers={"Authorization": f"Bearer {issued.raw_key}"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_failed"


async def test_create_and_list_deliveries_end_to_end(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "webhook-api-e2e")
    issued = await issue_api_key(
        db_session, tenant_id=tenant.id, scopes=["webhooks:manage", "webhooks:read"]
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    create_resp = await client.post(
        "/v1/webhooks", json={"url": "https://example.com/hook"}, headers=headers
    )
    assert create_resp.status_code == 201
    endpoint_id = create_resp.json()["id"]
    assert "secret" in create_resp.json()

    deliveries_resp = await client.get(f"/v1/webhooks/{endpoint_id}/deliveries", headers=headers)
    assert deliveries_resp.status_code == 200
    assert deliveries_resp.json() == []


async def test_list_deliveries_for_unknown_endpoint_is_404(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "webhook-api-404")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["webhooks:read"])
    await db_session.commit()

    resp = await client.get(
        "/v1/webhooks/nonexistent-id/deliveries",
        headers={"Authorization": f"Bearer {issued.raw_key}"},
    )
    assert resp.status_code == 404
