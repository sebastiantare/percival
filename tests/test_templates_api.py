"""Templates and outputs over HTTP (api/v1/templates.py, api/v1/outputs.py) and
the output stage (templates/jobs.py) -- every scenario of
specs/output-templates, plus versions, immutability (database triggers),
the failure path, webhooks, usage, scopes and tenant isolation (404, never
403). Consultations are the bundled synthetic consultation run through the
real extraction (and note) stage with scripted fakes; the mapper is the
fake LLM."""

import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from arq.connections import ArqRedis
from arq.constants import default_queue_name, job_key_prefix
from jsonschema import Draft202012Validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from percival.aimodels import LLMProfile
from percival.api.v1 import templates as templates_api
from percival.app import create_app
from percival.compliance.audit import list_recent
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.fakes.consultation import FULL_TEXT
from percival.llm.base import LLMRefusalError, LLMUsage
from percival.llm.fake_provider import FakeLLMProvider, FakeRefusal
from percival.llm.registry import override_llm
from percival.platform import webhook_jobs
from percival.platform.auth import issue_api_key
from percival.platform.queue import get_arq_pool
from percival.templates import jobs as output_jobs
from percival.templates.models import OutputTemplate, TemplateOutput
from tests.extraction_fakes import WebhookRecorder, make_tenant
from tests.notes_fakes import Consultation
from tests.templates_fakes import (
    MAP_PROMPT_NAME,
    make_soap_note,
    make_synthetic_consultation,
    onboarding_answers,
    onboarding_request,
    purge_output_dead_letters,
    run_output_job,
)

ALL_SCOPES = ["sessions:read", "sessions:write", "templates:write", "usage:read", "audit:read"]
PRICED_PROFILE = LLMProfile(
    key="fake/priced",
    provider="fake",
    model="fake-priced",
    structured_output="json_schema",
    sampling_params=False,
    thinking="none",
    max_output_tokens=16000,
    price_in_per_mtok_usd=3.0,
    price_out_per_mtok_usd=15.0,
)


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
    fake = FakeLLMProvider(
        profile=PRICED_PROFILE, usage=LLMUsage(input_tokens=1200, output_tokens=300)
    ).script(MAP_PROMPT_NAME, onboarding_answers())
    with override_llm(fake, "llm.templates"):
        yield fake


@pytest.fixture
def webhooks(monkeypatch: pytest.MonkeyPatch) -> WebhookRecorder:
    recorder = WebhookRecorder()
    monkeypatch.setattr(output_jobs, "_http_client", recorder.client)
    monkeypatch.setattr(webhook_jobs, "_http_client", recorder.client)
    return recorder


@dataclass
class Ctx:
    tenant_id: str
    headers: dict[str, str]
    consultation: Consultation | None = None

    @property
    def session_id(self) -> str:
        assert self.consultation is not None
        return self.consultation.session_id


async def _tenant(db: AsyncSession, name: str, scopes: list[str] | None = None) -> Ctx:
    tenant = await make_tenant(db, name)
    issued = await issue_api_key(db, tenant_id=tenant.id, scopes=scopes or ALL_SCOPES)
    await db.commit()
    return Ctx(tenant.id, {"Authorization": f"Bearer {issued.raw_key}"})


async def _with_consultation(db: AsyncSession, pool: ArqRedis, name: str) -> Ctx:
    ctx = await _tenant(db, name)
    ctx.consultation = await make_synthetic_consultation(db, pool, name, tenant_id=ctx.tenant_id)
    return ctx


