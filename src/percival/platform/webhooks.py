"""Webhook registration, HMAC signing, and delivery -- specs/api-platform:
Webhooks for asynchronous results.
"""

import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from percival.db.repository import TenantScopedRepository
from percival.platform.webhook_models import WebhookDelivery, WebhookEndpoint

_SECRET_BYTES = 32
_BACKOFF_BASE_SECONDS = 30
_BACKOFF_MAX_SECONDS = 6 * 60 * 60  # 6h cap per attempt
_RETRY_WINDOW = timedelta(hours=24)  # per specs/api-platform: >= 24h of retries


class InvalidWebhookUrlError(ValueError):
    pass


def _validate_https(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise InvalidWebhookUrlError(f"Webhook URL must be HTTPS, got scheme {parsed.scheme!r}.")


async def register_endpoint(
    session: AsyncSession, *, tenant_id: str, url: str, event_types: list[str] | None = None
) -> WebhookEndpoint:
    _validate_https(url)
    repo = await TenantScopedRepository.create(session, tenant_id, WebhookEndpoint)
    endpoint = WebhookEndpoint(
        tenant_id=tenant_id,
        url=url,
        secret=secrets.token_hex(_SECRET_BYTES),
        event_types=event_types or [],
    )
    repo.add(endpoint)
    await session.flush()
    return endpoint


def sign_payload(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def compute_backoff_delay(attempt: int) -> timedelta:
    """Exponential backoff, capped per-attempt at 6h. attempt is 1-indexed
    (the delay *before* this attempt, given `attempt - 1` prior failures)."""
    seconds = min(_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)), _BACKOFF_MAX_SECONDS)
    return timedelta(seconds=seconds)


def is_within_retry_window(first_attempt_at: datetime, *, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    return now - first_attempt_at < _RETRY_WINDOW


async def deliver_once(
    session: AsyncSession,
    http_client: httpx.AsyncClient,
    *,
    endpoint: WebhookEndpoint,
    event_type: str,
    payload: dict[str, object],
    existing_delivery: WebhookDelivery | None = None,
) -> WebhookDelivery:
    """Performs exactly one delivery attempt and records the outcome.
    Scheduling the *next* retry (via next_retry_at + the job queue) is the
    caller's responsibility -- this function does not sleep or loop."""
    body = json.dumps(payload, sort_keys=True).encode("utf-8")
    signature = sign_payload(endpoint.secret, body)

    repo = await TenantScopedRepository.create(session, endpoint.tenant_id, WebhookDelivery)
    delivery = existing_delivery or WebhookDelivery(
        tenant_id=endpoint.tenant_id,
        endpoint_id=endpoint.id,
        event_type=event_type,
        payload=payload,
        status="pending",
        attempt_count=0,
    )
    delivery.attempt_count += 1
    delivery.last_attempt_at = datetime.now(UTC)

    try:
        response = await http_client.post(
            endpoint.url,
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Percival-Signature": signature,
                "X-Percival-Event": event_type,
            },
            timeout=10.0,
        )
        delivery.response_status = response.status_code
        delivery.response_snippet = response.text[:500]
        if 200 <= response.status_code < 300:
            delivery.status = "success"
            delivery.next_retry_at = None
        else:
            delivery.status = "failed"
            delivery.next_retry_at = datetime.now(UTC) + compute_backoff_delay(
                delivery.attempt_count
            )
    except httpx.HTTPError as exc:
        delivery.response_status = None
        delivery.response_snippet = str(exc)[:500]
        delivery.status = "failed"
        delivery.next_retry_at = datetime.now(UTC) + compute_backoff_delay(delivery.attempt_count)

    if existing_delivery is None:
        repo.add(delivery)
    await session.flush()
    return delivery


async def dispatch_event(
    session: AsyncSession,
    http_client: httpx.AsyncClient,
    *,
    tenant_id: str,
    event_type: str,
    payload: dict[str, object],
) -> list[WebhookDelivery]:
    """Fans one domain event out to every active endpoint subscribed to it
    (empty event_types on an endpoint means "subscribed to everything")."""
    repo = await TenantScopedRepository.create(session, tenant_id, WebhookEndpoint)
    endpoints = await repo.list()
    deliveries = []
    for endpoint in endpoints:
        if not endpoint.is_active:
            continue
        if endpoint.event_types and event_type not in endpoint.event_types:
            continue
        deliveries.append(
            await deliver_once(
                session, http_client, endpoint=endpoint, event_type=event_type, payload=payload
            )
        )
    return deliveries
