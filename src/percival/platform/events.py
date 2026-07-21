"""Domain-event bus -- design.md D1: stage completion events drive webhooks.

Redis Streams, not Pub/Sub: Pub/Sub silently drops messages published while
no subscriber is connected, which is unacceptable for "notify the webhook
dispatcher a session finished processing" -- Streams persist events and
support consumer groups (at-least-once delivery, explicit ack), which the
webhook subsystem (task 1.9) reads from.
"""

import json
from typing import Any

import redis.asyncio as redis

STREAM_KEY = "percival:domain-events"
CONSUMER_GROUP = "webhook-dispatcher"


async def publish_event(
    redis_client: redis.Redis, *, event_type: str, tenant_id: str, payload: dict[str, Any]
) -> str:
    """Returns the Redis stream entry ID."""
    fields: dict[str, str | bytes | int | float] = {
        "event_type": event_type,
        "tenant_id": tenant_id,
        "payload": json.dumps(payload),
    }
    entry_id: str = await redis_client.xadd(STREAM_KEY, fields)  # type: ignore[arg-type]
    return entry_id


async def ensure_consumer_group(redis_client: redis.Redis) -> None:
    try:
        await redis_client.xgroup_create(STREAM_KEY, CONSUMER_GROUP, id="0", mkstream=True)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise
