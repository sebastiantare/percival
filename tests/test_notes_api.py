"""Notes API (api/v1/notes.py) -- every scenario of specs/note-generation over
HTTP, plus versions, provenance, sign-off conflicts, addenda, exports,
tenant isolation (404, never 403) and scopes. Notes are produced by running
the real stages with the fake LLM backend."""

import json
import re
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from arq.connections import ArqRedis
from arq.constants import default_queue_name, job_key_prefix
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.v1 import notes as notes_api
from percival.app import create_app
from percival.compliance.audit import list_recent
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.llm.fake_provider import FakeCall, FakeLLMProvider
from percival.llm.registry import override_llm
from percival.notes import jobs as note_jobs
from percival.notes.jobs import generate_note
from percival.notes.service import list_session_notes
from percival.platform import webhook_jobs
from percival.platform.auth import issue_api_key
from percival.platform.queue import get_arq_pool
from percival.platform.webhook_models import WebhookDelivery
from tests.extraction_fakes import WebhookRecorder, make_session, make_tenant
from tests.notes_fakes import (
    NOTE_PROMPT_NAME,
    SOAP_PLAN,
    SOAP_SUBJETIVO,
    Consultation,
    gastro_draft,
    make_consultation,
    run_note,
    soap_draft,
)

PROFESSIONAL = "dr-rut-12345678-9"
NEW_PLAN = "Ibuprofeno 400 mg cada 8 horas por 5 días. Control en 2 semanas."


@pytest.fixture(autouse=True)
def _no_automatic_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "notes_auto_enabled", False)


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def pool() -> ArqRedis:
    return await get_arq_pool()


def _reply_for_lens(call: FakeCall) -> dict[str, Any]:
    return soap_draft() if call.variables["lens_name"] == "Nota SOAP" else gastro_draft()


@pytest.fixture
def fake_llm() -> Iterator[FakeLLMProvider]:
    fake = FakeLLMProvider().script(NOTE_PROMPT_NAME, _reply_for_lens)
    with override_llm(fake, "llm.notes"):
        yield fake


@pytest.fixture
def webhooks(monkeypatch: pytest.MonkeyPatch) -> WebhookRecorder:
    recorder = WebhookRecorder()
    monkeypatch.setattr(note_jobs, "_http_client", recorder.client)
    monkeypatch.setattr(webhook_jobs, "_http_client", recorder.client)
    return recorder


async def _pending_deliveries(tenant_id: str) -> list[WebhookDelivery]:
    async with get_session_factory()() as session:
        repo = await TenantScopedRepository.create(session, tenant_id, WebhookDelivery)
        return await repo.list(where=WebhookDelivery.status == "pending")


@dataclass
class Ctx:
    consultation: Consultation
    headers: dict[str, str]
    note_id: str = ""

    @property
    def tenant_id(self) -> str:
        return self.consultation.tenant_id

    @property
    def session_id(self) -> str:
        return self.consultation.session_id

    @property
    def note(self) -> str:
        return f"/v1/notes/{self.note_id}"


async def _setup(
    db: AsyncSession,
    pool: ArqRedis,
    name: str,
    *,
    scopes: list[str] | None = None,
    generate: bool = True,
) -> Ctx:
    tenant = await make_tenant(db, name)
    issued = await issue_api_key(
        db, tenant_id=tenant.id, scopes=scopes or ["sessions:read", "sessions:write"]
    )
    await db.commit()
    consultation = await make_consultation(db, pool, name, tenant_id=tenant.id)
    ctx = Ctx(consultation, {"Authorization": f"Bearer {issued.raw_key}"})
    if generate:
        await run_note(pool, consultation)
        async with get_session_factory()() as session:
            (note,) = await list_session_notes(
                session, tenant_id=ctx.tenant_id, session_id=ctx.session_id
            )
        ctx.note_id = note.id
    return ctx


async def _events(db: AsyncSession, tenant_id: str, action: str) -> list[Any]:
    return [e for e in await list_recent(db, tenant_id=tenant_id) if e.action == action]


async def _drop_job(pool: ArqRedis, job_id: str) -> None:
    await pool.delete(job_key_prefix + job_id)
    await pool.zrem(default_queue_name, job_id)


# --- lenses and generation requests -------------------------------------------------------


async def test_lenses_endpoint_lists_the_built_in_formats(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await make_tenant(db_session, "notes-api-lenses")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:read"])
    await db_session.commit()

    resp = await client.get(
        "/v1/note-lenses", headers={"Authorization": f"Bearer {issued.raw_key}"}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["default"] == "soap"
    assert [lens["key"] for lens in body["lenses"]] == [
        "soap",
        "gastroenterology",
        "surgical_postop",
        "emergency",
    ]
    assert [s["heading"] for s in body["lenses"][0]["sections"]] == [
        "Subjetivo",
        "Objetivo",
        "Análisis",
        "Plan",
    ]


async def test_requesting_a_note_queues_a_job_and_audits(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis
) -> None:
    ctx = await _setup(db_session, pool, "notes-api-request", generate=False)
    url = f"/v1/sessions/{ctx.session_id}/notes"

    resp = await client.post(url, json={"lens": "gastroenterology"}, headers=ctx.headers)
    default = await client.post(url, headers=ctx.headers)  # no body: the default lens

    assert resp.status_code == 202 and default.status_code == 202
    body = resp.json()
    try:
        assert body["status"] == "queued" and body["lens"] == "gastroenterology"
        assert body["extraction_id"] == ctx.consultation.extraction_id
        assert body["extraction_version"] == 1
        assert body["job_id"].startswith(f"note:{ctx.session_id}:request:")
        assert default.json()["lens"] == "soap"
        assert await pool.exists(job_key_prefix + body["job_id"]) == 1
    finally:
        await _drop_job(pool, body["job_id"])
        await _drop_job(pool, default.json()["job_id"])

    (event, _) = await _events(db_session, ctx.tenant_id, "note.requested")
    assert event.actor_id is not None and event.resource_id == ctx.session_id
    assert (event.details or {})["lens"] in {"soap", "gastroenterology"}


async def test_request_needs_a_completed_extraction_and_a_known_lens(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis
) -> None:
    ctx = await _setup(db_session, pool, "notes-api-request-409", generate=False)
    bare = await make_session(db_session, ctx.tenant_id)  # no transcript, no extraction
    await db_session.commit()

    no_extraction = await client.post(f"/v1/sessions/{bare.id}/notes", headers=ctx.headers)
    assert no_extraction.status_code == 409
    assert no_extraction.json()["error"]["code"] == "conflict"

    unknown = await client.post(
        f"/v1/sessions/{ctx.session_id}/notes", json={"lens": "cardiology"}, headers=ctx.headers
    )
    assert unknown.status_code == 422
    assert unknown.json()["error"]["code"] == "unknown_lens"
    assert "soap" in unknown.json()["error"]["details"]["available"]


async def _committed_actions(tenant_id: str) -> list[str]:
    """Audit actions as another connection sees them (committed only)."""
    async with get_session_factory()() as session:
        return [e.action for e in await list_recent(session, tenant_id=tenant_id)]


async def test_note_request_is_audited_before_its_job_is_queued(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WP4a item 9: the job used to be enqueued before the note.requested
    event was committed, so a failed commit left a queued job with no
    audit record."""
    ctx = await _setup(db_session, pool, "notes-api-request-order", generate=False)
    seen_at_enqueue: list[list[str]] = []

    async def recording_enqueue(tenant_id: str, session_id: str, **kwargs: Any) -> str:
        seen_at_enqueue.append(await _committed_actions(tenant_id))
        return str(kwargs["job_id"])

    monkeypatch.setattr(notes_api, "enqueue_note", recording_enqueue)

    resp = await client.post(f"/v1/sessions/{ctx.session_id}/notes", headers=ctx.headers)

    assert resp.status_code == 202
    assert "note.requested" in seen_at_enqueue[0]
    (event, *_) = await _events(db_session, ctx.tenant_id, "note.requested")
    assert (event.details or {})["job_id"] == resp.json()["job_id"]


async def test_note_request_with_the_queue_down_is_503_and_audited(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = await _setup(db_session, pool, "notes-api-request-queue-down", generate=False)

    async def broken_enqueue(*args: Any, **kwargs: Any) -> str:
        raise ConnectionError("redis is down (test)")

    monkeypatch.setattr(notes_api, "enqueue_note", broken_enqueue)

    resp = await client.post(f"/v1/sessions/{ctx.session_id}/notes", headers=ctx.headers)

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "service_unavailable"
    (requested,) = await _events(db_session, ctx.tenant_id, "note.requested")
    (failed,) = await _events(db_session, ctx.tenant_id, "note.enqueue_failed")
    assert (failed.details or {}) == {
        "job_id": (requested.details or {})["job_id"],
        "error": "ConnectionError",
    }


# --- reading a note ------------------------------------------------------------------------


async def test_generated_note_is_retrievable_with_title_sections_and_provenance(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    """Scenario: Note generated after session end -- retrievable via the API."""
    ctx = await _setup(db_session, pool, "notes-api-read")

    listing = (
        await client.get(f"/v1/sessions/{ctx.session_id}/notes", headers=ctx.headers)
    ).json()
    resp = await client.get(ctx.note, headers=ctx.headers)

    assert resp.status_code == 200
    body = resp.json()
    assert listing["notes"][0]["id"] == body["id"] == ctx.note_id
    assert "signed_by" not in listing["notes"][0]
    assert (body["title"], body["status"], body["lens"], body["version"]) == (
        "Cefalea tensional",
        "draft",
        "soap",
        1,
    )
    assert [s["heading"] for s in body["sections"]] == ["Subjetivo", "Objetivo", "Análisis", "Plan"]
    assert body["sections"][0]["content"] == SOAP_SUBJETIVO
    assert body["author"] == {"type": "ai", "change_kind": "generated"}
    assert body["provenance"]["prompt_name"] == NOTE_PROMPT_NAME
    assert body["usage"]["llm_attempts"] == 1
    assert body["addenda"] == [] and body["review_section_keys"] == []
    transcript = (
        await client.get(f"/v1/sessions/{ctx.session_id}/transcript", headers=ctx.headers)
    ).json()
    segment_ids = {s["id"] for s in transcript["segments"]}
    for section in body["sections"]:
        assert section["provenance_spans"] and set(section["provenance_spans"]) <= segment_ids


async def test_allergy_statement_provenance_returns_the_declaring_segment(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    """Scenario: Verify an allergy statement."""
    ctx = await _setup(db_session, pool, "notes-api-provenance")
    url = f"{ctx.note}/sections/subjetivo/provenance"

    allergy = await client.get(url, params={"fact": "allergies"}, headers=ctx.headers)

    assert allergy.status_code == 200
    body = allergy.json()
    assert [f["path"] for f in body["cited_facts"]] == [
        "allergies[0].substance",
        "allergies[0].reaction",
    ]
    (segment,) = body["segments"]
    assert segment["id"] == ctx.consultation.segment_ids[3]
    assert "penicilina" in segment["text"]

    whole = (await client.get(url, headers=ctx.headers)).json()
    assert [s["index"] for s in whole["segments"]] == [1, 3]
    assert whole["heading"] == "Subjetivo" and whole["authorship"] == "ai"

    missing = await client.get(f"{ctx.note}/sections/nope/provenance", headers=ctx.headers)
    assert missing.status_code == 404


async def test_regenerating_with_the_gastroenterology_lens_leaves_the_soap_note_unchanged(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    """Scenario: Regenerate with specialty lens."""
    ctx = await _setup(db_session, pool, "notes-api-lens")
    soap_before = (await client.get(ctx.note, headers=ctx.headers)).json()

    queued = await client.post(
        f"/v1/sessions/{ctx.session_id}/notes",
        json={"lens": "gastroenterology"},
        headers=ctx.headers,
    )
    assert queued.status_code == 202
    job = queued.json()
    try:
        # What the worker does with the queued job.
        await generate_note(
            {"job_try": 1, "max_tries": 3, "redis": pool, "job_id": job["job_id"]},
            ctx.tenant_id,
            ctx.session_id,
            job["extraction_id"],
            job["lens"],
            "request",
        )
    finally:
        await _drop_job(pool, job["job_id"])

    notes = (
        await client.get(f"/v1/sessions/{ctx.session_id}/notes", headers=ctx.headers)
    ).json()["notes"]
    assert [(n["lens"], n["trigger"]) for n in notes] == [
        ("soap", "request"),
        ("gastroenterology", "request"),
    ]
    gastro = (await client.get(f"/v1/notes/{notes[1]['id']}", headers=ctx.headers)).json()
    assert gastro["id"] != ctx.note_id
    assert gastro["extraction_id"] == soap_before["extraction_id"]
    assert [s["key"] for s in gastro["sections"]] == [
        "motivo_consulta",
        "anamnesis",
        "antecedentes",
        "examen_fisico",
        "impresion_diagnostica",
        "plan",
    ]
    assert gastro["sections"][3]["heading"] == "Examen físico"
    soap_after = (await client.get(ctx.note, headers=ctx.headers)).json()
    assert soap_after == soap_before


# --- editing ----------------------------------------------------------------------------------


async def test_editing_a_medication_line_creates_a_version_and_marks_the_section(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    """Scenario: Edit a medication line."""
    ctx = await _setup(db_session, pool, "notes-api-edit")

    resp = await client.patch(
        f"{ctx.note}/sections/plan",
        json={"content": NEW_PLAN, "professional_ref": PROFESSIONAL, "expected_version": 1},
        headers=ctx.headers,
    )

    assert resp.status_code == 200
    body = resp.json()
    assert (body["version"], body["current_version"]) == (2, 2)
    plan = body["sections"][3]
    assert (plan["content"], plan["authorship"]) == (NEW_PLAN, "human_edited")
    assert plan["provenance_spans"]  # what the AI draft was built from is kept
    assert [s["authorship"] for s in body["sections"][:3]] == ["ai", "ai", "ai"]
    assert body["author"] == {
        "type": "professional",
        "ref": PROFESSIONAL,
        "change_kind": "section_edited",
        "section_key": "plan",
    }

    first = (await client.get(ctx.note, params={"version": 1}, headers=ctx.headers)).json()
    assert first["version"] == 1 and first["current_version"] == 2
    assert (first["sections"][3]["content"], first["sections"][3]["authorship"]) == (
        SOAP_PLAN,
        "ai",
    )
    versions = (await client.get(f"{ctx.note}/versions", headers=ctx.headers)).json()
    assert [(v["version"], v["author"]["type"]) for v in versions["versions"]] == [
        (1, "ai"),
        (2, "professional"),
    ]
    assert versions["versions"][0]["provenance"]["prompt_name"] == NOTE_PROMPT_NAME
    assert versions["versions"][1]["provenance"] == {}

    (event,) = await _events(db_session, ctx.tenant_id, "note.section_edited")
    assert (event.details or {})["professional_ref"] == PROFESSIONAL
    assert "Ibuprofeno" not in json.dumps(event.details)


async def test_adding_a_section_marks_it_human_added(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    ctx = await _setup(db_session, pool, "notes-api-add")
    url = f"{ctx.note}/sections/antecedentes_sociales"

    no_heading = await client.patch(
        url, json={"content": "No fuma.", "professional_ref": PROFESSIONAL}, headers=ctx.headers
    )
    assert no_heading.status_code == 422

    added = await client.patch(
        url,
        json={"content": "No fuma.", "heading": "Antecedentes sociales",
              "professional_ref": PROFESSIONAL},
        headers=ctx.headers,
    )
    assert added.status_code == 200
    section = added.json()["sections"][-1]
    assert (section["key"], section["heading"], section["authorship"]) == (
        "antecedentes_sociales",
        "Antecedentes sociales",
        "human_added",
    )
    assert section["provenance_spans"] == [] and section["cited_facts"] == []
    assert added.json()["author"]["change_kind"] == "section_added"

    edited = await client.patch(
        url, json={"content": "No fuma. Bebe ocasionalmente.", "professional_ref": PROFESSIONAL},
        headers=ctx.headers,
    )
    assert edited.json()["sections"][-1]["authorship"] == "human_added"
    assert edited.json()["version"] == 3

    # Submitting the same text again writes no version.
    same = await client.patch(
        url, json={"content": "No fuma. Bebe ocasionalmente.", "professional_ref": PROFESSIONAL},
        headers=ctx.headers,
    )
    assert same.status_code == 200 and same.json()["version"] == 3

    bad_key = await client.patch(
        f"{ctx.note}/sections/Bad-Key", json={"content": "x", "professional_ref": PROFESSIONAL},
        headers=ctx.headers,
    )
    assert bad_key.status_code == 422


async def test_stale_expected_version_is_a_conflict(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    ctx = await _setup(db_session, pool, "notes-api-stale")

    edit = await client.patch(
        f"{ctx.note}/sections/plan",
        json={"content": NEW_PLAN, "professional_ref": PROFESSIONAL, "expected_version": 4},
        headers=ctx.headers,
    )
    sign = await client.post(
        f"{ctx.note}/sign",
        json={"professional_ref": PROFESSIONAL, "expected_version": 2},
        headers=ctx.headers,
    )

    for resp in (edit, sign):
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "note_version_conflict"
        assert resp.json()["error"]["details"] == {"current_version": 1}
    assert (await client.get(ctx.note, headers=ctx.headers)).json()["status"] == "draft"


# --- sign-off ---------------------------------------------------------------------------------


async def test_signing_freezes_the_note_and_records_signer_time_and_audit(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    webhooks: WebhookRecorder,
) -> None:
    """Scenario: Sign a note -- plus edit-after-sign refused (409) and audited."""
    ctx = await _setup(db_session, pool, "notes-api-sign")
    await webhooks.register(db_session, ctx.tenant_id)

    resp = await client.post(
        f"{ctx.note}/sign",
        json={"professional_ref": PROFESSIONAL, "expected_version": 1},
        headers=ctx.headers,
    )

    assert resp.status_code == 200
    body = resp.json()
    assert (body["status"], body["signed_by"], body["signed_version"]) == (
        "signed",
        PROFESSIONAL,
        1,
    )
    assert body["signed_at"]
    (signed,) = await _events(db_session, ctx.tenant_id, "note.signed")
    assert signed.resource_id == ctx.note_id and signed.actor_id is not None
    assert (signed.details or {})["professional_ref"] == PROFESSIONAL
    assert (signed.details or {})["version"] == 1
    # The webhook is not sent during the request (WP4a): it was committed
    # with the signature as a pending delivery and queued for the worker.
    assert webhooks.of_type("note.signed") == []
    (pending,) = await _pending_deliveries(ctx.tenant_id)
    assert pending.event_type == "note.signed"
    assert await webhook_jobs.deliver_webhooks({}, ctx.tenant_id, [pending.id]) == 1
    (hook,) = webhooks.of_type("note.signed")
    assert hook["note_id"] == ctx.note_id and hook["signed_by"] == PROFESSIONAL
    assert await _pending_deliveries(ctx.tenant_id) == []

    edit = await client.patch(
        f"{ctx.note}/sections/plan",
        json={"content": NEW_PLAN, "professional_ref": PROFESSIONAL},
        headers=ctx.headers,
    )
    again = await client.post(
        f"{ctx.note}/sign", json={"professional_ref": "dr-otro"}, headers=ctx.headers
    )
    for refused in (edit, again):
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "note_signed"

    rejected = await _events(db_session, ctx.tenant_id, "note.edit_rejected")
    assert sorted((e.details or {})["attempted"] for e in rejected) == ["section_edit", "sign"]
    assert all((e.details or {})["reason"] == "note_signed" for e in rejected)
    after = (await client.get(ctx.note, headers=ctx.headers)).json()
    assert (after["current_version"], after["signed_by"]) == (1, PROFESSIONAL)
    assert after["sections"][3]["content"] == SOAP_PLAN


async def test_post_signature_correction_is_an_addendum(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    """Scenario: Post-signature correction."""
    ctx = await _setup(db_session, pool, "notes-api-addendum")
    correction = "Se corrige: la alergia es a amoxicilina, no a penicilina."

    draft = await client.post(
        f"{ctx.note}/addenda",
        json={"content": correction, "professional_ref": PROFESSIONAL},
        headers=ctx.headers,
    )
    assert draft.status_code == 409 and draft.json()["error"]["code"] == "note_not_signed"

    await client.post(f"{ctx.note}/sign", json={"professional_ref": PROFESSIONAL},
                      headers=ctx.headers)
    resp = await client.post(
        f"{ctx.note}/addenda",
        json={"content": correction, "professional_ref": PROFESSIONAL},
        headers=ctx.headers,
    )

    assert resp.status_code == 201
    addendum = resp.json()
    assert (addendum["note_id"], addendum["sequence"], addendum["author_ref"]) == (
        ctx.note_id,
        1,
        PROFESSIONAL,
    )
    note = (await client.get(ctx.note, headers=ctx.headers)).json()
    assert [a["content"] for a in note["addenda"]] == [correction]
    assert note["current_version"] == 1 and note["sections"][0]["content"] == SOAP_SUBJETIVO
    text = (await client.get(ctx.note, params={"format": "text"}, headers=ctx.headers)).text
    assert "ADENDA 1 (" in text and correction in text
    (event,) = await _events(db_session, ctx.tenant_id, "note.addendum_added")
    assert (event.details or {})["sequence"] == 1
    assert "amoxicilina" not in json.dumps(event.details)


# --- export --------------------------------------------------------------------------------------


async def test_plain_text_export_is_clean(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    """Scenario: Plain-text export."""
    ctx = await _setup(db_session, pool, "notes-api-text")

    resp = await client.get(ctx.note, params={"format": "text"}, headers=ctx.headers)

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "text/plain; charset=utf-8"
    text = resp.text
    assert text.startswith("Cefalea tensional\n\nSUBJETIVO\n" + SOAP_SUBJETIVO + "\n\n")
    assert "OBJETIVO\nPresión arterial 128/84 mmHg." in text
    assert "ANÁLISIS\nCefalea tensional." in text and f"PLAN\n{SOAP_PLAN}\n" in text
    assert not re.search(r"[{}\[\]#*`\"]", text)
    assert not any(seg in text for seg in ctx.consultation.segment_ids)
    assert "needs_review" not in text and "allergies[0]" not in text

    markdown = await client.get(ctx.note, params={"format": "markdown"}, headers=ctx.headers)
    assert markdown.headers["content-type"] == "text/markdown; charset=utf-8"
    assert markdown.text.startswith("# Cefalea tensional\n\n## Subjetivo\n\n")

    bad = await client.get(ctx.note, params={"format": "pdf"}, headers=ctx.headers)
    assert bad.status_code == 422


async def test_an_earlier_version_renders_without_the_later_signature(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    ctx = await _setup(db_session, pool, "notes-api-text-versions")
    await client.patch(
        f"{ctx.note}/sections/plan",
        json={"content": NEW_PLAN, "professional_ref": PROFESSIONAL},
        headers=ctx.headers,
    )
    await client.post(f"{ctx.note}/sign", json={"professional_ref": PROFESSIONAL},
                      headers=ctx.headers)
    await client.post(
        f"{ctx.note}/addenda",
        json={"content": "Adenda de prueba.", "professional_ref": PROFESSIONAL},
        headers=ctx.headers,
    )

    signed = (await client.get(ctx.note, params={"format": "text"}, headers=ctx.headers)).text
    earlier = (
        await client.get(ctx.note, params={"format": "text", "version": 1}, headers=ctx.headers)
    ).text

    assert NEW_PLAN in signed and "Firmado por" in signed and "ADENDA 1" in signed
    assert SOAP_PLAN in earlier and "Firmado por" not in earlier and "ADENDA" not in earlier


# --- isolation, scopes, missing resources ------------------------------------------------------


async def test_other_tenants_notes_are_404_not_403(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    owner = await _setup(db_session, pool, "notes-api-owner")
    intruder = await _setup(db_session, pool, "notes-api-intruder", generate=False)
    edit = {"content": "x", "professional_ref": "intruso", "heading": "X"}

    for method, path, body in (
        ("GET", owner.note, None),
        ("GET", f"{owner.note}?version=1", None),
        ("GET", f"{owner.note}?format=text", None),
        ("GET", f"{owner.note}/versions", None),
        ("GET", f"{owner.note}/sections/subjetivo/provenance", None),
        ("PATCH", f"{owner.note}/sections/plan", edit),
        ("POST", f"{owner.note}/sign", {"professional_ref": "intruso"}),
        ("POST", f"{owner.note}/addenda", {"content": "x", "professional_ref": "intruso"}),
        ("GET", f"/v1/sessions/{owner.session_id}/notes", None),
        ("POST", f"/v1/sessions/{owner.session_id}/notes", {"lens": "soap"}),
    ):
        resp = await client.request(method, path, json=body, headers=intruder.headers)
        assert resp.status_code == 404, (method, path)
        assert resp.json()["error"]["code"] == "not_found"

    untouched = (await client.get(owner.note, headers=owner.headers)).json()
    assert (untouched["status"], untouched["current_version"]) == ("draft", 1)


async def test_scopes_are_enforced(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    read_only = await _setup(db_session, pool, "notes-api-readonly", scopes=["sessions:read"])
    no_sessions = await _setup(db_session, pool, "notes-api-noscope", scopes=["audit:read"])

    assert (await client.get(read_only.note, headers=read_only.headers)).status_code == 200
    for method, path, body in (
        ("PATCH", f"{read_only.note}/sections/plan",
         {"content": "x", "professional_ref": PROFESSIONAL}),
        ("POST", f"{read_only.note}/sign", {"professional_ref": PROFESSIONAL}),
        ("POST", f"{read_only.note}/addenda", {"content": "x", "professional_ref": PROFESSIONAL}),
        ("POST", f"/v1/sessions/{read_only.session_id}/notes", {"lens": "soap"}),
    ):
        resp = await client.request(method, path, json=body, headers=read_only.headers)
        assert resp.status_code == 403, (method, path)
    assert (await client.get(no_sessions.note, headers=no_sessions.headers)).status_code == 403
    lenses = await client.get("/v1/note-lenses", headers=no_sessions.headers)
    assert lenses.status_code == 403


async def test_missing_note_or_version(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    ctx = await _setup(db_session, pool, "notes-api-missing")

    assert (await client.get("/v1/notes/01JNOSUCHNOTE0000000000000", headers=ctx.headers)
            ).status_code == 404
    assert (await client.get(ctx.note, params={"version": 9}, headers=ctx.headers)
            ).status_code == 404
    assert (await client.get(ctx.note, params={"version": 0}, headers=ctx.headers)
            ).status_code == 422
    sign_without_ref = await client.post(f"{ctx.note}/sign", json={}, headers=ctx.headers)
    assert sign_without_ref.status_code == 422
