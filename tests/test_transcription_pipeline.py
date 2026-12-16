"""End-to-end batch pipeline: upload -> transcribe_session_audio job ->
persisted transcript -> session completed -> audio discarded (specs/
audio-ingestion: tasks 2.6/2.8/2.10 wired together).

Runs the job function directly rather than through a live ARQ worker loop
-- there's no worker process in the test environment, and calling the
function is what the worker itself does. Skipped without OPENAI_API_KEY:
hits the real OpenAI API against tests/fixtures/es_sample_consultation.wav
(see test_asr_openai.py for why this isn't mocked)."""

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.config import get_settings
from percival.ingestion.storage import audio_exists, transient_audio_key
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant
from percival.platform.queue import get_arq_pool
from percival.transcripts.jobs import transcribe_session_audio

_FIXTURE_PATH = "tests/fixtures/es_sample_consultation.wav"


async def _make_tenant(session: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    session.add(tenant)
    await session.flush()
    return tenant


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app())
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.mark.live
@pytest.mark.skipif(not get_settings().openai_api_key, reason="requires OPENAI_API_KEY")
async def test_batch_upload_pipeline_produces_transcript_and_completes_session(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "pipeline-e2e")
    issued = await issue_api_key(
        db_session, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    create_resp = await client.post(
        "/v1/sessions",
        json={"professional_ref": "dr-pipeline", "mode": "remote"},
        headers=headers,
    )
    assert create_resp.status_code == 201
    session_id = create_resp.json()["id"]

    with open(_FIXTURE_PATH, "rb") as f:
        upload_resp = await client.post(
            f"/v1/sessions/{session_id}/audio",
            files={"file": ("consultation.wav", f.read(), "audio/wav")},
            headers=headers,
        )
    assert upload_resp.status_code == 202
    assert upload_resp.json()["status"] == "processing"

    key = transient_audio_key(tenant.id, session_id, "wav")
    assert await audio_exists(key) is True

    pool = await get_arq_pool()
    await transcribe_session_audio(
        {"job_try": 1, "max_tries": 3, "redis": pool}, tenant.id, session_id
    )

    get_resp = await client.get(f"/v1/sessions/{session_id}", headers=headers)
    assert get_resp.json()["status"] == "completed"

    transcript_resp = await client.get(f"/v1/sessions/{session_id}/transcript", headers=headers)
    assert transcript_resp.status_code == 200
    body = transcript_resp.json()
    assert "abdominal" in body["text"].lower()
    assert body["provider"] == "openai"
    assert len(body["segments"]) >= 1
    # Session locale defaults to es-CL, which has its own pack -- no fallback.
    assert body["locale_pack_used"] == "es-CL"
    assert body["locale_pack_fallback"] is False

    # Discard-by-default retention (task 2.10): audio is gone once the
    # transcript is finalized, not just eventually via the TTL backstop.
    assert await audio_exists(key) is False
