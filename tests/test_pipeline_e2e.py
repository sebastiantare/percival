"""End-to-end pipeline test -- the M2 definition of done (execution plan D13,
task 3.13; plan 2026-11-22 WP4), and the audio-retention verification of
task 2.10 (execution plan C3).

Through the public API and the real job functions, with the scripted fake
providers selected *through the model catalog* (PERCIVAL_MODEL_ROLES, the
same way a developer runs the stack with no keys): create a session, upload
audio, run the transcription job (fake ASR), the extraction job and the
note job (fake LLM answering with the synthetic Spanish consultation in
percival/fakes/consultation.py), read transcript / extraction / note, edit
a section, sign, add an addendum, read the usage.

What is asserted is plumbing, not model quality: every span of every fact
and every note section resolves to a segment id of the session's
transcript; the audio is gone from storage once the transcript is final and
both audit events say so; the webhook deliveries exist in pipeline order;
the audit trail has the expected actions and no clinical text anywhere in
its details (nor in any webhook payload).

The streaming variant runs the same pipeline from a WebSocket stream (fake
realtime ASR, audio-clock timing).

No worker runs: the jobs the API and stages enqueue into Redis are run here
by calling the job functions, then removed from the queue.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from arq.constants import default_queue_name, job_key_prefix
from botocore.exceptions import ClientError
from httpx_ws import aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport
from sqlalchemy.ext.asyncio import AsyncSession

from percival.aimodels import ModelCatalog, load_catalog
from percival.aimodels import catalog as catalog_module
from percival.app import create_app
from percival.config import Settings
from percival.extraction import jobs as extraction_jobs
from percival.fakes.consultation import (
    SCRIPT_DURATION_SECONDS,
    SCRIPTED_MODEL_ROLES,
    SEGMENTS,
    silent_wav,
)
from percival.ingestion.storage import (
    audio_exists,
    chunk_key,
    download_audio,
    transient_audio_key,
)
from percival.ingestion.streaming import encode_chunk_frame
from percival.notes import jobs as note_jobs
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant
from percival.platform.queue import get_arq_pool
from percival.text.folding import fold
from percival.transcripts import jobs as transcription_jobs
from tests.extraction_fakes import WebhookRecorder

SCOPES = [
    "sessions:write",
    "sessions:read",
    "webhooks:manage",
    "webhooks:read",
    "audit:read",
    "usage:read",
]
PIPELINE_EVENTS = [
    "transcript.ready",
    "session.completed",
    "extraction.completed",
    "note.generated",
    "note.signed",
]
EXPECTED_AUDIT_ACTIONS = {
    "session.created",
    "session.audio_uploaded",
    "session.transcribed",
    "session.audio_discarded",
    "extraction.completed",
    "note.generated",
    "note.section_edited",
    "note.signed",
    # The test's deliberate edit after signing: refused (409) and audited.
    "note.edit_rejected",
    "note.addendum_added",
    # The session is created with a consent attestation (WP6: consent changes).
    "session.consent_attested",
    # Reads of clinical content by the client (WP6: access auditing).
    "transcript.read",
    "extraction.read",
    "note.read",
}
EDITED_PLAN = (
    "Omeprazol 20 mg una vez al día en ayunas por cuatro semanas. Test de aire espirado. "
    "Control en un mes."
)
ADDENDUM = "Paciente informa que suspendió el café desde la consulta."
WAV_SECONDS = SCRIPT_DURATION_SECONDS / 10  # the fake scales its timings to the audio


# --- fixtures ----------------------------------------------------------------------------


@pytest.fixture
def scripted_catalog(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModelCatalog]:
    """Every role on the packaged scripted profiles, selected the way a
    developer does it: PERCIVAL_MODEL_ROLES as JSON in the environment."""
    monkeypatch.setenv("PERCIVAL_MODEL_ROLES", json.dumps(SCRIPTED_MODEL_ROLES))
    catalog = load_catalog(Settings())
    monkeypatch.setattr(catalog_module, "get_catalog", lambda: catalog)
    yield catalog


@pytest.fixture
def webhooks(monkeypatch: pytest.MonkeyPatch) -> WebhookRecorder:
    """Inline deliveries of the stages go through a mock transport."""
    recorder = WebhookRecorder()
    for module in (transcription_jobs, extraction_jobs, note_jobs):
        monkeypatch.setattr(module, "_http_client", recorder.client)
    return recorder


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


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


# --- helpers ---------------------------------------------------------------------------------


async def _tenant(db: AsyncSession, name: str) -> tuple[str, dict[str, str]]:
    tenant = Tenant(name=name)
    db.add(tenant)
    await db.flush()
    issued = await issue_api_key(db, tenant_id=tenant.id, scopes=SCOPES)
    await db.commit()
    return tenant.id, {"Authorization": f"Bearer {issued.raw_key}"}


async def _register_webhook(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    resp = await client.post(
        "/v1/webhooks", json={"url": WebhookRecorder.URL, "event_types": []}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    endpoint_id: str = resp.json()["id"]
    return endpoint_id


async def _create_session(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    resp = await client.post(
        "/v1/sessions",
        json={
            "professional_ref": "dr-e2e",
            "patient_ref": "pat-e2e-pseudonym",
            "mode": "presential",
            "locale": "es-CL",
            "consent_attested": True,
            "consent_method": "verbal",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    session_id: str = resp.json()["id"]
    return session_id


async def _dequeue(*job_ids: str) -> None:
    """Remove jobs the API/stages queued for a worker; this test runs them."""
    pool = await get_arq_pool()
    for job_id in job_ids:
        await pool.delete(job_key_prefix + job_id)
        await pool.zrem(default_queue_name, job_id)


def _ctx(pool: Any, job_id: str | None = None) -> dict[str, Any]:
    ctx: dict[str, Any] = {"job_try": 1, "max_tries": 3, "redis": pool}
    if job_id is not None:
        ctx["job_id"] = job_id
    return ctx


def _spans(payload: Any) -> Iterator[list[str]]:
    """Every `spans` list in an extraction payload, at any depth."""
    if isinstance(payload, dict):
        if isinstance(payload.get("spans"), list):
            yield payload["spans"]
        for value in payload.values():
            yield from _spans(value)
    elif isinstance(payload, list):
        for item in payload:
            yield from _spans(item)


def _fact_strings(payload: Any) -> Iterator[str]:
    if isinstance(payload, dict):
        if "spans" in payload and isinstance(payload.get("value"), str):
            yield payload["value"]
        for value in payload.values():
            yield from _fact_strings(value)
    elif isinstance(payload, list):
        for item in payload:
            yield from _fact_strings(item)


def _assert_no_clinical_text(blobs: list[Any], clinical_texts: list[str], where: str) -> None:
    folded_texts = [fold(t) for t in clinical_texts if len(t) >= 8]
    for blob in blobs:
        dumped = fold(json.dumps(blob, ensure_ascii=False))
        for text in folded_texts:
            assert text not in dumped, f"clinical text found in {where}: {blob!r}"


async def _verify_downstream(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    session_id: str,
    *,
    expected_timing: str,
) -> dict[str, Any]:
    """Reads transcript, extraction and note through the API and checks the
    provenance chain; returns what later checks need."""
    pool = await get_arq_pool()

    resp = await client.get(f"/v1/sessions/{session_id}/transcript", headers=headers)
    assert resp.status_code == 200, resp.text
    transcript = resp.json()
    segment_ids = {s["id"] for s in transcript["segments"]}
    assert [s["text"] for s in transcript["segments"]] == [s.text for s in SEGMENTS]
    assert transcript["timing_source"] == expected_timing
    assert transcript["profile_key"] == "fake/scripted-transcript"
    # Segment 3 is scripted with a low ASR confidence.
    assert [s["index"] for s in transcript["segments"] if s["low_confidence"]] == [3]

    # --- extraction stage (fake extractor via the catalog) ---
    extract_job = extraction_jobs.auto_job_id(session_id)
    tenant_id = (await client.get("/v1/whoami", headers=headers)).json()["tenant_id"]
    await extraction_jobs.extract_session(_ctx(pool, extract_job), tenant_id, session_id)
    await _dequeue(extract_job)

    resp = await client.get(f"/v1/sessions/{session_id}/extraction", headers=headers)
    assert resp.status_code == 200, resp.text
    extraction = resp.json()
    assert extraction["status"] == "completed"
    assert extraction["provenance"]["profile_key"] == "fake/scripted"
    payload = extraction["payload"]
    all_spans = list(_spans(payload))
    assert len(all_spans) == extraction["summary"]["fact_count"] > 20
    for spans in all_spans:
        assert spans and set(spans) <= segment_ids
    # Every scripted fact is grounded in the scripted transcript...
    assert extraction["dropped_facts"] == []
    # ...and the flags have something to show: the facts citing the
    # low-confidence segment, and the diagnosis scripted below threshold.
    assert extraction["summary"]["needs_review_count"] >= 3
    assert "low_asr_confidence" in payload["symptoms"][1]["name"]["flags"]
    assert "low_extraction_confidence" in payload["assessment"][1]["description"]["flags"]
    assert extraction["usage"]["input_tokens"] > 0 and extraction["usage"]["output_tokens"] > 0

    # --- note stage (fake note model via the catalog) ---
    note_job = note_jobs.auto_job_id(session_id, extraction["id"])
    await note_jobs.generate_note(
        _ctx(pool, note_job), tenant_id, session_id, extraction["id"], "soap", "auto"
    )
    await _dequeue(note_job)

    resp = await client.get(f"/v1/sessions/{session_id}/notes", headers=headers)
    (note_summary,) = resp.json()["notes"]
    resp = await client.get(f"/v1/notes/{note_summary['id']}", headers=headers)
    note = resp.json()
    assert note["status"] == "draft" and note["version"] == 1
    assert note["title"] == "Gastritis aguda"
    assert [s["key"] for s in note["sections"]] == ["subjetivo", "objetivo", "analisis", "plan"]
    assert note["discarded_citations"] == [] and note["uncited_facts"] == []
    for section in note["sections"]:
        assert section["content"] and section["authorship"] == "ai"
        assert section["provenance_spans"] and set(section["provenance_spans"]) <= segment_ids
        for cited in section["cited_facts"]:
            assert cited["spans"] and set(cited["spans"]) <= segment_ids
        assert "number_not_in_cited_facts" not in section["review_reasons"]

    resp = await client.get(
        f"/v1/notes/{note['id']}/sections/plan/provenance", headers=headers
    )
    provenance = resp.json()
    plan_section = next(s for s in note["sections"] if s["key"] == "plan")
    assert [s["id"] for s in provenance["segments"]] == [
        s["id"] for s in transcript["segments"] if s["id"] in plan_section["provenance_spans"]
    ]
    assert provenance["segments"]

    markdown = await client.get(f"/v1/notes/{note['id']}?format=markdown", headers=headers)
    assert markdown.status_code == 200 and "Gastritis aguda" in markdown.text

    return {
        "tenant_id": tenant_id,
        "transcript": transcript,
        "extraction": extraction,
        "note": note,
        "segment_ids": segment_ids,
    }


async def _edit_sign_addendum(
    client: httpx.AsyncClient, headers: dict[str, str], note: dict[str, Any]
) -> dict[str, Any]:
    plan_before = next(s for s in note["sections"] if s["key"] == "plan")
    resp = await client.patch(
        f"/v1/notes/{note['id']}/sections/plan",
        json={"content": EDITED_PLAN, "professional_ref": "dr-e2e", "expected_version": 1},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    edited = resp.json()
    assert edited["version"] == 2
    plan_after = next(s for s in edited["sections"] if s["key"] == "plan")
    assert plan_after["authorship"] == "human_edited"
    assert plan_after["provenance_spans"] == plan_before["provenance_spans"]

    resp = await client.post(
        f"/v1/notes/{note['id']}/sign",
        json={"professional_ref": "dr-e2e", "expected_version": 2},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    signed = resp.json()
    assert (signed["status"], signed["signed_by"], signed["signed_version"]) == (
        "signed",
        "dr-e2e",
        2,
    )
    # Signed is immutable: a further edit is refused.
    resp = await client.patch(
        f"/v1/notes/{note['id']}/sections/plan",
        json={"content": "otro texto", "professional_ref": "dr-e2e"},
        headers=headers,
    )
    assert resp.status_code == 409

    resp = await client.post(
        f"/v1/notes/{note['id']}/addenda",
        json={"content": ADDENDUM, "professional_ref": "dr-e2e"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["sequence"] == 1
    final: dict[str, Any] = (await client.get(f"/v1/notes/{note['id']}", headers=headers)).json()
    assert [a["content"] for a in final["addenda"]] == [ADDENDUM]
    return final


async def _audit(client: httpx.AsyncClient, headers: dict[str, str]) -> list[dict[str, Any]]:
    resp = await client.get("/v1/audit-events?limit=1000", headers=headers)
    assert resp.status_code == 200
    events: list[dict[str, Any]] = resp.json()
    return events


async def _deliveries(
    client: httpx.AsyncClient, headers: dict[str, str], endpoint_id: str
) -> list[dict[str, Any]]:
    resp = await client.get(f"/v1/webhooks/{endpoint_id}/deliveries", headers=headers)
    assert resp.status_code == 200
    deliveries: list[dict[str, Any]] = resp.json()
    return list(reversed(deliveries))  # the API lists newest first


def _clinical_texts(state: dict[str, Any], final_note: dict[str, Any]) -> list[str]:
    texts = [s["text"] for s in state["transcript"]["segments"]]
    texts += list(_fact_strings(state["extraction"]["payload"]))
    texts += [s["content"] for s in state["note"]["sections"]]
    texts += [s["content"] for s in final_note["sections"]]
    texts += [EDITED_PLAN, ADDENDUM]
    return texts


# --- batch upload --------------------------------------------------------------------------


async def test_batch_upload_runs_the_whole_pipeline_with_verifiable_provenance(
    db_session: AsyncSession,
    client: httpx.AsyncClient,
    scripted_catalog: ModelCatalog,
    webhooks: WebhookRecorder,
) -> None:
    tenant_id, headers = await _tenant(db_session, "e2e-batch")
    endpoint_id = await _register_webhook(client, headers)
    session_id = await _create_session(client, headers)

    resp = await client.post(
        f"/v1/sessions/{session_id}/audio",
        files={"file": ("consulta.wav", silent_wav(WAV_SECONDS), "audio/wav")},
        headers=headers,
    )
    assert resp.status_code == 202, resp.text
    audio_key = transient_audio_key(tenant_id, session_id, "wav")
    assert await audio_exists(audio_key)

    # --- transcription stage (fake ASR via the catalog) ---
    pool = await get_arq_pool()
    await transcription_jobs.transcribe_session_audio(_ctx(pool), tenant_id, session_id)
    await _dequeue(transcription_jobs.job_id_for(session_id))
    session = (await client.get(f"/v1/sessions/{session_id}", headers=headers)).json()
    assert session["status"] == "completed"

    # Task 2.10 verification: under the default discard policy no audio
    # survives the finalized transcript...
    assert not await audio_exists(audio_key)
    with pytest.raises(ClientError) as missing:
        await download_audio(audio_key)
    assert missing.value.response["Error"]["Code"] in ("NoSuchKey", "404")
    # ...and both steps are audit-logged.
    audit = {e["action"]: e for e in await _audit(client, headers)}
    assert audit["session.transcribed"]["details"] == {"provider": "fake", "segment_count": 19}
    assert audit["session.audio_discarded"]["details"] == {"deleted_count": 1}

    state = await _verify_downstream(client, headers, session_id, expected_timing="provider")
    transcript = state["transcript"]
    assert transcript["duration_seconds"] == pytest.approx(WAV_SECONDS)
    assert transcript["segments"][-1]["end_seconds"] == pytest.approx(WAV_SECONDS)

    final_note = await _edit_sign_addendum(client, headers, state["note"])

    # --- webhooks: one delivery per event, in pipeline order ---
    deliveries = await _deliveries(client, headers, endpoint_id)
    assert [d["event_type"] for d in deliveries] == PIPELINE_EVENTS
    assert [kind for kind, _ in webhooks.events] == PIPELINE_EVENTS[:-1]  # signed: queued
    assert webhooks.of_type("transcript.ready") == [
        {"session_id": session_id, "transcript_id": transcript["id"], "segment_count": 19}
    ]

    # --- audit trail: the expected actions, and no clinical text ---
    events = await _audit(client, headers)
    assert {e["action"] for e in events} == EXPECTED_AUDIT_ACTIONS
    clinical = _clinical_texts(state, final_note)
    _assert_no_clinical_text(
        [e["details"] for e in events], clinical, "an audit event's details"
    )
    _assert_no_clinical_text(
        [payload for _, payload in webhooks.events], clinical, "a webhook payload"
    )

    # --- usage, derived from the stored artifacts ---
    resp = await client.get(f"/v1/sessions/{session_id}/usage", headers=headers)
    assert resp.status_code == 200, resp.text
    usage = resp.json()
    assert usage["estimate"] is True and usage["currency"] == "USD"
    (asr_run,) = usage["transcription"]
    assert asr_run["profile_key"] == "fake/scripted-transcript"
    assert asr_run["audio_seconds"] == pytest.approx(WAV_SECONDS)
    assert (asr_run["priced"], asr_run["estimated_cost_usd"]) == (True, 0.0)
    (extraction_run,) = usage["extraction"]
    assert extraction_run["input_tokens"] == state["extraction"]["usage"]["input_tokens"]
    (note_run,) = usage["notes"]
    assert (note_run["artifact_id"], note_run["status"]) == (state["note"]["id"], "signed")
    assert usage["total"]["input_tokens"] == (
        extraction_run["input_tokens"] + note_run["input_tokens"]
    )
    assert usage["total"]["unpriced_runs"] == 0

    today = datetime.now(UTC).date()
    resp = await client.get(
        f"/v1/usage?from={today.isoformat()}&to={(today + timedelta(days=1)).isoformat()}",
        headers=headers,
    )
    summary = resp.json()
    assert summary["consultations"] == 1
    assert summary["features"] == {
        "transcription": 1,
        "extraction": 1,
        "extraction_failed": 0,
        "note_generated": 1,
        "note_signed": 1,
        "template_output": 0,
    }


# --- WebSocket streaming ------------------------------------------------------------------


async def test_streamed_session_runs_the_whole_pipeline_with_verifiable_provenance(
    db_session: AsyncSession,
    client: httpx.AsyncClient,
    ws_client: httpx.AsyncClient,
    scripted_catalog: ModelCatalog,
    webhooks: WebhookRecorder,
) -> None:
    tenant_id, headers = await _tenant(db_session, "e2e-stream")
    endpoint_id = await _register_webhook(client, headers)
    session_id = await _create_session(client, headers)
    one_second = b"\x00\x00" * 24000  # pcm16 @ 24 kHz
    chunks = 12  # two scripted turns end within 12 s; the rest flush at the end

    received: list[dict[str, Any]] = []
    async with aconnect_ws(
        f"ws://test/v1/sessions/{session_id}/stream", ws_client, headers=headers
    ) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 24000})
        started = await ws.receive_json()
        assert started["live_transcription"] is True
        assert "live_transcription_error" not in started

        async def run() -> None:
            acked = 0
            for seq in range(chunks):
                await ws.send_bytes(encode_chunk_frame(seq, one_second))
            while True:
                message = await ws.receive_json()
                received.append(message)
                if message.get("type") == "ack":
                    acked += 1
                    if acked == chunks:
                        await ws.send_json({"type": "end"})
                if message.get("type") == "state" and message.get("status") in (
                    "completed",
                    "failed",
                ):
                    return

        await asyncio.wait_for(run(), timeout=60)

    assert received[-1] == {"type": "state", "status": "completed"}
    finals = [m for m in received if m.get("type") == "transcript" and not m["partial"]]
    assert [m["segment"]["index"] for m in finals] == list(range(len(SEGMENTS)))
    assert any(m.get("type") == "transcript" and m["partial"] for m in received)

    # Task 2.10 on the realtime path: every stored chunk is gone, audited.
    for seq in range(chunks):
        assert not await audio_exists(chunk_key(tenant_id, session_id, seq))
    audit = {e["action"]: e for e in await _audit(client, headers)}
    assert audit["session.transcribed"]["details"] == {"provider": "fake-realtime"}
    assert audit["session.audio_discarded"]["details"] == {"deleted_count": chunks}

    await _dequeue(extraction_jobs.auto_job_id(session_id))
    state = await _verify_downstream(client, headers, session_id, expected_timing="audio_clock")
    segments = state["transcript"]["segments"]
    # Audio-clock timing: the first two turns ended inside the 12 s sent, at
    # their scripted times; the rest were packed into the end of the stream.
    assert [s["end_seconds"] for s in segments[:2]] == [
        SEGMENTS[0].end_seconds,
        SEGMENTS[1].end_seconds,
    ]
    assert segments[-1]["end_seconds"] == pytest.approx(float(chunks))

    final_note = await _edit_sign_addendum(client, headers, state["note"])

    deliveries = await _deliveries(client, headers, endpoint_id)
    assert [d["event_type"] for d in deliveries] == PIPELINE_EVENTS
    # transcript.ready / session.completed were queued for the worker (the
    # socket never waits on a tenant endpoint); the stages sent theirs.
    assert [d["status"] for d in deliveries[:2]] == ["pending", "pending"]
    events = await _audit(client, headers)
    assert {e["action"] for e in events} == EXPECTED_AUDIT_ACTIONS - {"session.audio_uploaded"}
    _assert_no_clinical_text(
        [e["details"] for e in events],
        _clinical_texts(state, final_note),
        "an audit event's details",
    )

    usage = (await client.get(f"/v1/sessions/{session_id}/usage", headers=headers)).json()
    (asr_run,) = usage["transcription"]
    assert asr_run["profile_key"] == "fake/scripted-transcript"
    assert asr_run["audio_seconds"] == pytest.approx(segments[-1]["end_seconds"])
