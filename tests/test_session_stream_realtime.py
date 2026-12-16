"""Real-time WebSocket streaming bridged live to OpenAI's Realtime API --
specs/transcription: Streaming transcription with interim results.

Only pcm16 @ 24000 Hz triggers the bridge (see asr/openai_realtime.py).
Skipped without OPENAI_API_KEY -- hits the real OpenAI Realtime API with
the same synthesized Spanish fixture used by the batch pipeline tests, no
mocking (see test_asr_openai.py for why)."""

import asyncio
import wave
from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
import pytest
from httpx_ws import aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.config import get_settings
from percival.ingestion.streaming import encode_chunk_frame
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant

_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "es_sample_consultation.wav"


async def _make_tenant(session: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    session.add(tenant)
    await session.flush()
    return tenant


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app())
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.fixture(scope="session")
async def ws_client() -> AsyncGenerator[httpx.AsyncClient]:
    """See test_session_stream.py's ws_client fixture for why this is
    session-scoped and torn down manually."""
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
        json={"professional_ref": "dr-realtime", "mode": "remote"},
        headers=headers,
    )
    assert resp.status_code == 201
    session_id: str = resp.json()["id"]
    return session_id


def ws_url(session_id: str) -> str:
    return f"ws://test/v1/sessions/{session_id}/stream"


def _load_pcm16_24k() -> bytes:
    with wave.open(str(_FIXTURE_PATH), "rb") as w:
        assert w.getframerate() == 24000
        assert w.getsampwidth() == 2
        assert w.getnchannels() == 1
        return w.readframes(10_000_000)


@pytest.mark.live
@pytest.mark.skipif(not get_settings().openai_api_key, reason="requires OPENAI_API_KEY")
async def test_realtime_bridge_produces_live_transcript_and_completes_session(
    client: httpx.AsyncClient, ws_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "stream-realtime")
    issued = await issue_api_key(
        db_session, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)

    pcm = _load_pcm16_24k()
    received: list[dict] = []

    async with aconnect_ws(ws_url(session_id), ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 24000})
        started = await ws.receive_json()
        assert started["type"] == "started"

        async def receiver() -> None:
            while True:
                msg = await ws.receive_json()
                received.append(msg)
                if msg.get("type") == "state" and msg.get("status") == "completed":
                    return

        async def sender() -> None:
            chunk_size = 24000 * 2 // 5  # ~200ms per chunk
            for seq, i in enumerate(range(0, len(pcm), chunk_size)):
                await ws.send_bytes(encode_chunk_frame(seq, pcm[i : i + chunk_size]))
                await asyncio.sleep(0.05)
            await ws.send_json({"type": "end"})

        await asyncio.wait_for(
            asyncio.gather(receiver(), sender()), timeout=60
        )

    finals = [m for m in received if m.get("type") == "transcript" and m.get("partial") is False]
    interims = [m for m in received if m.get("type") == "transcript" and m.get("partial") is True]
    assert len(finals) >= 1
    assert len(interims) >= 1
    assert "abdominal" in " ".join(f["segment"]["text"] for f in finals).lower()

    get_resp = await client.get(f"/v1/sessions/{session_id}", headers=headers)
    assert get_resp.json()["status"] == "completed"

    transcript_resp = await client.get(f"/v1/sessions/{session_id}/transcript", headers=headers)
    assert transcript_resp.status_code == 200
    body = transcript_resp.json()
    assert body["provider"] == "openai-realtime"
    assert "abdominal" in body["text"].lower()
    assert len(body["segments"]) >= 1
