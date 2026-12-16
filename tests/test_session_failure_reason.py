"""WP6 item 1: a session that ends `failed` says why on GET /v1/sessions/{id}
(`error_code`, `error_stage`; additive response fields) and in the
`session.failed` webhook. Codes and stage names only -- never clinical text
or provider error bodies.

Covers the live-stream path (a format the realtime adapter does not take),
the batch path (no speech recognised by the ASR job), the batch upload whose
transcription job cannot be queued, a completed session (no error fields)
and a failed row from before the columns existed (realtime fallback)."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from httpx_ws import aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.v1 import session_audio
from percival.app import create_app
from percival.asr.models import TranscriptResult
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
from percival.ingestion.streaming import encode_chunk_frame
from percival.platform.auth import issue_api_key
from percival.platform.queue import get_arq_pool
from percival.platform.webhook_models import WebhookDelivery
from percival.platform.webhooks import register_endpoint
from percival.transcripts import jobs as transcription_jobs
from tests.extraction_fakes import WebhookRecorder, make_session, make_tenant

WAV_HEADER = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64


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


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _tenant(db: AsyncSession, name: str) -> tuple[str, dict[str, str]]:
    tenant = await make_tenant(db, name)
    issued = await issue_api_key(
        db, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
    )
    await db.commit()
    return tenant.id, {"Authorization": f"Bearer {issued.raw_key}"}


async def _queued(tenant_id: str) -> list[tuple[str, dict[str, object]]]:
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, WebhookDelivery)
        return [(d.event_type, d.payload) for d in await repo.list()]


async def test_unsupported_stream_format_failure_is_readable_on_the_session(
    db_session: AsyncSession, ws_client: httpx.AsyncClient, client: httpx.AsyncClient
) -> None:
    tenant_id, headers = await _tenant(db_session, "fail-reason-stream")
    clinical_session = await make_session(db_session, tenant_id, status=SessionStatus.CREATED)
    await db_session.commit()
    await register_endpoint(db_session, tenant_id=tenant_id, url="https://hooks.example.test/f")
    await db_session.commit()

    url = f"ws://test/v1/sessions/{clinical_session.id}/stream"
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "opus", "sample_rate": 48000})
        assert (await ws.receive_json())["type"] == "started"
        await ws.send_bytes(encode_chunk_frame(0, b"\x00" * 200))

        async def until_failed() -> None:
            while True:
                message = await ws.receive_json()
                if message.get("type") == "ack":
                    await ws.send_json({"type": "end"})
                if message == {"type": "state", "status": "failed"}:
                    return

        await asyncio.wait_for(until_failed(), timeout=20)

    body = (await client.get(f"/v1/sessions/{clinical_session.id}", headers=headers)).json()
    assert body["status"] == "failed"
    assert body["error_code"] == "stream_format_unsupported"
    assert body["error_stage"] == "realtime"
    assert await _queued(tenant_id) == [
        (
            "session.failed",
            {
                "session_id": clinical_session.id,
                "status": "failed",
                "error_code": "stream_format_unsupported",
                "error_stage": "realtime",
            },
        )
    ]


class _NothingHeardASR:
    name = "silent-batch"
    model = "silent-batch-model"

    async def transcribe_file(
        self, audio: bytes, *, filename: str, language: str | None = None, locale: str | None = None
    ) -> TranscriptResult:
        return TranscriptResult(
            text="",
            language="es",
            duration_seconds=3.0,
            segments=[],
            provider=self.name,
            model=self.model,
        )


async def test_batch_no_speech_failure_is_readable_on_the_session_and_in_the_webhook(
    db_session: AsyncSession, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_download(key: str) -> bytes:
        return b"RIFF-silence"

    recorder = WebhookRecorder()
    monkeypatch.setattr(transcription_jobs, "download_audio", fake_download)
    monkeypatch.setattr(transcription_jobs, "get_asr_batch", lambda: _NothingHeardASR())
    monkeypatch.setattr(transcription_jobs, "_http_client", recorder.client)
    tenant_id, headers = await _tenant(db_session, "fail-reason-batch")
    clinical_session = await make_session(db_session, tenant_id, status=SessionStatus.PROCESSING)
    clinical_session.audio_format = "wav"
    await db_session.commit()
    await recorder.register(db_session, tenant_id)

    await transcription_jobs.transcribe_session_audio(
        {"job_try": 1, "max_tries": 3, "redis": await get_arq_pool()},
        tenant_id,
        clinical_session.id,
    )

    body = (await client.get(f"/v1/sessions/{clinical_session.id}", headers=headers)).json()
    assert (body["status"], body["error_code"], body["error_stage"]) == (
        "failed",
        "no_speech_detected",
        "transcription",
    )
    assert recorder.of_type("session.failed") == [
        {
            "session_id": clinical_session.id,
            "status": "failed",
            "error_code": "no_speech_detected",
            "error_stage": "transcription",
        }
    ]


async def test_upload_whose_job_cannot_be_queued_reports_the_enqueue_failure(
    db_session: AsyncSession, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_pool() -> Any:
        raise ConnectionError("redis down")

    monkeypatch.setattr(session_audio, "get_arq_pool", broken_pool)
    tenant_id, headers = await _tenant(db_session, "fail-reason-enqueue")
    clinical_session = await make_session(db_session, tenant_id, status=SessionStatus.CREATED)
    await db_session.commit()

    resp = await client.post(
        f"/v1/sessions/{clinical_session.id}/audio",
        files={"file": ("a.wav", WAV_HEADER, "audio/wav")},
        headers=headers,
    )

    assert resp.status_code == 503
    body = (await client.get(f"/v1/sessions/{clinical_session.id}", headers=headers)).json()
    assert (body["status"], body["error_code"], body["error_stage"]) == (
        "failed",
        "transcription_enqueue_failed",
        "transcription",
    )
    # The queue error's class name is audited; the session carries only the code.
    assert "redis down" not in str(body) and "ConnectionError" not in str(body)


async def test_sessions_that_did_not_fail_carry_no_error_fields(
    db_session: AsyncSession, client: httpx.AsyncClient
) -> None:
    tenant_id, headers = await _tenant(db_session, "fail-reason-none")
    clinical_session = await make_session(db_session, tenant_id, status=SessionStatus.COMPLETED)
    await db_session.commit()

    body = (await client.get(f"/v1/sessions/{clinical_session.id}", headers=headers)).json()
    assert body["status"] == "completed"
    assert body["error_code"] is None and body["error_stage"] is None


async def test_a_failed_row_from_before_the_columns_falls_back_to_the_realtime_code(
    db_session: AsyncSession, client: httpx.AsyncClient
) -> None:
    tenant_id, headers = await _tenant(db_session, "fail-reason-legacy")
    clinical_session = await make_session(db_session, tenant_id, status=SessionStatus.FAILED)
    clinical_session.realtime_unavailable = True
    clinical_session.realtime_unavailable_code = None
    await db_session.commit()

    async with get_session_factory()() as db:
        row = await (await TenantScopedRepository.create(db, tenant_id, ClinicalSession)).get(
            clinical_session.id
        )
        assert row is not None and row.error_code is None

    body = (await client.get(f"/v1/sessions/{clinical_session.id}", headers=headers)).json()
    assert (body["error_code"], body["error_stage"]) == ("realtime_unavailable", "realtime")
