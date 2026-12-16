"""WP6 item 4: a template output's document comes back with its keys in the
order of the template's JSON Schema `properties` (nested objects and list
items too) -- on GET /v1/outputs/{id}, on the inline 201 of
POST /v1/sessions/{id}/outputs and on dry-run of a stored version. Before,
a stored version's schema was parsed through a sort_keys cache key, so the
document came back alphabetical. An output stored in the old (alphabetical)
order is reordered when read, from the stored template version."""

import copy
import dataclasses
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from arq.connections import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.config import get_settings
from percival.db.base import new_ulid
from percival.llm.fake_provider import FakeLLMProvider
from percival.llm.registry import override_llm
from percival.platform.auth import issue_api_key
from percival.platform.queue import get_arq_pool
from percival.templates import service as template_service
from percival.templates.generation import generate, load_inputs, resolve_template
from percival.templates.jobs import store_output
from percival.templates.spec import parse_template_schema
from tests.extraction_fakes import make_tenant
from tests.templates_fakes import (
    MAP_PROMPT_NAME,
    make_synthetic_consultation,
    onboarding_answers,
    onboarding_request,
)

SCOPES = ["sessions:read", "sessions:write", "templates:write"]

# Properties deliberately not in alphabetical order, at every level.
BOUND_TEMPLATE = {
    "name": "orden-signos",
    "schema": {
        "type": "object",
        "properties": {
            "temperatura": {
                "type": ["number", "null"],
                "description": "Temperatura.",
                "x-percival-source": "vital_signs.temperature[0]",
            },
            "presion": {
                "type": "string",
                "description": "Presión arterial.",
                "x-percival-source": "vital_signs.blood_pressure[0]",
            },
            "medicamentos": {
                "type": "array",
                "description": "Medicamentos indicados.",
                "x-percival-source": "plan.prescribed_medications",
                "items": {
                    "type": "object",
                    "properties": {
                        "nombre": {
                            "type": "string",
                            "description": "Nombre.",
                            "x-percival-source": "name",
                        },
                        "dosis": {
                            "type": ["string", "null"],
                            "description": "Dosis.",
                            "x-percival-source": "dose",
                        },
                    },
                },
            },
            "alergias": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Alergias.",
                "x-percival-source": "allergies[].substance",
            },
        },
    },
}


def assert_schema_order(document: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Every object's keys follow its schema's `properties` order."""
    if isinstance(document, dict):
        properties = list(schema.get("properties", {}))
        expected = [k for k in properties if k in document]
        assert list(document) == expected, f"{path}: {list(document)} != {expected}"
        for key, value in document.items():
            assert_schema_order(value, schema["properties"][key], f"{path}.{key}")
    elif isinstance(document, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(document):
            assert_schema_order(item, schema["items"], f"{path}[{index}]")


def alphabetical(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: alphabetical(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [alphabetical(v) for v in value]
    return value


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


@pytest.fixture
def mapper() -> Iterator[FakeLLMProvider]:
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, onboarding_answers())
    with override_llm(fake, "llm.templates"):
        yield fake


async def _ctx(db: AsyncSession, pool: ArqRedis, name: str) -> tuple[str, str, dict[str, str]]:
    tenant = await make_tenant(db, name)
    issued = await issue_api_key(db, tenant_id=tenant.id, scopes=SCOPES)
    await db.commit()
    consultation = await make_synthetic_consultation(db, pool, name, tenant_id=tenant.id)
    return tenant.id, consultation.session_id, {"Authorization": f"Bearer {issued.raw_key}"}


async def test_inline_output_and_its_read_follow_the_schema_order(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis
) -> None:
    _, session_id, headers = await _ctx(db_session, pool, "order-inline")
    resp = await client.post("/v1/templates", json=BOUND_TEMPLATE, headers=headers)
    assert resp.status_code == 201, resp.text

    created = await client.post(
        f"/v1/sessions/{session_id}/outputs", json={"template": "orden-signos"}, headers=headers
    )
    assert created.status_code == 201, created.text
    read = await client.get(f"/v1/outputs/{created.json()['id']}", headers=headers)

    schema = BOUND_TEMPLATE["schema"]
    for document in (created.json()["document"], read.json()["document"]):
        assert list(document) == ["temperatura", "presion", "medicamentos", "alergias"]
        assert document["medicamentos"], "the synthetic consultation prescribes medication"
        assert_schema_order(document, schema)


async def test_dry_run_of_a_stored_version_follows_the_schema_order(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, mapper: FakeLLMProvider
) -> None:
    _, _, headers = await _ctx(db_session, pool, "order-dry-run")
    resp = await client.post("/v1/templates", json=onboarding_request(), headers=headers)
    assert resp.status_code == 201, resp.text

    dry = await client.post(
        "/v1/templates/dry-run",
        json={"template": "informe-consulta-ambulatoria"},
        headers=headers,
    )

    assert dry.status_code == 200, dry.text
    assert_schema_order(dry.json()["document"], onboarding_request()["schema"])


async def test_an_output_stored_alphabetically_is_read_back_in_schema_order(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, mapper: FakeLLMProvider
) -> None:
    """A row written before the fix (keys alphabetical) is reordered on
    read from the template version it was produced with."""
    tenant_id, session_id, headers = await _ctx(db_session, pool, "order-legacy")
    resp = await client.post("/v1/templates", json=onboarding_request(), headers=headers)
    assert resp.status_code == 201, resp.text
    resolved = await resolve_template(
        db_session, tenant_id=tenant_id, name="informe-consulta-ambulatoria", version=None
    )
    inputs = await load_inputs(
        db_session,
        tenant_id=tenant_id,
        session_id=session_id,
        consultation_time=datetime.now(UTC),
        resolved=resolved,
    )
    with override_llm(mapper, "llm.templates"):
        outcome = await generate(
            resolved,
            clinical=inputs.clinical,
            consultation_time=inputs.consultation_time,
            note=inputs.note,
            llm=mapper,
        )
    legacy = dataclasses.replace(outcome, document=alphabetical(outcome.document))
    row = await store_output(
        db_session,
        tenant_id=tenant_id,
        output_id=new_ulid(),
        session_id=session_id,
        resolved=resolved,
        extraction=inputs.extraction,
        note_id=None,
        note_version=None,
        mode="queued",
        job_id=f"legacy:{new_ulid()}",
        outcome=legacy,
        actor_id=None,
    )
    await db_session.commit()
    assert list(row.document) == sorted(row.document)

    read = await client.get(f"/v1/outputs/{row.id}", headers=headers)

    assert read.status_code == 200, read.text
    document = read.json()["document"]
    assert_schema_order(document, onboarding_request()["schema"])
    assert document == outcome.document


def test_order_document_handles_nesting_list_items_and_unknown_keys() -> None:
    spec = parse_template_schema(copy.deepcopy(BOUND_TEMPLATE["schema"]))
    shuffled = {
        "zzz_extra": 1,
        "alergias": ["penicilina"],
        "medicamentos": [{"dosis": "20 mg", "nombre": "omeprazol"}, "not-an-object"],
        "presion": "120/80",
        "temperatura": None,
    }

    ordered = template_service.order_document(spec, shuffled)

    assert list(ordered) == ["temperatura", "presion", "medicamentos", "alergias", "zzz_extra"]
    assert list(ordered["medicamentos"][0]) == ["nombre", "dosis"]
    assert ordered["medicamentos"][1] == "not-an-object"
    assert ordered == shuffled
