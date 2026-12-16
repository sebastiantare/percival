"""Webhook registration, HMAC signing, and delivery -- specs/api-platform:
Webhooks for asynchronous results.

Two ways to emit an event:
- dispatch_event(): one delivery attempt per subscribed endpoint, now
  (worker stages, which can afford to wait on an endpoint);
- enqueue_event(): records pending deliveries without sending anything; the
  worker sends them (platform/webhook_jobs.py). For request paths, which
  must not wait on a tenant's endpoint.

Either way, every attempt is recorded on its WebhookDelivery row (the
delivery log), and a failed one is given a next_retry_at that the worker's
retry sweep honours: exponential backoff (30 s doubling, capped at 6 h per
wait), and once an attempt fails more than 24 h after the delivery was
created, the delivery is marked exhausted and never tried again.

Delivery statuses: pending (not attempted yet), success, failed (will be
retried at next_retry_at), exhausted (given up).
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
DELIVERY_TIMEOUT_SECONDS = 10.0

STATUS_PENDING = "pending"
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
STATUS_EXHAUSTED = "exhausted"
# Statuses the retry sweep picks up once next_retry_at has passed.
RETRYABLE_STATUSES = (STATUS_PENDING, STATUS_FAILED)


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
    """Performs exactly one delivery attempt and records the outcome. It
    does not sleep or loop: a failed attempt gets a next_retry_at (backoff
    by attempt number) that the worker's retry sweep picks up
    (platform/webhook_jobs.py), or -- for an existing delivery whose first
    attempt is more than 24 h old -- the exhausted status."""
    body = json.dumps(payload, sort_keys=True).encode("utf-8")
    signature = sign_payload(endpoint.secret, body)

    repo = await TenantScopedRepository.create(session, endpoint.tenant_id, WebhookDelivery)
    delivery = existing_delivery or WebhookDelivery(
        tenant_id=endpoint.tenant_id,
        endpoint_id=endpoint.id,
        event_type=event_type,
        payload=payload,
        status=STATUS_PENDING,
        attempt_count=0,
    )
    # The retry window runs from the delivery's creation. A new delivery's
    # created_at is set by the database on insert, so its window is "now".
    window_start = existing_delivery.created_at if existing_delivery is not None else None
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
            timeout=DELIVERY_TIMEOUT_SECONDS,
        )
        delivery.response_status = response.status_code
        delivery.response_snippet = response.text[:500]
        if 200 <= response.status_code < 300:
            delivery.status = STATUS_SUCCESS
            delivery.next_retry_at = None
        else:
            _schedule_retry(delivery, window_start)
    except httpx.HTTPError as exc:
        # httpx transport errors describe the connection (refused, timed
        # out, TLS), never the payload -- and the payload carries ids only.
        delivery.response_status = None
        delivery.response_snippet = str(exc)[:500]
        _schedule_retry(delivery, window_start)

    if existing_delivery is None:
        repo.add(delivery)
    await session.flush()
    return delivery


def _schedule_retry(delivery: WebhookDelivery, window_start: datetime | None) -> None:
    now = datetime.now(UTC)
    if window_start is not None and not is_within_retry_window(window_start, now=now):
        delivery.status = STATUS_EXHAUSTED
        delivery.next_retry_at = None
        return
    delivery.status = STATUS_FAILED
    delivery.next_retry_at = now + compute_backoff_delay(delivery.attempt_count)


async def _subscribed_endpoints(
    session: AsyncSession, *, tenant_id: str, event_type: str
) -> list[WebhookEndpoint]:
    """Active endpoints subscribed to event_type (empty event_types on an
    endpoint means "subscribed to everything")."""
    repo = await TenantScopedRepository.create(session, tenant_id, WebhookEndpoint)
    return [
        endpoint
        for endpoint in await repo.list()
        if endpoint.is_active and (not endpoint.event_types or event_type in endpoint.event_types)
    ]


async def dispatch_event(
    session: AsyncSession,
    http_client: httpx.AsyncClient,
    *,
    tenant_id: str,
    event_type: str,
    payload: dict[str, object],
) -> list[WebhookDelivery]:
    """Fans one domain event out to every subscribed endpoint, one attempt
    each, now."""
    deliveries = []
    for endpoint in await _subscribed_endpoints(
        session, tenant_id=tenant_id, event_type=event_type
    ):
        deliveries.append(
            await deliver_once(
                session, http_client, endpoint=endpoint, event_type=event_type, payload=payload
            )
        )
    return deliveries


async def enqueue_event(
    session: AsyncSession, *, tenant_id: str, event_type: str, payload: dict[str, object]
) -> list[str]:
    """Records one pending delivery per subscribed endpoint, in the caller's
    transaction, without sending anything; returns their ids. After
    committing, the caller hands the ids to
    webhook_jobs.schedule_deliveries(); if that never happens, the retry
    sweep sends them within a minute (next_retry_at is now)."""
    repo = await TenantScopedRepository.create(session, tenant_id, WebhookDelivery)
    now = datetime.now(UTC)
    deliveries = []
    for endpoint in await _subscribed_endpoints(
        session, tenant_id=tenant_id, event_type=event_type
    ):
        delivery = WebhookDelivery(
            tenant_id=tenant_id,
            endpoint_id=endpoint.id,
            event_type=event_type,
            payload=payload,
            status=STATUS_PENDING,
            attempt_count=0,
            next_retry_at=now,
        )
        repo.add(delivery)
        deliveries.append(delivery)
    if deliveries:
        await session.flush()
    return [delivery.id for delivery in deliveries]
