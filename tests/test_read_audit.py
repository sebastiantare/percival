"""WP6 item 5: every read of clinical content writes one audit event
(specs/compliance-security: Immutable audit log -- "resource access to
PHI"; scenario "Who saw this transcript"). The event carries ids, the API
key that read and the resource type -- never content. List endpoints
return metadata only (no clinical text) and write none, so a listing never
writes one event per row.

Reads covered: the session transcript, its extraction, a note (JSON and
rendered), a note section's provenance, an output and an output's
provenance."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from arq.connections import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.compliance.audit import list_recent
from percival.config import get_settings
from percival.db.session import get_session_factory
from percival.platform.auth import issue_api_key
from percival.platform.queue import get_arq_pool
from tests.extraction_fakes import make_tenant
from tests.templates_fakes import make_soap_note, make_synthetic_consultation

READ_ACTIONS = {"transcript.read", "extraction.read", "note.read", "output.read"}
ALLOWED_DETAIL_KEYS = {"session_id", "version", "format", "view", "section"}
# Phrases of the synthetic consultation that must never reach the audit log.
CLINICAL_PHRASES = ("guata", "penicilina", "omeprazol", "Gastritis", "gastritis")

BOUND_TEMPLATE = {
    "name": "lectura-signos",
    "schema": {
        "type": "object",
        "properties": {
            "presion": {
                "type": "string",
                "description": "Presión arterial.",
                "x-percival-source": "vital_signs.blood_pressure[0]",
            },
        },
    },
}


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


async def _reads(tenant_id: str) -> list[Any]:
    async with get_session_factory()() as db:
        events = await list_recent(db, tenant_id=tenant_id, limit=1000)
    return [e for e in reversed(events) if e.action in READ_ACTIONS]


async def test_each_read_of_clinical_content_writes_one_event_with_ids_only(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis
) -> None:
    tenant = await make_tenant(db_session, "read-audit")
    issued = await issue_api_key(
        db_session,
        tenant_id=tenant.id,
        scopes=["sessions:read", "sessions:write", "templates:write"],
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    consultation = await make_synthetic_consultation(
        db_session, pool, "read-audit", tenant_id=tenant.id
    )
    await make_soap_note(pool, consultation)
    session_id = consultation.session_id
    assert (await client.post("/v1/templates", json=BOUND_TEMPLATE, headers=headers)).is_success
    created = await client.post(
        f"/v1/sessions/{session_id}/outputs", json={"template": "lectura-signos"}, headers=headers
    )
    assert created.status_code == 201, created.text
    output_id = created.json()["id"]
    notes = (await client.get(f"/v1/sessions/{session_id}/notes", headers=headers)).json()
    note_id = notes["notes"][0]["id"]
    assert await _reads(tenant.id) == []  # generating and listing are not reads

    transcript = await client.get(f"/v1/sessions/{session_id}/transcript", headers=headers)
    extraction = await client.get(f"/v1/sessions/{session_id}/extraction", headers=headers)
    note = await client.get(f"/v1/notes/{note_id}", headers=headers)
    note_text = await client.get(f"/v1/notes/{note_id}?format=markdown", headers=headers)
    section = await client.get(
        f"/v1/notes/{note_id}/sections/subjetivo/provenance", headers=headers
    )
    output = await client.get(f"/v1/outputs/{output_id}", headers=headers)
    output_provenance = await client.get(f"/v1/outputs/{output_id}/provenance", headers=headers)
    for resp in (transcript, extraction, note, note_text, section, output, output_provenance):
        assert resp.status_code == 200, resp.text

    events = await _reads(tenant.id)
    assert [(e.action, e.resource_type, e.resource_id) for e in events] == [
        ("transcript.read", "transcript", transcript.json()["id"]),
        ("extraction.read", "extraction", extraction.json()["id"]),
        ("note.read", "note", note_id),
        ("note.read", "note", note_id),
        ("note.read", "note", note_id),
        ("output.read", "output", output_id),
        ("output.read", "output", output_id),
    ]
    for event in events:
        assert event.actor_type == "api_key"
        assert event.actor_id == issued.api_key.id
        details = event.details or {}
        assert details["session_id"] == session_id
        assert set(details) <= ALLOWED_DETAIL_KEYS
    blob = json.dumps([e.details for e in events], ensure_ascii=False)
    for phrase in CLINICAL_PHRASES:
        assert phrase not in blob


async def test_list_endpoints_and_failed_reads_write_no_read_event(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis
) -> None:
    tenant = await make_tenant(db_session, "read-audit-lists")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:read"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    consultation = await make_synthetic_consultation(
        db_session, pool, "read-audit-lists", tenant_id=tenant.id
    )
    session_id = consultation.session_id

    for url in (
        f"/v1/sessions/{session_id}/notes",
        f"/v1/sessions/{session_id}/outputs",
        f"/v1/sessions/{session_id}/extraction/versions",
    ):
        assert (await client.get(url, headers=headers)).status_code == 200
    missing = await client.get("/v1/outputs/01JZZZZZZZZZZZZZZZZZZZZZZZ", headers=headers)

    assert missing.status_code == 404
    assert await _reads(tenant.id) == []
