"""Webhook retries by the worker (platform/webhook_jobs.py; WP4a item 3) --
specs/api-platform: deliveries "retried with exponential backoff for at
least 24 hours on failure, and observable via a delivery-log API".

Before WP4a a failed delivery got a next_retry_at that nothing ever read.
Real Postgres, deliveries through an httpx mock transport (no network)."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.platform import webhook_jobs
from percival.platform.webhook_jobs import (
    CLAIM_LEASE,
    claim_due_deliveries,
    deliver_webhooks,
    retry_due_webhook_deliveries,
)
from percival.platform.webhook_models import WebhookDelivery, WebhookEndpoint
from percival.platform.webhooks import deliver_once, enqueue_event, register_endpoint
from tests.extraction_fakes import make_tenant


class _Receiver:
    """Answers every POST with the next scripted status (the last repeats)."""

    def __init__(self, *statuses: int) -> None:
        self._statuses = list(statuses)
        self.urls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        status = self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]
        return httpx.Response(status)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def _use(monkeypatch: pytest.MonkeyPatch, receiver: _Receiver) -> None:
    monkeypatch.setattr(webhook_jobs, "_http_client", receiver.client)


async def _failed_delivery(db: AsyncSession, name: str, url: str) -> tuple[str, str]:
    """(tenant_id, delivery_id) of a delivery whose first attempt got a 500."""
    tenant = await make_tenant(db, name)
    endpoint = await register_endpoint(db, tenant_id=tenant.id, url=url)
    await db.commit()
    async with _Receiver(500).client() as client:
        delivery = await deliver_once(
            db, client, endpoint=endpoint, event_type="session.completed", payload={"id": "x"}
        )
    await db.commit()
    assert delivery.status == "failed" and delivery.next_retry_at is not None
    return tenant.id, delivery.id


async def _load(tenant_id: str, delivery_id: str) -> WebhookDelivery:
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, WebhookDelivery)
        row = await repo.get(delivery_id)
        assert row is not None
        return row


async def _shift(
    tenant_id: str,
    delivery_id: str,
    *,
    next_retry_in: timedelta,
    created_ago: timedelta | None = None,
) -> None:
    """Moves a delivery's clock: makes it due (or not), ages it."""
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, WebhookDelivery)
        row = await repo.get(delivery_id)
        assert row is not None
        now = datetime.now(UTC)
        row.next_retry_at = now + next_retry_in
        if created_ago is not None:
            row.created_at = now - created_ago
        await db.commit()