async def _register(client: httpx.AsyncClient, ctx: Ctx, body: dict[str, Any] | None = None) -> Any:
    resp = await client.post(
        "/v1/templates", json=body or onboarding_request(), headers=ctx.headers
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def _drop_job(pool: ArqRedis, job_id: str) -> None:
    await pool.delete(job_key_prefix + job_id)
    await pool.zrem(default_queue_name, job_id)


async def _queued_output(
    client: httpx.AsyncClient, pool: ArqRedis, ctx: Ctx, template: str, **extra: Any
) -> dict[str, Any]:
    """Requests an output that needs the mapper, then runs its job here."""
    resp = await client.post(
        f"/v1/sessions/{ctx.session_id}/outputs",
        json={"template": template, **extra},
        headers=ctx.headers,
    )
    assert resp.status_code == 202, resp.text
    queued = resp.json()
    assert await pool.exists(job_key_prefix + queued["job_id"]) == 1
    await _drop_job(pool, queued["job_id"])
    async with get_session_factory()() as db:
        row = await TenantScopedRepository.create(db, ctx.tenant_id, OutputTemplate)
        templates = await row.list(where=OutputTemplate.name == template)
        template_id = next(t.id for t in templates if t.version == queued["template_version"])
    await run_output_job(
        pool,
        tenant_id=ctx.tenant_id,
        session_id=ctx.session_id,
        output_id=queued["output_id"],
        template_name=template,
        template_id=template_id,
        extraction_id=queued["extraction_id"],
    )
    return dict(queued)


async def _events(db: AsyncSession, tenant_id: str, action: str) -> list[Any]:
    return [e for e in await list_recent(db, tenant_id=tenant_id) if e.action == action]


# --- registration -------------------------------------------------------------------------


async def test_registering_an_in_house_format_stores_a_usable_version(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """Scenario: Register an in-house clinic report format."""
    ctx = await _tenant(db_session, "tpl-register")

    resp = await client.post("/v1/templates", json=onboarding_request(), headers=ctx.headers)

    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "informe-consulta-ambulatoria" and body["version"] == 1
    assert body["created"] is True and body["warnings"] == []
    assert (body["field_count"], body["bound_field_count"], body["model_field_count"]) == (13, 7, 6)

    listing = (await client.get("/v1/templates", headers=ctx.headers)).json()["templates"]
    assert [(t["name"], t["builtin"]) for t in listing] == [
        ("soap-json", True),
        ("note-text", True),
        ("full-extraction", True),
        ("informe-consulta-ambulatoria", False),
    ]
    one = (
        await client.get("/v1/templates/informe-consulta-ambulatoria", headers=ctx.headers)
    ).json()
    assert one["version"] == 1 and one["used"] is False and one["output_count"] == 0
    assert one["schema"] == onboarding_request()["schema"]  # stored exactly as registered
    fields = {f["path"]: f for f in one["fields"]}
    assert fields["alergias"]["filled_by"] == "binding"
    assert fields["anamnesis"]["filled_by"] == "model"
    assert fields["indicaciones[].dosis"]["filled_by"] == "item"
    (event,) = await _events(db_session, ctx.tenant_id, "template.registered")
    assert (event.details or {})["version"] == 1
    assert "Anamnesis" not in json.dumps(event.details)  # no tenant descriptions in audit


async def test_undescribed_field_is_rejected_naming_the_field(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """Scenario: Undescribed field rejected."""
    ctx = await _tenant(db_session, "tpl-undescribed")
    body = onboarding_request()
    del body["schema"]["properties"]["examen_fisico"]["properties"]["hallazgos"]["description"]

    resp = await client.post("/v1/templates", json=body, headers=ctx.headers)

    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "template_invalid"
    assert "examen_fisico.hallazgos" in error["message"]
    assert error["details"]["problems"][0]["path"] == "examen_fisico.hallazgos"
    missing = await client.get("/v1/templates/informe-consulta-ambulatoria", headers=ctx.headers)
    assert missing.status_code == 404


async def test_unsupported_construct_is_rejected_naming_it(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    ctx = await _tenant(db_session, "tpl-unsupported")
    body = onboarding_request()
    body["schema"]["properties"]["anamnesis"] = {
        "description": "Anamnesis.",
        "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
    }

    resp = await client.post("/v1/templates", json=body, headers=ctx.headers)

    assert resp.status_code == 422
    (problem,) = resp.json()["error"]["details"]["problems"]
    assert problem["path"] == "anamnesis" and problem["code"] == "unsupported_union"
    assert "oneOf" in problem["message"]


async def test_registration_warns_about_a_required_field_with_no_empty_value(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    ctx = await _tenant(db_session, "tpl-warning")
    body = onboarding_request()
    body["schema"]["properties"]["proximo_control"] = {
        "type": "string",
        "enum": ["1_semana", "1_mes"],
        "description": "Plazo del próximo control.",
    }

    resp = await client.post("/v1/templates", json=body, headers=ctx.headers)

    assert resp.status_code == 201
    assert [(w["path"], w["code"]) for w in resp.json()["warnings"]] == [
        ("proximo_control", "no_empty_value")
    ]


async def test_identical_content_returns_the_same_version_and_builtin_names_are_reserved(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    ctx = await _tenant(db_session, "tpl-idempotent")
    await _register(client, ctx)

    again = await client.post("/v1/templates", json=onboarding_request(), headers=ctx.headers)
    reserved = await client.post(
        "/v1/templates", json={**onboarding_request(), "name": "soap-json"}, headers=ctx.headers
    )

    assert again.status_code == 200 and again.json()["created"] is False
    assert again.json()["version"] == 1
    assert reserved.status_code == 409
    assert reserved.json()["error"]["code"] == "template_name_reserved"


# --- built-ins ----------------------------------------------------------------------------


async def test_zero_setup_soap_json_and_the_other_builtins(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, webhooks: WebhookRecorder
) -> None:
    """Scenario: Zero-setup integration (built-in soap-json, no registration)."""
    ctx = await _with_consultation(db_session, pool, "tpl-builtins")
    await webhooks.register(db_session, ctx.tenant_id)
    assert ctx.consultation is not None
    await make_soap_note(pool, ctx.consultation)
    url = f"/v1/sessions/{ctx.session_id}/outputs"

    soap = await client.post(url, json={"template": "soap-json"}, headers=ctx.headers)
    note_text = await client.post(url, json={"template": "note-text"}, headers=ctx.headers)
    full = await client.post(url, json={"template": "full-extraction"}, headers=ctx.headers)

    assert soap.status_code == 201, soap.text
    body = soap.json()
    assert body["builtin"] is True and body["mode"] == "inline"
    assert body["template"] == "soap-json" and body["template_version"] == 1
    assert set(body["document"]) == {
        "title",
        "note_status",
        "subjetivo",
        "objetivo",
        "analisis",
        "plan",
    }
    assert "penicilina" in body["document"]["subjetivo"]
    assert body["note_id"] is not None and body["note_version"] == 1
    assert body["usage"]["llm_calls"] == 0 and "model" not in body["provenance"]
    assert note_text.status_code == 201
    assert note_text.json()["document"]["text"].startswith(body["document"]["title"])
    assert full.status_code == 201
    assert full.json()["document"]["chief_complaint"]["value"] == "dolor de guata"
    assert "note_id" not in full.json()  # null fields are left out of responses
    # Provenance of a SOAP section resolves to this session's segments.
    prov = (
        await client.get(f"/v1/outputs/{body['id']}/provenance?field=objetivo", headers=ctx.headers)
    ).json()
    assert prov["segments"] and {s["id"] for s in prov["segments"]} <= set(
        ctx.consultation.segment_ids
    )
    assert any("128/82" in s["text"] for s in prov["segments"])
    assert len(webhooks.of_type("output.ready")) == 0  # request path: queued for the worker
    deliveries = await _pending_ready_deliveries(ctx.tenant_id)
    assert len(deliveries) == 3


async def _pending_ready_deliveries(tenant_id: str) -> list[Any]:
    from percival.platform.webhook_models import WebhookDelivery

    async with get_session_factory()() as session:
        repo = await TenantScopedRepository.create(session, tenant_id, WebhookDelivery)
        return await repo.list(where=WebhookDelivery.event_type == "output.ready")


async def test_note_builtins_need_a_note_and_outputs_need_an_extraction(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis
) -> None:
    ctx = await _with_consultation(db_session, pool, "tpl-no-note")

    resp = await client.post(
        f"/v1/sessions/{ctx.session_id}/outputs",
        json={"template": "soap-json"},
        headers=ctx.headers,
    )
    unknown = await client.post(
        f"/v1/sessions/{ctx.session_id}/outputs", json={"template": "nope"}, headers=ctx.headers
    )
    bad_version = await client.post(
        f"/v1/sessions/{ctx.session_id}/outputs",
        json={"template": "full-extraction", "version": 2},
        headers=ctx.headers,
    )

    assert resp.status_code == 409 and resp.json()["error"]["code"] == "template_input_missing"
    assert unknown.status_code == 422 and unknown.json()["error"]["code"] == "unknown_template"
    assert bad_version.status_code == 422


# --- generation with the mapper -----------------------------------------------------------


async def test_fill_client_format_end_to_end(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    mapper: FakeLLMProvider,
    webhooks: WebhookRecorder,
) -> None:
    """Scenarios: Fill client format; Missing data surfaced honestly. The
    onboarding proof (task 4.7): the in-house format, run end to end."""
    ctx = await _with_consultation(db_session, pool, "tpl-fill")
    await webhooks.register(db_session, ctx.tenant_id)
    await _register(client, ctx)

    queued = await _queued_output(client, pool, ctx, "informe-consulta-ambulatoria")

    output = (await client.get(f"/v1/outputs/{queued['output_id']}", headers=ctx.headers)).json()
    schema = onboarding_request()["schema"]
    Draft202012Validator(schema).validate(output["document"])
    document = output["document"]
    assert document["motivo_consulta"] == "dolor de guata"
    assert document["diagnostico"]["principal"] == "Gastritis aguda"
    assert document["indicaciones"][0]["medicamento"] == "omeprazol"
    assert document["antecedentes_familiares_diabetes"] is None
    unmapped = {u["path"]: u["reason"] for u in output["unmapped_fields"]}
    assert unmapped == {
        "diagnostico.otros": "low_confidence",
        "antecedentes_familiares_diabetes": "not_mentioned",
    }
    assert output["mode"] == "queued" and output["template_version"] == 1
    assert output["provenance"]["prompt_name"] == "templates.map_fields"
    assert output["provenance"]["profile_key"] == "fake/priced"
    assert output["usage"] == {
        "input_tokens": 1200,
        "output_tokens": 300,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cost_usd": pytest.approx(0.0081),
        "latency_seconds": output["usage"]["latency_seconds"],
        "llm_attempts": 1,
        "llm_calls": 1,
    }
    assert "anamnesis" in output["review_fields"]
    (ready,) = webhooks.of_type("output.ready")
    assert ready["output_id"] == queued["output_id"] and ready["unmapped_field_count"] == 2
    listing = (
        await client.get(f"/v1/sessions/{ctx.session_id}/outputs", headers=ctx.headers)
    ).json()
    assert [o["id"] for o in listing["outputs"]] == [queued["output_id"]]
    # No clinical text in the audit trail or the webhook.
    blobs = json.dumps(
        [e.details for e in await list_recent(db_session, tenant_id=ctx.tenant_id)] + [ready],
        ensure_ascii=False,
    )
    for phrase in ("penicilina", "omeprazol", "guata", "Gastritis"):
        assert phrase not in blobs
    assert await _events(db_session, ctx.tenant_id, "output.requested")
    (generated,) = await _events(db_session, ctx.tenant_id, "output.generated")
    assert (generated.details or {})["unmapped_field_count"] == 2


async def test_per_field_provenance_returns_the_supporting_segments(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, mapper: FakeLLMProvider
) -> None:
    """Scenario: Auditor checks a field."""
    ctx = await _with_consultation(db_session, pool, "tpl-provenance")
    await _register(client, ctx)
    queued = await _queued_output(client, pool, ctx, "informe-consulta-ambulatoria")
    url = f"/v1/outputs/{queued['output_id']}/provenance"

    allergies = (await client.get(f"{url}?field=alergias", headers=ctx.headers)).json()
    diagnosis = (await client.get(f"{url}?field=diagnostico", headers=ctx.headers)).json()
    empty = (
        await client.get(f"{url}?field=antecedentes_familiares_diabetes", headers=ctx.headers)
    ).json()
    unknown = await client.get(f"{url}?field=no_existe", headers=ctx.headers)
    everything = (await client.get(url, headers=ctx.headers)).json()

    (field,) = allergies["fields"]
    assert field["cited_facts"][0]["path"] == "allergies[0].substance"
    assert [s["text"] for s in allergies["segments"]] == ["Sí, a la penicilina, me salen ronchas."]
    assert [f["path"] for f in diagnosis["fields"]] == ["diagnostico.principal"]
    assert diagnosis["unmapped_fields"][0]["path"] == "diagnostico.otros"
    assert any("gastritis aguda" in s["text"] for s in diagnosis["segments"])
    assert empty["fields"] == [] and empty["segments"] == []
    assert empty["unmapped_fields"][0]["reason"] == "not_mentioned"
    assert unknown.status_code == 404
    segment_ids = set((ctx.consultation or Consultation("", "", [], "")).segment_ids)
    assert {s["id"] for s in everything["segments"]} <= segment_ids


async def test_versions_are_immutable_and_outputs_keep_their_version(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    mapper: FakeLLMProvider,
) -> None:
    """Scenario: Version immutability."""
    ctx = await _with_consultation(db_session, pool, "tpl-versions")
    await _register(client, ctx)
    first = await _queued_output(client, pool, ctx, "informe-consulta-ambulatoria")

    edited = onboarding_request()
    edited["schema"]["properties"]["anamnesis"]["description"] = "Anamnesis próxima, breve."
    second = await _register(client, ctx, edited)

    assert second["version"] == 2 and second["created"] is True
    versions = (
        await client.get("/v1/templates/informe-consulta-ambulatoria/versions", headers=ctx.headers)
    ).json()["versions"]
    assert [(v["version"], v["used"], v["output_count"]) for v in versions] == [
        (1, True, 1),
        (2, False, 0),
    ]
    old = (await client.get(f"/v1/outputs/{first['output_id']}", headers=ctx.headers)).json()
    assert old["template_version"] == 1
    v1 = (
        await client.get(
            "/v1/templates/informe-consulta-ambulatoria?version=1", headers=ctx.headers
        )
    ).json()
    assert v1["schema"]["properties"]["anamnesis"]["description"].startswith("Anamnesis próxima:")
    latest = (
        await client.get("/v1/templates/informe-consulta-ambulatoria", headers=ctx.headers)
    ).json()
    assert latest["version"] == 2

    # The database refuses to change a stored version or output.
    for table, row_id in (
        ("output_templates", v1["name"]),
        ("template_outputs", first["output_id"]),
    ):
        async with get_session_factory()() as session:
            await TenantScopedRepository.create(session, ctx.tenant_id, OutputTemplate)
            column = "name" if table == "output_templates" else "id"
            with pytest.raises(DBAPIError, match="immutable"):
                await session.execute(
                    text(f"UPDATE {table} SET updated_at = now() WHERE {column} = :v"),
                    {"v": row_id},
                )
            await session.rollback()


async def test_a_fully_bound_template_is_produced_inline_without_a_model(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis
) -> None:
    ctx = await _with_consultation(db_session, pool, "tpl-bound-inline")
    body = {
        "name": "signos-vitales",
        "schema": {
            "type": "object",
            "properties": {
                "presion": {
                    "type": "string",
                    "description": "Presión arterial.",
                    "x-percival-source": "vital_signs.blood_pressure[0]",
                },
                "pulso": {
                    "type": ["integer", "null"],
                    "description": "Pulso.",
                    "x-percival-source": "vital_signs.heart_rate[0]",
                },
                "temperatura": {
                    "type": ["number", "null"],
                    "description": "Temperatura.",
                    "x-percival-source": "vital_signs.temperature[0]",
                },
            },
        },
    }
    await _register(client, ctx, body)
    fake = FakeLLMProvider()  # would raise if called

    with override_llm(fake, "llm.templates"):
        resp = await client.post(
            f"/v1/sessions/{ctx.session_id}/outputs",
            json={"template": "signos-vitales"},
            headers=ctx.headers,
        )

    assert resp.status_code == 201, resp.text
    assert resp.json()["document"] == {"presion": "128/82 mmHg", "pulso": 76, "temperatura": None}
    assert fake.calls == []
    assert resp.json()["unmapped_fields"] == [
        {"path": "temperatura", "reason": "not_mentioned", "source": "binding"}
    ]


async def test_an_unfillable_required_field_fails_inline_and_is_audited(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis
) -> None:
    ctx = await _with_consultation(db_session, pool, "tpl-unfillable")
    await _register(
        client,
        ctx,
        {
            "name": "temperatura-obligatoria",
            "schema": {
                "type": "object",
                "required": ["temperatura"],
                "properties": {
                    "temperatura": {
                        "type": "number",
                        "description": "Temperatura.",
                        "x-percival-source": "vital_signs.temperature[0]",
                    }
                },
            },
        },
    )

    resp = await client.post(
        f"/v1/sessions/{ctx.session_id}/outputs",
        json={"template": "temperatura-obligatoria"},
        headers=ctx.headers,
    )

    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "template_required_field_unfilled"
    assert error["details"]["fields"] == ["temperatura"]
    listing = (
        await client.get(f"/v1/sessions/{ctx.session_id}/outputs", headers=ctx.headers)
    ).json()
    assert listing["outputs"] == []
    (failed,) = await _events(db_session, ctx.tenant_id, "output.failed")
    assert (failed.details or {})["error_code"] == "template_required_field_unfilled"


async def test_a_mapper_refusal_fails_the_output_with_output_failed(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    webhooks: WebhookRecorder,
) -> None:
    ctx = await _with_consultation(db_session, pool, "tpl-refusal")
    await webhooks.register(db_session, ctx.tenant_id)
    await _register(client, ctx)
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, FakeRefusal("cyber"))

    try:
        with override_llm(fake, "llm.templates"), pytest.raises(LLMRefusalError):
            await _queued_output(client, pool, ctx, "informe-consulta-ambulatoria")
    finally:
        dead = await purge_output_dead_letters(pool)

    assert [d["error"] for d in dead] == ["llm_refusal"]
    (failed,) = webhooks.of_type("output.failed")
    assert failed["error_code"] == "llm_refusal" and failed["template_version"] == 1
    assert webhooks.of_type("output.ready") == []
    (event,) = await _events(db_session, ctx.tenant_id, "output.failed")
    assert (event.details or {})["cause"] == "refusal"
    listing = (
        await client.get(f"/v1/sessions/{ctx.session_id}/outputs", headers=ctx.headers)
    ).json()
    assert listing["outputs"] == []  # nothing half-built is stored


async def test_a_retried_job_does_not_store_a_second_output(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, mapper: FakeLLMProvider
) -> None:
    ctx = await _with_consultation(db_session, pool, "tpl-idempotent-job")
    await _register(client, ctx)
    queued = await _queued_output(client, pool, ctx, "informe-consulta-ambulatoria")
    calls = len(mapper.calls)
    async with get_session_factory()() as session:
        repo = await TenantScopedRepository.create(session, ctx.tenant_id, OutputTemplate)
        (template,) = await repo.list(where=OutputTemplate.name == "informe-consulta-ambulatoria")

    await run_output_job(
        pool,
        tenant_id=ctx.tenant_id,
        session_id=ctx.session_id,
        output_id=queued["output_id"],
        template_name="informe-consulta-ambulatoria",
        template_id=template.id,
        extraction_id=queued["extraction_id"],
        job_try=2,
    )

    assert len(mapper.calls) == calls
    async with get_session_factory()() as session:
        repo2 = await TenantScopedRepository.create(session, ctx.tenant_id, TemplateOutput)
        assert len(await repo2.list(where=TemplateOutput.session_id == ctx.session_id)) == 1


# --- dry-run --------------------------------------------------------------------------------


async def test_dry_run_returns_output_and_unmapped_fields_without_usage_or_stored_output(
    client: httpx.AsyncClient, db_session: AsyncSession, mapper: FakeLLMProvider
) -> None:
    """Scenario: Dry-run a draft template."""
    ctx = await _tenant(db_session, "tpl-dry-run")
    draft = onboarding_request()

    resp = await client.post("/v1/templates/dry-run", json={"draft": draft}, headers=ctx.headers)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["billable"] is False and body["stored"] is False and body["draft"] is True
    Draft202012Validator(draft["schema"]).validate(body["document"])
    assert body["document"]["fecha_atencion"] == "02-03-2026"
    assert {u["path"]: u["reason"] for u in body["unmapped_fields"]} == {
        "diagnostico.otros": "low_confidence",
        "antecedentes_familiares_diabetes": "not_mentioned",
    }
    assert body["model"]["status"] == "used" and body["model"]["calls"] == 1
    sample_ids = {s["id"] for s in body["sample"]["segments"]}
    assert all(set(p["spans"]) <= sample_ids for p in body["field_provenance"])
    assert body["sample"]["synthetic"] is True
    # Nothing stored, nothing metered.
    async with get_session_factory()() as session:
        outputs = await TenantScopedRepository.create(session, ctx.tenant_id, TemplateOutput)
        templates = await TenantScopedRepository.create(session, ctx.tenant_id, OutputTemplate)
        assert await outputs.list() == [] and await templates.list() == []
    usage = (await client.get("/v1/usage", headers=ctx.headers)).json()
    assert usage["features"]["template_output"] == 0
    assert usage["estimated_cost_usd"]["templates"] == 0
    assert await _events(db_session, ctx.tenant_id, "template.dry_run")


async def test_dry_run_without_model_credentials_still_fills_bound_fields(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = await _tenant(db_session, "tpl-dry-run-nokey")
    monkeypatch.setattr(templates_api, "llm_credentials_configured", lambda role: False)

    resp = await client.post(
        "/v1/templates/dry-run", json={"draft": onboarding_request()}, headers=ctx.headers
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["model"]["status"] == "unavailable"
    assert body["model"]["error_code"] == "llm_credentials"
    assert "no credentials" in body["model"]["message"]
    reasons = {u["path"]: u["reason"] for u in body["unmapped_fields"]}
    assert reasons["anamnesis"] == "model_unavailable"
    assert reasons["proximo_control"] == "model_unavailable"
    assert body["document"]["alergias"] == ["penicilina"]
    assert body["document"]["indicaciones"][0]["dosis"] == "20 mg"


async def test_dry_run_of_a_stored_version_and_of_a_builtin(
    client: httpx.AsyncClient, db_session: AsyncSession, mapper: FakeLLMProvider
) -> None:
    ctx = await _tenant(db_session, "tpl-dry-run-stored")
    await _register(client, ctx)

    stored = await client.post(
        "/v1/templates/dry-run",
        json={"template": "informe-consulta-ambulatoria", "version": 1},
        headers=ctx.headers,
    )
    builtin = await client.post(
        "/v1/templates/dry-run", json={"template": "soap-json"}, headers=ctx.headers
    )
    both = await client.post(
        "/v1/templates/dry-run",
        json={"template": "soap-json", "draft": onboarding_request()},
        headers=ctx.headers,
    )
    invalid = await client.post(
        "/v1/templates/dry-run",
        json={"draft": {"schema": {"type": "object", "properties": {"x": {"type": "string"}}}}},
        headers=ctx.headers,
    )

    assert stored.status_code == 200 and stored.json()["version"] == 1
    assert stored.json()["draft"] is False
    assert builtin.status_code == 200 and builtin.json()["builtin"] is True
    assert builtin.json()["document"]["title"] == "Gastritis aguda"
    assert both.status_code == 422
    assert invalid.status_code == 422
    assert invalid.json()["error"]["details"]["problems"][0]["path"] == "x"


# --- usage --------------------------------------------------------------------------------


async def test_usage_picks_up_template_outputs(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, mapper: FakeLLMProvider
) -> None:
    ctx = await _with_consultation(db_session, pool, "tpl-usage")
    await _register(client, ctx)
    queued = await _queued_output(client, pool, ctx, "informe-consulta-ambulatoria")

    usage = (await client.get(f"/v1/sessions/{ctx.session_id}/usage", headers=ctx.headers)).json()
    summary = (await client.get("/v1/usage", headers=ctx.headers)).json()

    (run,) = usage["templates"]
    assert run["artifact_id"] == queued["output_id"]
    assert run["template"] == "informe-consulta-ambulatoria" and run["version"] == 1
    assert (run["input_tokens"], run["output_tokens"]) == (1200, 300)
    assert run["estimated_cost_usd"] == pytest.approx(0.0081) and run["model_called"] is True
    assert usage["stages"]["templates"]["runs"] == 1
    assert usage["total"]["input_tokens"] >= 1200
    assert summary["features"]["template_output"] == 1
    assert summary["estimated_cost_usd"]["templates"] == pytest.approx(0.0081)
    assert summary["unpriced"]["templates"] == 0


# --- scopes and tenant isolation -----------------------------------------------------------


async def test_scopes(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    writer = await _tenant(db_session, "tpl-scope-sessions", ["sessions:write", "sessions:read"])

    register = await client.post("/v1/templates", json=onboarding_request(), headers=writer.headers)
    dry_run = await client.post(
        "/v1/templates/dry-run", json={"template": "soap-json"}, headers=writer.headers
    )
    listing = await client.get("/v1/templates", headers=writer.headers)

    assert register.status_code == 403 and dry_run.status_code == 403
    assert register.json()["error"]["details"] == {"scope": "templates:write"}
    assert listing.status_code == 200


async def test_another_tenants_templates_and_outputs_are_404(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, mapper: FakeLLMProvider
) -> None:
    owner = await _with_consultation(db_session, pool, "tpl-owner")
    await _register(client, owner)
    queued = await _queued_output(client, pool, owner, "informe-consulta-ambulatoria")
    other = await _with_consultation(db_session, pool, "tpl-intruder")
    name = "informe-consulta-ambulatoria"
    output = queued["output_id"]

    responses = {
        "template": await client.get(f"/v1/templates/{name}", headers=other.headers),
        "versions": await client.get(f"/v1/templates/{name}/versions", headers=other.headers),
        "post_output": await client.post(
            f"/v1/sessions/{owner.session_id}/outputs",
            json={"template": "full-extraction"},
            headers=other.headers,
        ),
        "list_outputs": await client.get(
            f"/v1/sessions/{owner.session_id}/outputs", headers=other.headers
        ),
        "output": await client.get(f"/v1/outputs/{output}", headers=other.headers),
        "provenance": await client.get(f"/v1/outputs/{output}/provenance", headers=other.headers),
    }
    assert {key: r.status_code for key, r in responses.items()} == dict.fromkeys(responses, 404)
    # Their template name means nothing in this tenant.
    own_session = await client.post(
        f"/v1/sessions/{other.session_id}/outputs", json={"template": name}, headers=other.headers
    )
    dry_run = await client.post(
        "/v1/templates/dry-run", json={"template": name}, headers=other.headers
    )
    listing = (await client.get("/v1/templates", headers=other.headers)).json()["templates"]
    assert own_session.status_code == 422 and dry_run.status_code == 422
    assert [t["name"] for t in listing if not t["builtin"]] == []
    # And the clinical text never leaks into the error bodies.
    assert all(FULL_TEXT[:20] not in r.text for r in responses.values())
    # The database itself hides the rows: raw SQL under the other tenant's
    # RLS setting sees none of them (no tenant_id filter in the query).
    async with get_session_factory()() as session:
        await TenantScopedRepository.create(session, other.tenant_id, OutputTemplate)
        for table, column, value in (
            ("output_templates", "name", name),
            ("template_outputs", "id", output),
        ):
            count = await session.scalar(
                text(f"SELECT count(*) FROM {table} WHERE {column} = :v"), {"v": value}
            )
            assert count == 0, table
        await session.rollback()
