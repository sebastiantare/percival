import json

import pytest

from percival.platform.events import (
    CONSUMER_GROUP,
    STREAM_KEY,
    ensure_consumer_group,
    publish_event,
)
from percival.platform.redis_client import get_redis


@pytest.fixture(scope="session", autouse=True)
async def _consumer_group() -> None:
    await ensure_consumer_group(get_redis())


async def test_publish_event_returns_entry_id() -> None:
    entry_id = await publish_event(
        get_redis(),
        event_type="session.completed",
        tenant_id="tenant-events-1",
        payload={"session_id": "sess_1"},
    )
    assert entry_id is not None
    assert "-" in entry_id  # Redis stream IDs look like "<ms>-<seq>"


async def test_published_event_is_readable_via_consumer_group() -> None:
    redis_client = get_redis()
    await publish_event(
        redis_client,
        event_type="note.generated",
        tenant_id="tenant-events-2",
        payload={"note_id": "note_1"},
    )

    messages = await redis_client.xreadgroup(
        CONSUMER_GROUP, "test-consumer", {STREAM_KEY: ">"}, count=50
    )
    assert messages, "expected at least one pending message for the consumer group"

    found = False
    for _stream_name, entries in messages:
        for _entry_id, fields in entries:
            if fields.get("event_type") == "note.generated":
                payload = json.loads(fields["payload"])
                if payload.get("note_id") == "note_1":
                    found = True
    assert found


async def test_ensure_consumer_group_is_idempotent() -> None:
    redis_client = get_redis()
    await ensure_consumer_group(redis_client)  # first call in the autouse fixture
    await ensure_consumer_group(redis_client)  # must not raise BUSYGROUP