async def test_the_sweep_retries_a_due_failed_delivery(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://sweep-retry.example.test/hook"
    tenant_id, delivery_id = await _failed_delivery(db_session, "webhook-sweep", url)
    receiver = _Receiver(200)
    _use(monkeypatch, receiver)

    # Not due yet (backoff): the sweep leaves it alone.
    await retry_due_webhook_deliveries({})
    assert url not in receiver.urls
    assert (await _load(tenant_id, delivery_id)).attempt_count == 1

    await _shift(tenant_id, delivery_id, next_retry_in=timedelta(seconds=-1))
    # Every due delivery in the database in one sweep (leftovers of other
    # test runs included), so this one cannot miss the batch.
    monkeypatch.setattr(webhook_jobs, "SWEEP_BATCH", 1_000_000)
    assert await retry_due_webhook_deliveries({}) >= 1

    assert receiver.urls.count(url) == 1
    row = await _load(tenant_id, delivery_id)
    assert (row.status, row.attempt_count, row.response_status) == ("success", 2, 200)
    assert row.next_retry_at is None


async def test_backoff_doubles_between_attempts(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, delivery_id = await _failed_delivery(
        db_session, "webhook-backoff", "https://backoff.example.test/hook"
    )
    first = await _load(tenant_id, delivery_id)
    assert first.next_retry_at is not None and first.last_attempt_at is not None
    assert first.next_retry_at - first.last_attempt_at == pytest.approx(
        timedelta(seconds=30), abs=timedelta(seconds=2)
    )
    _use(monkeypatch, _Receiver(503))
    await _shift(tenant_id, delivery_id, next_retry_in=timedelta(seconds=-1))

    assert await deliver_webhooks({}, tenant_id, [delivery_id]) == 1

    second = await _load(tenant_id, delivery_id)
    assert (second.status, second.attempt_count, second.response_status) == ("failed", 2, 503)
    assert second.next_retry_at is not None and second.last_attempt_at is not None
    assert second.next_retry_at - second.last_attempt_at == pytest.approx(
        timedelta(seconds=60), abs=timedelta(seconds=2)
    )


async def test_a_delivery_failing_after_24_hours_is_exhausted(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, delivery_id = await _failed_delivery(
        db_session, "webhook-exhausted", "https://exhausted.example.test/hook"
    )
    _use(monkeypatch, _Receiver(500))
    await _shift(
        tenant_id,
        delivery_id,
        next_retry_in=timedelta(seconds=-1),
        created_ago=timedelta(hours=24, minutes=1),
    )

    assert await deliver_webhooks({}, tenant_id, [delivery_id]) == 1

    row = await _load(tenant_id, delivery_id)
    assert (row.status, row.attempt_count, row.next_retry_at) == ("exhausted", 2, None)
    # Exhausted deliveries are never picked up again.
    assert await deliver_webhooks({}, tenant_id, [delivery_id]) == 0


async def test_a_delivery_within_the_window_keeps_retrying(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, delivery_id = await _failed_delivery(
        db_session, "webhook-window", "https://window.example.test/hook"
    )
    _use(monkeypatch, _Receiver(500))
    await _shift(
        tenant_id,
        delivery_id,
        next_retry_in=timedelta(seconds=-1),
        created_ago=timedelta(hours=23),
    )

    await deliver_webhooks({}, tenant_id, [delivery_id])

    row = await _load(tenant_id, delivery_id)
    assert row.status == "failed" and row.next_retry_at is not None


async def test_a_claimed_delivery_is_invisible_to_a_second_job(db_session: AsyncSession) -> None:
    """Two jobs never send one delivery at once: the claim locks the row
    (SKIP LOCKED) and, once committed, pushes next_retry_at out by the
    lease."""
    tenant_id, delivery_id = await _failed_delivery(
        db_session, "webhook-claim", "https://claim.example.test/hook"
    )
    await _shift(tenant_id, delivery_id, next_retry_in=timedelta(seconds=-1))
    now = datetime.now(UTC)
    factory = get_session_factory()

    async with factory() as first, factory() as second:
        assert await claim_due_deliveries(first, tenant_id, now=now, limit=10) == [delivery_id]
        # Uncommitted claim: the row is locked, the second job skips it.
        assert await claim_due_deliveries(second, tenant_id, now=now, limit=10) == []
        await second.rollback()
        await first.commit()
        # Committed claim: no longer due until the lease runs out.
        assert await claim_due_deliveries(second, tenant_id, now=now, limit=10) == []
        await second.rollback()

    row = await _load(tenant_id, delivery_id)
    assert row.next_retry_at is not None
    assert row.next_retry_at >= now + CLAIM_LEASE - timedelta(seconds=1)


async def test_a_delivery_to_a_disabled_endpoint_is_given_up(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, delivery_id = await _failed_delivery(
        db_session, "webhook-disabled", "https://disabled.example.test/hook"
    )
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, WebhookEndpoint)
        (endpoint,) = await repo.list()
        endpoint.is_active = False
        await db.commit()
    receiver = _Receiver(200)
    _use(monkeypatch, receiver)
    await _shift(tenant_id, delivery_id, next_retry_in=timedelta(seconds=-1))

    await deliver_webhooks({}, tenant_id, [delivery_id])

    assert receiver.urls == []
    row = await _load(tenant_id, delivery_id)
    assert (row.status, row.next_retry_at) == ("exhausted", None)


async def test_enqueued_event_is_pending_until_the_worker_sends_it(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request-path variant: nothing is sent when the event is
    recorded; the delivery job (or, failing that, the sweep) sends it."""
    tenant = await make_tenant(db_session, "webhook-enqueue")
    url = "https://enqueue.example.test/hook"
    await register_endpoint(db_session, tenant_id=tenant.id, url=url)
    await db_session.commit()
    receiver = _Receiver(200)
    _use(monkeypatch, receiver)

    (delivery_id,) = await enqueue_event(
        db_session, tenant_id=tenant.id, event_type="note.signed", payload={"note_id": "n1"}
    )
    await db_session.commit()
    pending = await _load(tenant.id, delivery_id)
    assert (pending.status, pending.attempt_count) == ("pending", 0)
    assert receiver.urls == []

    assert await deliver_webhooks({}, tenant.id, [delivery_id]) == 1
    assert receiver.urls == [url]
    assert (await _load(tenant.id, delivery_id)).status == "success"
