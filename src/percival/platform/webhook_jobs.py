"""Webhook delivery by the worker -- specs/api-platform: Webhooks for
asynchronous results ("retried with exponential backoff for at least 24
hours on failure, and observable via a delivery-log API").

Two jobs, registered in platform/queue.py:

- deliver_webhooks(tenant_id, delivery_ids): sends deliveries that a request
  path recorded with webhooks.enqueue_event(), right after its commit
  (publish_event / schedule_deliveries), so no HTTP request waits on a
  tenant's endpoint.
- retry_due_webhook_deliveries (cron, every minute at :00): every delivery
  whose next_retry_at has passed -- failed attempts, and pending deliveries
  whose deliver_webhooks job never ran (Redis down, worker lost) -- gets
  another attempt. webhooks.deliver_once() records it in the delivery log
  and applies the backoff, or marks the delivery exhausted once an attempt
  fails more than 24 h after the delivery was created.

Claiming: before sending, a job claims its deliveries -- row locks taken
with SKIP LOCKED, next_retry_at pushed out by CLAIM_LEASE -- and commits,
so two jobs (a slow sweep and the next one, or a sweep and
deliver_webhooks) never send the same delivery at once, and no transaction
stays open while waiting on an endpoint. A claim whose job dies before the
attempt is recorded simply expires with its lease.

webhook_deliveries has FORCE ROW LEVEL SECURITY and the application role has
no BYPASSRLS, so the sweep walks the tenants table (not tenant-scoped) and
scopes each tenant's claim with the RLS GUC: one statement pair per active
tenant per minute, in a single transaction. Fine at pilot scale; the place
to revisit (a due-index outside RLS) when tenants number in the thousands.

Logs carry delivery and tenant ids and error class names only.
"""

import logging
import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from arq import cron
from arq.cron import CronJob
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from ulid import ULID

from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.platform.models import Tenant
from percival.platform.queue import enqueue_stage, get_arq_pool
from percival.platform.webhook_models import WebhookDelivery, WebhookEndpoint
from percival.platform.webhooks import (
    DELIVERY_TIMEOUT_SECONDS,
    RETRYABLE_STATUSES,
    STATUS_EXHAUSTED,
    deliver_once,
    enqueue_event,
)

logger = logging.getLogger(__name__)

JOB_NAME = "deliver_webhooks"
RETRY_CRON_NAME = "retry_due_webhook_deliveries"
# How long a claimed delivery is hidden from other jobs while one sends it.
CLAIM_LEASE = timedelta(minutes=15)
# At most this many deliveries are attempted per sweep (each attempt can
# take DELIVERY_TIMEOUT_SECONDS); the rest wait for the next minute.
SWEEP_BATCH = 50
_JOB_TIMEOUT_MARGIN_SECONDS = 120.0


def job_timeout_seconds() -> float:
    """ARQ timeout of both jobs: a full batch of attempts that all time out,
    plus the database work."""
    return SWEEP_BATCH * DELIVERY_TIMEOUT_SECONDS + _JOB_TIMEOUT_MARGIN_SECONDS


def _http_client() -> httpx.AsyncClient:
    # Seam for tests (deliveries through a mock transport).
    return httpx.AsyncClient()


def delivery_job_id() -> str:
    return f"webhooks:{ULID()}"


async def schedule_deliveries(tenant_id: str, delivery_ids: Sequence[str]) -> None:
    """Queues deliver_webhooks for deliveries the caller has just committed.
    Never raises: when the queue is down, the retry sweep sends them within
    a minute instead."""
    if not delivery_ids:
        return
    try:
        pool = await get_arq_pool()
        await enqueue_stage(pool, JOB_NAME, tenant_id, list(delivery_ids), job_id=delivery_job_id())
    except Exception as exc:
        logger.warning(
            "Could not queue %d webhook delivery(ies) of tenant %s (%s); "
            "the retry sweep sends them instead",
            len(delivery_ids),
            tenant_id,
            type(exc).__name__,
        )


async def publish_event(
    db: AsyncSession, *, tenant_id: str, event_type: str, payload: dict[str, object]
) -> None:
    """Records the event's deliveries, commits the caller's transaction and
    queues them for the worker. For request paths; a worker stage that can
    wait uses webhooks.dispatch_event() instead."""
    delivery_ids = await enqueue_event(
        db, tenant_id=tenant_id, event_type=event_type, payload=payload
    )
    await db.commit()
    await schedule_deliveries(tenant_id, delivery_ids)


async def claim_due_deliveries(
    db: AsyncSession,
    tenant_id: str,
    *,
    now: datetime,
    limit: int,
    delivery_ids: Sequence[str] | None = None,
) -> list[str]:
    """Claims up to `limit` of the tenant's due deliveries (status pending or
    failed, next_retry_at passed), optionally only among `delivery_ids`.
    The caller commits to make the claim visible."""
    await TenantScopedRepository.create(db, tenant_id, WebhookDelivery)  # sets the RLS GUC
    due = (
        select(WebhookDelivery.id)
        .where(
            WebhookDelivery.tenant_id == tenant_id,
            WebhookDelivery.status.in_(RETRYABLE_STATUSES),
            WebhookDelivery.next_retry_at.is_not(None),
            WebhookDelivery.next_retry_at <= now,
        )
        .order_by(WebhookDelivery.next_retry_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    if delivery_ids is not None:
        due = due.where(WebhookDelivery.id.in_(list(delivery_ids)))
    claim = (
        update(WebhookDelivery)
        .where(WebhookDelivery.id.in_(due.scalar_subquery()))
        .values(next_retry_at=now + CLAIM_LEASE)
        .returning(WebhookDelivery.id)
        .execution_options(synchronize_session=False)
    )
    result = await db.execute(claim)
    return list(result.scalars().all())


async def _attempt(
    db: AsyncSession, http_client: httpx.AsyncClient, tenant_id: str, delivery_id: str
) -> None:
    delivery_repo = await TenantScopedRepository.create(db, tenant_id, WebhookDelivery)
    delivery = await delivery_repo.get(delivery_id)
    if delivery is None:
        return
    endpoint_repo = await TenantScopedRepository.create(db, tenant_id, WebhookEndpoint)
    endpoint = await endpoint_repo.get(delivery.endpoint_id)
    if endpoint is None or not endpoint.is_active:
        # The tenant disabled the endpoint since: give up on the delivery.
        delivery.status = STATUS_EXHAUSTED
        delivery.next_retry_at = None
        delivery.response_snippet = "endpoint inactive"
    else:
        await deliver_once(
            db,
            http_client,
            endpoint=endpoint,
            event_type=delivery.event_type,
            payload=delivery.payload,
            existing_delivery=delivery,
        )
    await db.commit()


async def _send_claimed(tenant_id: str, delivery_ids: Sequence[str]) -> None:
    """One attempt per claimed delivery, each recorded in its own commit."""
    async with get_session_factory()() as db, _http_client() as http_client:
        for delivery_id in delivery_ids:
            try:
                await _attempt(db, http_client, tenant_id, delivery_id)
            except Exception as exc:
                await db.rollback()
                logger.warning(
                    "Webhook delivery %s of tenant %s could not be attempted (%s); "
                    "retried when its claim expires",
                    delivery_id,
                    tenant_id,
                    type(exc).__name__,
                )


async def deliver_webhooks(ctx: dict[str, Any], tenant_id: str, delivery_ids: list[str]) -> int:
    """Sends the given deliveries now (those still due and unclaimed);
    returns how many were attempted."""
    async with get_session_factory()() as db:
        claimed = await claim_due_deliveries(
            db,
            tenant_id,
            now=datetime.now(UTC),
            limit=max(len(delivery_ids), 1),
            delivery_ids=delivery_ids,
        )
        await db.commit()
    await _send_claimed(tenant_id, claimed)
    return len(claimed)


async def retry_due_webhook_deliveries(ctx: dict[str, Any]) -> int:
    """The retry sweep: claims up to SWEEP_BATCH due deliveries across all
    active tenants (in random tenant order, so a backlog at one tenant
    cannot starve the others), then attempts them; returns how many."""
    now = datetime.now(UTC)
    claimed: list[tuple[str, list[str]]] = []
    remaining = SWEEP_BATCH
    async with get_session_factory()() as db:
        tenant_ids = list(
            (await db.execute(select(Tenant.id).where(Tenant.is_active))).scalars().all()
        )
        random.shuffle(tenant_ids)
        for tenant_id in tenant_ids:
            if remaining <= 0:
                break
            ids = await claim_due_deliveries(db, tenant_id, now=now, limit=remaining)
            if ids:
                claimed.append((tenant_id, ids))
                remaining -= len(ids)
        await db.commit()
    for tenant_id, ids in claimed:
        await _send_claimed(tenant_id, ids)
    total = sum(len(ids) for _, ids in claimed)
    if total:
        logger.info("Webhook retry sweep attempted %d delivery(ies)", total)
    return total


def retry_cron_job() -> CronJob:
    """Every minute at second 0; `unique` keeps two workers from running the
    same tick."""
    return cron(
        retry_due_webhook_deliveries,
        name=RETRY_CRON_NAME,
        second=0,
        timeout=job_timeout_seconds(),
        unique=True,
        max_tries=1,
    )
