"""WP6 item 3: the stream handshake validates `sample_rate` against the
declared codec. A missing, non-integer or unsupported value is answered with
{"type": "error", "code": "unsupported_sample_rate"} and close code 4003
before the session changes state -- instead of being accepted, stored as
whatever was sent and failing later. A valid format the live transcriber
does not take (e.g. pcm16 at 16 kHz, opus at 48 kHz) keeps the existing
behaviour: accepted, stored, `live_transcription_error`
stream_format_unsupported."""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from httpx_ws import WebSocketDisconnect, aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.ingestion import streaming
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
from percival.platform.auth import issue_api_key
from tests.extraction_fakes import make_session, make_tenant


@pytest.fixture(scope="session")
async def ws_client() -> AsyncIterator[httpx.AsyncClient]:
    """See tests/test_session_stream.py's ws_client for why this is
    session-scoped and torn down by hand."""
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


async def _session(db: AsyncSession, name: str) -> tuple[str, str, dict[str, str]]:
    tenant = await make_tenant(db, name)
    issued = await issue_api_key(db, tenant_id=tenant.id, scopes=["sessions:write"])
    clinical_session = await make_session(db, tenant.id, status=SessionStatus.CREATED)
    await db.commit()
    return tenant.id, clinical_session.id, {"Authorization": f"Bearer {issued.raw_key}"}


async def _status(tenant_id: str, session_id: str) -> str:
    async with get_session_factory()() as db:
        row = await (await TenantScopedRepository.create(db, tenant_id, ClinicalSession)).get(
            session_id
        )
        assert row is not None
        return row.status


@pytest.mark.parametrize(
    ("label", "start"),
    [
        ("missing", {"type": "start", "codec": "pcm16"}),
        ("string", {"type": "start", "codec": "pcm16", "sample_rate": "24000"}),
        ("not-a-pcm-rate", {"type": "start", "codec": "pcm16", "sample_rate": 12345}),
        ("not-an-opus-rate", {"type": "start", "codec": "opus", "sample_rate": 44100}),
        ("negative", {"type": "start", "codec": "pcm16", "sample_rate": -24000}),
        ("boolean", {"type": "start", "codec": "pcm16", "sample_rate": True}),
    ],
)
async def test_unsupported_sample_rate_is_a_protocol_error_before_any_state_change(
    db_session: AsyncSession, ws_client: httpx.AsyncClient, label: str, start: dict[str, Any]
) -> None:
    tenant_id, session_id, headers = await _session(db_session, f"handshake-{label}")

    url = f"ws://test/v1/sessions/{session_id}/stream"
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json(start)
        error = await ws.receive_json(timeout=10)
        assert error["type"] == "error", error
        with pytest.raises(WebSocketDisconnect) as closed:
            await ws.receive_json(timeout=10)

    assert error["type"] == "error"
    assert error["code"] == "unsupported_sample_rate"
    assert "sample_rate" in error["message"]
    assert closed.value.code == 4003
    assert await _status(tenant_id, session_id) == "created"


async def test_valid_but_not_live_format_is_still_accepted_with_its_reason(
    db_session: AsyncSession, ws_client: httpx.AsyncClient
) -> None:
    _, session_id, headers = await _session(db_session, "handshake-pcm16k")

    url = f"ws://test/v1/sessions/{session_id}/stream"
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 16000})
        started = await ws.receive_json(timeout=10)

    assert started["type"] == "started"
    assert started["live_transcription"] is False
    assert started["live_transcription_error"] == "stream_format_unsupported"


def test_validate_sample_rate_accepts_supported_rates_and_integral_floats() -> None:
    validate = streaming.validate_sample_rate
    assert validate("pcm16", 24000) == 24000
    assert validate("pcm16", 44100.0) == 44100
    assert validate("opus", 48000) == 48000
    with pytest.raises(streaming.UnsupportedSampleRateError):
        validate("opus", 22050)
    with pytest.raises(streaming.UnsupportedSampleRateError):
        validate("pcm16", 24000.5)
    with pytest.raises(streaming.UnsupportedSampleRateError):
        validate("pcm16", None)
