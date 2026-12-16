import asyncio
from collections.abc import AsyncGenerator

import httpx
import pytest
from httpx_ws import aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.config import get_settings
from percival.ingestion.storage import audio_exists, chunk_key
from percival.ingestion.streaming import encode_chunk_frame
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant


async def _make_tenant(session: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    session.add(tenant)
    await session.flush()
    return tenant


@pytest.fixture
async def client() -> httpx.AsyncClient:
    """Plain HTTP client for session CRUD/verification calls."""
    transport = httpx.ASGITransport(app=create_app())
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.fixture(scope="session")
async def ws_client() -> AsyncGenerator[httpx.AsyncClient]:
    """WS-capable client, used *only* for aconnect_ws calls.

    Kept entirely separate from the plain `client` fixture: ASGIWebSocketTransport
    left the client's headers polluted with WS-upgrade headers after use in
    testing, which then misrouted subsequent plain HTTP calls on the same
    client into its WS handling path. Never share one client between WS and
    HTTP traffic.

    Session-scoped (not function-scoped, unlike `client` above): anyio task
    groups must be entered/exited in the exact same asyncio Task, and
    repeated function-scoped enter/exit cycles under pytest-asyncio hit
    "Attempted to exit cancel scope in a different task than it was entered
    in". Entering once for the whole session sidesteps it for every test.

    It resurfaces one last time at *final* teardown, after the last test has
    already passed: pytest-asyncio finalizes a session-scoped async fixture
    from a slightly different task than the one its __aenter__ ran in. This
    is cosmetic (nothing left open, no test outcome affected -- confirmed by
    tearing down manually below instead of via `async with`, which avoids
    anyio's stricter same-task check on cancel-scope __exit__ entirely) but
    left uncaught it reports as a false-positive test-run error.
    """
    transport = ASGIWebSocketTransport(app=create_app())
    client_instance = httpx.AsyncClient(transport=transport, base_url="http://test")
    await client_instance.__aenter__()
    try:
        yield client_instance
    finally:
        try:
            await client_instance.__aexit__(None, None, None)
        except RuntimeError as exc:
            if "different task" not in str(exc):
                raise


async def _create_session(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    resp = await client.post(
        "/v1/sessions",
        json={"professional_ref": "dr-stream", "mode": "remote"},
        headers=headers,
    )
    assert resp.status_code == 201
    session_id: str = resp.json()["id"]
    return session_id


def ws_url(session_id: str) -> str:
    return f"ws://test/v1/sessions/{session_id}/stream"


# --- handshake / auth / state gating ---------------------------------------


async def test_auth_failure_closes_with_custom_code(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-badauth")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    session_id = await _create_session(
        client, {"Authorization": f"Bearer {issued.raw_key}"}
    )

    with pytest.raises(Exception):  # noqa: PT011, B017 -- WebSocketUpgradeError
        async with aconnect_ws(
            ws_url(session_id), ws_client, headers={"Authorization": "Bearer pcv_bogus"}
        ):
            pass


async def test_missing_scope_rejected(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-noscope")
    creator_key = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    limited_key = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["audit:read"])
    await db_session.commit()
    session_id = await _create_session(
        client, {"Authorization": f"Bearer {creator_key.raw_key}"}
    )

    with pytest.raises(Exception):  # noqa: PT011, B017
        async with aconnect_ws(
            ws_url(session_id),
            ws_client,
            headers={"Authorization": f"Bearer {limited_key.raw_key}"},
        ):
            pass


async def test_unknown_session_rejected(
    ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-unknown")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    with pytest.raises(Exception):  # noqa: PT011, B017
        async with aconnect_ws(ws_url("nonexistent"), ws_client, headers=headers):
            pass


async def test_terminal_session_rejects_stream(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-terminal")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)
    await client.post(f"/v1/sessions/{session_id}/cancel", headers=headers)

    with pytest.raises(Exception):  # noqa: PT011, B017
        async with aconnect_ws(ws_url(session_id), ws_client, headers=headers):
            pass


async def test_handshake_then_first_chunk(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-basic")
    issued = await issue_api_key(
        db_session, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)

    async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
        started = await ws.receive_json()
        # 16 kHz is stored but not live-transcribed (only pcm16 @ 24 kHz is):
        # the client is told up front, and the session will end failed.
        assert started == {
            "type": "started",
            "session_id": session_id,
            "resumed_from": None,
            "live_transcription": False,
            "live_transcription_error": "stream_format_unsupported",
        }

        await ws.send_bytes(encode_chunk_frame(0, b"first-chunk-audio"))
        ack = await ws.receive_json()
        assert ack == {"type": "ack", "seq": 0}

    get_resp = await client.get(f"/v1/sessions/{session_id}", headers=headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "active"

    key = chunk_key(tenant.id, session_id, 0)
    assert await audio_exists(key) is True


async def test_unsupported_codec_rejected(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-badcodec")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)

    async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "flac", "sample_rate": 16000})
        error = await ws.receive_json()
        assert error["type"] == "error"
        assert error["code"] == "unsupported_codec"


# --- sequencing --------------------------------------------------------


async def test_gap_is_reported_not_rejected(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-gap")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)

    async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
        await ws.receive_json()

        await ws.send_bytes(encode_chunk_frame(5, b"skipped-ahead"))
        gap_msg = await ws.receive_json()
        assert gap_msg == {"type": "gap", "expected": 0, "got": 5}
        ack = await ws.receive_json()
        assert ack == {"type": "ack", "seq": 5}

    key = chunk_key(tenant.id, session_id, 5)
    assert await audio_exists(key) is True


async def test_duplicate_resend_is_acked_without_reprocessing(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-dup")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)

    async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
        await ws.receive_json()

        await ws.send_bytes(encode_chunk_frame(0, b"chunk-zero"))
        await ws.receive_json()  # {"type": "ack", "seq": 0}

        # Resend the same chunk (simulates a client retry after a brief drop).
        await ws.send_bytes(encode_chunk_frame(0, b"chunk-zero"))
        ack = await ws.receive_json()
        assert ack == {"type": "ack", "seq": 0, "duplicate": True}


# --- pause / resume / end ------------------------------------------------


async def test_pause_discards_chunks_resume_re_enables(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-pause")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)

    async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
        await ws.receive_json()

        await ws.send_json({"type": "pause"})
        state = await ws.receive_json()
        assert state == {"type": "state", "status": "paused"}

        await ws.send_bytes(encode_chunk_frame(0, b"during-pause"))
        ack = await ws.receive_json()
        assert ack == {"type": "ack", "seq": 0, "discarded": True}

        await ws.send_json({"type": "resume"})
        state = await ws.receive_json()
        assert state == {"type": "state", "status": "active"}

        await ws.send_bytes(encode_chunk_frame(0, b"after-resume"))
        ack = await ws.receive_json()
        assert ack == {"type": "ack", "seq": 0}

    key = chunk_key(tenant.id, session_id, 0)
    assert await audio_exists(key) is True  # only the post-resume chunk landed


async def test_end_of_an_untranscribable_stream_fails_the_session_explicitly(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """WP4b loose end (a): a stream the realtime adapter cannot transcribe
    (here pcm16 @ 16 kHz) used to end in `processing` forever. Now `end`
    goes processing -> failed with error code stream_format_unsupported."""
    tenant = await _make_tenant(db_session, "stream-end")
    issued = await issue_api_key(
        db_session, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)

    async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
        await ws.receive_json()
        await ws.send_json({"type": "end"})
        assert await ws.receive_json() == {"type": "state", "status": "processing"}
        assert await ws.receive_json() == {"type": "state", "status": "failed"}

    get_resp = await client.get(f"/v1/sessions/{session_id}", headers=headers)
    assert get_resp.json()["status"] == "failed"


# --- reconnect / resume -----------------------------------------------------


async def test_reconnect_resumes_from_persisted_last_ack_seq(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-reconnect")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)

    async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
        await ws.receive_json()
        await ws.send_bytes(encode_chunk_frame(0, b"chunk-0"))
        await ws.receive_json()
        await ws.send_bytes(encode_chunk_frame(1, b"chunk-1"))
        await ws.receive_json()
    # Connection closed here (simulates a network drop) without 'end'.

    # A brand-new connection to the same session -- no in-memory state
    # carried over, only what's persisted on the Session row.
    async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
        started = await ws.receive_json()
        assert started["resumed_from"] == 1

        await ws.send_bytes(encode_chunk_frame(2, b"chunk-2"))
        ack = await ws.receive_json()
        assert ack == {"type": "ack", "seq": 2}

    for seq in (0, 1, 2):
        assert await audio_exists(chunk_key(tenant.id, session_id, seq)) is True


# --- idle timeout ------------------------------------------------------


async def test_idle_timeout_finalizes_session_after_disconnect(
    client: httpx.AsyncClient,
    ws_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_settings.cache_clear()
    monkeypatch.setenv("PERCIVAL_STREAM_IDLE_TIMEOUT_SECONDS", "0.2")
    try:
        tenant = await _make_tenant(db_session, "stream-idle")
        issued = await issue_api_key(
            db_session, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
        )
        await db_session.commit()
        headers = {"Authorization": f"Bearer {issued.raw_key}"}
        session_id = await _create_session(client, headers)

        async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
            await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
            await ws.receive_json()
        # Dropped without 'end' -- the finally block's watchdog should fire.

        await asyncio.sleep(0.5)  # > the 0.2s timeout, real asyncio time

        # Not live-transcribable (16 kHz): the idle finalization fails it
        # explicitly (it used to leave it `processing` forever).
        resp = await client.get(f"/v1/sessions/{session_id}", headers=headers)
        assert resp.json()["status"] == "failed"
    finally:
        get_settings.cache_clear()


async def test_reconnect_within_idle_window_prevents_finalization(
    client: httpx.AsyncClient,
    ws_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every disconnect spawns its own watchdog counting from *its own*
    # last_chunk_at, not a single shared timer -- so this test must check
    # status in the window after the FIRST watchdog's deadline (proving it
    # saw fresh activity from the reconnect and backed off) but before the
    # SECOND watchdog's deadline (which would legitimately fire if nothing
    # keeps the session alive after that too). Generous margins (~0.3-0.4s
    # padding either side of each deadline) to stay robust against real
    # asyncio/test scheduling jitter, not just the theoretical timeline:
    #   t=0.0   disconnect 1               -> W1 deadline = t=1.0
    #   t=0.3   reconnect + chunk + disconnect 2  -> W2 deadline = t=1.3
    #   t=1.15  check: after W1's deadline, before W2's -> must be "active"
    get_settings.cache_clear()
    monkeypatch.setenv("PERCIVAL_STREAM_IDLE_TIMEOUT_SECONDS", "1.0")
    try:
        tenant = await _make_tenant(db_session, "stream-idle-reconnect")
        issued = await issue_api_key(
            db_session, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
        )
        await db_session.commit()
        headers = {"Authorization": f"Bearer {issued.raw_key}"}
        session_id = await _create_session(client, headers)

        async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
            await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
            await ws.receive_json()

        await asyncio.sleep(0.3)

        async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
            await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
            await ws.receive_json()
            await ws.send_bytes(encode_chunk_frame(0, b"keep-alive-chunk"))
            await ws.receive_json()

        await asyncio.sleep(0.85)  # lands at t~=1.15: past W1, before W2

        resp = await client.get(f"/v1/sessions/{session_id}", headers=headers)
        assert resp.json()["status"] == "active"
    finally:
        get_settings.cache_clear()
