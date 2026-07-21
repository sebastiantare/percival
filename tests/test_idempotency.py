import hashlib

import httpx
import pytest
from fastapi import FastAPI
from ulid import ULID

from percival.platform.idempotency import install_idempotency_middleware
from percival.platform.redis_client import get_redis


def _fresh_key() -> str:
    # Idempotency keys are client-generated; using a fresh one per test run
    # (rather than a hardcoded literal) avoids colliding with a previous
    # run's cached response, which persists in Redis for 24h.
    return str(ULID())


@pytest.fixture
async def counting_app() -> tuple[FastAPI, list[int]]:
    calls: list[int] = []
    app = FastAPI()
    install_idempotency_middleware(app)

    @app.post("/echo")
    async def echo() -> dict[str, int]:
        calls.append(1)
        return {"count": len(calls)}

    return app, calls


@pytest.fixture
async def client_for(counting_app: tuple[FastAPI, list[int]]) -> httpx.AsyncClient:
    app, _ = counting_app
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_no_idempotency_key_runs_every_time(
    client_for: httpx.AsyncClient, counting_app: tuple[FastAPI, list[int]]
) -> None:
    _, calls = counting_app
    await client_for.post("/echo")
    await client_for.post("/echo")
    assert len(calls) == 2


async def test_same_idempotency_key_replays_first_response(
    client_for: httpx.AsyncClient, counting_app: tuple[FastAPI, list[int]]
) -> None:
    _, calls = counting_app
    headers = {"Idempotency-Key": _fresh_key(), "Authorization": "Bearer pcv_a"}

    first = await client_for.post("/echo", headers=headers)
    second = await client_for.post("/echo", headers=headers)

    assert len(calls) == 1  # handler only actually ran once
    assert first.json() == second.json() == {"count": 1}
    assert "Idempotency-Replayed" not in first.headers
    assert second.headers.get("Idempotency-Replayed") == "true"


async def test_different_idempotency_keys_run_independently(
    client_for: httpx.AsyncClient, counting_app: tuple[FastAPI, list[int]]
) -> None:
    _, calls = counting_app
    auth = {"Authorization": "Bearer pcv_a"}

    await client_for.post("/echo", headers={"Idempotency-Key": _fresh_key(), **auth})
    await client_for.post("/echo", headers={"Idempotency-Key": _fresh_key(), **auth})

    assert len(calls) == 2


async def test_same_key_different_tenant_does_not_collide(
    client_for: httpx.AsyncClient, counting_app: tuple[FastAPI, list[int]]
) -> None:
    _, calls = counting_app
    shared_key = _fresh_key()

    await client_for.post(
        "/echo", headers={"Idempotency-Key": shared_key, "Authorization": "Bearer pcv_a"}
    )
    await client_for.post(
        "/echo", headers={"Idempotency-Key": shared_key, "Authorization": "Bearer pcv_b"}
    )

    assert len(calls) == 2


async def test_concurrent_same_key_second_request_gets_409(
    client_for: httpx.AsyncClient, counting_app: tuple[FastAPI, list[int]]
) -> None:
    _, calls = counting_app
    auth = "Bearer pcv_c"
    key = _fresh_key()
    headers = {"Idempotency-Key": key, "Authorization": auth}

    # Pre-acquire the lock directly (simulates a slow in-flight first
    # request) without letting the handler complete and release it. Mirrors
    # _redis_key's formula rather than constructing a fake Request.
    redis_client = get_redis()
    raw = f"{auth}:POST:/echo:{key}"
    lock_key = f"idem:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"
    await redis_client.set(lock_key, "IN_PROGRESS", nx=True, ex=30)

    resp = await client_for.post("/echo", headers=headers)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "idempotency_key_in_progress"
    assert len(calls) == 0

    await redis_client.delete(lock_key)


async def test_get_requests_are_never_deduplicated(
    counting_app: tuple[FastAPI, list[int]],
) -> None:
    app, calls = counting_app

    @app.get("/echo-get")
    async def echo_get() -> dict[str, int]:
        calls.append(1)
        return {"count": len(calls)}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.get("/echo-get", headers={"Idempotency-Key": "irrelevant-for-get"})
        await client.get("/echo-get", headers={"Idempotency-Key": "irrelevant-for-get"})

    assert len(calls) == 2
