import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.config import get_settings
from percival.ingestion.storage import audio_exists, transient_audio_key
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant

WAV_BODY = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 100


async def _make_tenant(session: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    session.add(tenant)
    await session.flush()
    return tenant


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app())
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def _create_session(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    resp = await client.post(
        "/v1/sessions",
        json={"professional_ref": "dr-audio", "mode": "remote"},
        headers=headers,
    )
    assert resp.status_code == 201
    session_id: str = resp.json()["id"]
    return session_id


async def test_upload_requires_scope(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "upload-noscope")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["audit:read"])
    await db_session.commit()

    resp = await client.post(
        "/v1/sessions/whatever/audio",
        files={"file": ("audio.wav", WAV_BODY, "audio/wav")},
        headers={"Authorization": f"Bearer {issued.raw_key}"},
    )
    assert resp.status_code == 403


async def test_upload_unknown_session_is_404(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "upload-404")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()

    resp = await client.post(
        "/v1/sessions/nonexistent/audio",
        files={"file": ("audio.wav", WAV_BODY, "audio/wav")},
        headers={"Authorization": f"Bearer {issued.raw_key}"},
    )
    assert resp.status_code == 404


async def test_successful_upload_transitions_to_processing_and_stores_object(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "upload-ok")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    session_id = await _create_session(client, headers)
    resp = await client.post(
        f"/v1/sessions/{session_id}/audio",
        files={"file": ("audio.wav", WAV_BODY, "audio/wav")},
        headers=headers,
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "processing"

    key = transient_audio_key(tenant.id, session_id, "wav")
    assert await audio_exists(key) is True


async def test_upload_rejects_corrupt_file_session_stays_created(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "upload-corrupt")
    issued = await issue_api_key(
        db_session, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    session_id = await _create_session(client, headers)
    resp = await client.post(
        f"/v1/sessions/{session_id}/audio",
        files={"file": ("audio.wav", b"<html>not audio</html>", "audio/wav")},
        headers=headers,
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_failed"

    get_resp = await client.get(f"/v1/sessions/{session_id}", headers=headers)
    assert get_resp.json()["status"] == "created"


async def test_upload_rejects_when_session_not_in_created_state(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "upload-wrongstate")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    session_id = await _create_session(client, headers)
    await client.post(f"/v1/sessions/{session_id}/cancel", headers=headers)

    resp = await client.post(
        f"/v1/sessions/{session_id}/audio",
        files={"file": ("audio.wav", WAV_BODY, "audio/wav")},
        headers=headers,
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["details"]["current_status"] == "cancelled"


async def test_upload_rejects_oversized_file(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await _make_tenant(db_session, "upload-oversized")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    session_id = await _create_session(client, headers)

    get_settings.cache_clear()
    monkeypatch.setenv("PERCIVAL_MAX_AUDIO_UPLOAD_BYTES", "10")
    try:
        resp = await client.post(
            f"/v1/sessions/{session_id}/audio",
            files={"file": ("audio.wav", WAV_BODY, "audio/wav")},
            headers=headers,
        )
    finally:
        get_settings.cache_clear()

    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_failed"
