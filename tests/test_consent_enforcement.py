"""WP6 item 7 / OpenSpec task 6.1 -- specs/compliance-security: Patient-
consent tracking. "Tenants SHALL be configurable as `consent_required`, in
which case the system MUST refuse to start processing sessions lacking the
attestation." Scenario "Consent enforced": a consent_required tenant's
session without an attestation that attempts to stream audio is rejected
with a consent error until the attestation is provided.

- The flag is per tenant (tenants.consent_required, default off: existing
  tenants behave as before), set by scripts/create_tenant.py
  --consent-required.
- Enforced where audio would be accepted: the batch upload (409
  `consent_required`) and the stream handshake (error `consent_required`,
  close 4005). The session stays `created` and no audio is stored.
- POST /v1/sessions/{id}/consent attests after creation.
- Audit: `session.consent_attested` (consent changes, at creation or later)
  and `session.consent_missing` (a refused attempt)."""

import importlib.util
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from httpx_ws import WebSocketDisconnect, aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.v1 import session_audio
from percival.app import create_app
from percival.compliance.audit import list_recent
from percival.db.session import get_session_factory
from percival.ingestion.storage import audio_exists, transient_audio_key
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant
from tests.extraction_fakes import make_tenant

WAV_BODY = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 100
ROOT = Path(__file__).resolve().parent.parent


class EnqueueRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(args)


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> EnqueueRecorder:
    recorder = EnqueueRecorder()
    monkeypatch.setattr(session_audio, "enqueue_stage", recorder)
    return recorder


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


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


async def _tenant(
    db: AsyncSession, name: str, *, consent_required: bool
) -> tuple[str, str, dict[str, str]]:
    tenant = await make_tenant(db, name)
    tenant.consent_required = consent_required
    issued = await issue_api_key(
        db, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
    )
    await db.commit()
    return tenant.id, issued.api_key.id, {"Authorization": f"Bearer {issued.raw_key}"}


async def _create(client: httpx.AsyncClient, headers: dict[str, str], **extra: Any) -> str:
    resp = await client.post(
        "/v1/sessions",
        json={"professional_ref": "dr-consent", "mode": "presential", **extra},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    session_id: str = resp.json()["id"]
    return session_id


async def _upload(client: httpx.AsyncClient, session_id: str, headers: dict[str, str]) -> Any:
    return await client.post(
        f"/v1/sessions/{session_id}/audio",
        files={"file": ("c.wav", WAV_BODY, "audio/wav")},
        headers=headers,
    )


async def _audit(tenant_id: str) -> list[Any]:
    async with get_session_factory()() as db:
        return list(reversed(await list_recent(db, tenant_id=tenant_id)))


async def test_upload_without_attestation_is_refused_until_consent_is_attested(
    client: httpx.AsyncClient, db_session: AsyncSession, enqueued: EnqueueRecorder
) -> None:
    tenant_id, key_id, headers = await _tenant(db_session, "consent-upload", consent_required=True)
    session_id = await _create(client, headers)

    refused = await _upload(client, session_id, headers)

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "consent_required"
    session = (await client.get(f"/v1/sessions/{session_id}", headers=headers)).json()
    assert session["status"] == "created" and session["consent_attested"] is False
    assert not await audio_exists(transient_audio_key(tenant_id, session_id, "wav"))
    assert enqueued.calls == []

    attested = await client.post(
        f"/v1/sessions/{session_id}/consent", json={"consent_method": "verbal"}, headers=headers
    )
    assert attested.status_code == 200, attested.text
    body = attested.json()
    assert body["consent_attested"] is True
    assert body["consent_method"] == "verbal"
    assert body["consent_attested_at"] is not None

    accepted = await _upload(client, session_id, headers)
    assert accepted.status_code == 202, accepted.text
    assert len(enqueued.calls) == 1

    events = [(e.action, e.actor_id, e.details) for e in await _audit(tenant_id)]
    assert ("session.consent_missing", key_id, {"via": "upload"}) in events
    assert ("session.consent_attested", key_id, {"method": "verbal"}) in events
    actions = [a for a, _, _ in events]
    assert actions.index("session.consent_missing") < actions.index("session.consent_attested")
    assert actions.index("session.consent_attested") < actions.index("session.audio_uploaded")


async def test_stream_without_attestation_is_refused_with_a_consent_error(
    client: httpx.AsyncClient, db_session: AsyncSession, ws_client: httpx.AsyncClient
) -> None:
    tenant_id, _, headers = await _tenant(db_session, "consent-stream", consent_required=True)
    session_id = await _create(client, headers)

    url = f"ws://test/v1/sessions/{session_id}/stream"
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 24000})
        error = await ws.receive_json(timeout=10)
        assert error["type"] == "error", error
        with pytest.raises(WebSocketDisconnect) as closed:
            await ws.receive_json(timeout=10)

    assert error["code"] == "consent_required"
    assert closed.value.code == 4005
    session = (await client.get(f"/v1/sessions/{session_id}", headers=headers)).json()
    assert session["status"] == "created"
    events = [(e.action, e.details) for e in await _audit(tenant_id)]
    assert ("session.consent_missing", {"via": "stream"}) in events

    attested = await client.post(f"/v1/sessions/{session_id}/consent", json={}, headers=headers)
    assert attested.status_code == 200, attested.text
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "opus", "sample_rate": 48000})
        started = await ws.receive_json(timeout=10)
    assert started["type"] == "started"


async def test_attestation_at_creation_is_enough_and_is_audited(
    client: httpx.AsyncClient, db_session: AsyncSession, enqueued: EnqueueRecorder
) -> None:
    tenant_id, key_id, headers = await _tenant(
        db_session, "consent-at-create", consent_required=True
    )
    session_id = await _create(client, headers, consent_attested=True, consent_method="written")

    assert (await _upload(client, session_id, headers)).status_code == 202
    events = [(e.action, e.actor_id, e.details) for e in await _audit(tenant_id)]
    assert ("session.consent_attested", key_id, {"method": "written"}) in events
    assert "session.consent_missing" not in [a for a, _, _ in events]


async def test_tenants_without_the_flag_behave_as_before(
    client: httpx.AsyncClient, db_session: AsyncSession, enqueued: EnqueueRecorder
) -> None:
    tenant_id, _, headers = await _tenant(db_session, "consent-off", consent_required=False)
    session_id = await _create(client, headers)

    assert (await _upload(client, session_id, headers)).status_code == 202
    assert not [e for e in await _audit(tenant_id) if e.action.startswith("session.consent")]


async def test_attesting_twice_keeps_the_first_attestation_and_terminal_sessions_refuse(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant_id, _, headers = await _tenant(db_session, "consent-twice", consent_required=True)
    session_id = await _create(client, headers)
    url = f"/v1/sessions/{session_id}/consent"

    first = (await client.post(url, json={"consent_method": "verbal"}, headers=headers)).json()
    second = (await client.post(url, json={"consent_method": "written"}, headers=headers)).json()

    assert second["consent_method"] == "verbal"
    assert second["consent_attested_at"] == first["consent_attested_at"]
    attested = [e for e in await _audit(tenant_id) if e.action == "session.consent_attested"]
    assert len(attested) == 1

    other = await _create(client, headers)
    assert (await client.post(f"/v1/sessions/{other}/cancel", headers=headers)).is_success
    late = await client.post(f"/v1/sessions/{other}/consent", json={}, headers=headers)
    assert late.status_code == 409
    missing = await client.post(
        "/v1/sessions/01JZZZZZZZZZZZZZZZZZZZZZZZ/consent", json={}, headers=headers
    )
    assert missing.status_code == 404


def _create_tenant_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "create_tenant_script", ROOT / "scripts" / "create_tenant.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_create_tenant_script_sets_the_flag_only_when_asked() -> None:
    script = _create_tenant_script()

    flagged, _ = await script.create_tenant(
        name="consent-script-on", scopes=["sessions:write"], consent_required=True
    )
    default, _ = await script.create_tenant(name="consent-script-off", scopes=["sessions:write"])

    async with get_session_factory()() as db:
        assert (await db.get(Tenant, flagged.id)).consent_required is True  # type: ignore[union-attr]
        assert (await db.get(Tenant, default.id)).consent_required is False  # type: ignore[union-attr]
    assert script.parse_args(["--name", "x", "--consent-required"]).consent_required is True
    assert script.parse_args(["--name", "x"]).consent_required is False
