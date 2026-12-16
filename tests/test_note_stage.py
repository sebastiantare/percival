"""Note stage (percival.notes.jobs.generate_note) against the real Postgres and
Redis, with both LLM roles replaced by the deterministic fake backend:
transcript -> real extraction stage (fake extractor) -> note stage (fake
note model) -> stored draft note with version 1 -> audit event and webhook.
specs/note-generation.

What these tests can and cannot show: the fake returns exactly the reply a
test scripts, so they verify everything Percival does around the model
(what it is shown, citation checks, provenance, review flags, persistence,
failure handling) -- not how a real model writes a note."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any

import pytest
from arq import Retry
from arq.connections import ArqRedis
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from percival.aimodels import LLMProfile
from percival.compliance.audit import list_recent
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.extraction.schema import Measurement
from percival.llm.base import (
    LLMCredentialsError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMResult,
    LLMSchemaValidationError,
    LLMTransportError,
    LLMTruncatedError,
)
from percival.llm.fake_provider import DEFAULT_FAKE_PROFILE, FakeLLMProvider, FakeRefusal
from percival.llm.prompts import PromptRef
from percival.llm.registry import override_llm
from percival.notes import jobs as note_jobs
from percival.notes.jobs import NoteAssemblyError, NoteInputError, is_retryable
from percival.notes.lenses import UnknownLensError
from percival.notes.models import Note, NoteVersion
from percival.notes.service import (
    add_addendum,
    get_note_version,
    list_session_notes,
    load_sections,
    sign_note,
)
from percival.platform.queue import get_arq_pool
from tests.extraction_fakes import WebhookRecorder, draft, make_tenant
from tests.notes_fakes import (
    CONSULTATION,
    NOTE_PROMPT_NAME,
    SOAP_PLAN,
    Consultation,
    consultation_draft,
    make_consultation,
    note_draft,
    purge_note_dead_letters,
    run_extraction,
    run_note,
    section,
    soap_draft,
)


@pytest.fixture(autouse=True)
def _no_automatic_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    # The extraction stage these tests run would enqueue the automatic note;
    # chaining has its own tests (tests/test_note_chaining.py).
    monkeypatch.setattr(get_settings(), "notes_auto_enabled", False)


@pytest.fixture
async def pool() -> ArqRedis:
    return await get_arq_pool()


@pytest.fixture
def fake_llm() -> Iterator[FakeLLMProvider]:
    fake = FakeLLMProvider()
    with override_llm(fake, "llm.notes"):
        yield fake


@pytest.fixture
def webhooks(monkeypatch: pytest.MonkeyPatch) -> WebhookRecorder:
    recorder = WebhookRecorder()
    monkeypatch.setattr(note_jobs, "_http_client", recorder.client)
    return recorder


@pytest.fixture
async def dead_letters(pool: ArqRedis) -> AsyncIterator[None]:
    yield
    await purge_note_dead_letters(pool)


async def _notes(consultation: Consultation) -> list[Note]:
    async with get_session_factory()() as db:
        return await list_session_notes(
            db, tenant_id=consultation.tenant_id, session_id=consultation.session_id
        )


async def _only_note(consultation: Consultation) -> tuple[Note, NoteVersion]:
    (note,) = await _notes(consultation)
    async with get_session_factory()() as db:
        version = await get_note_version(
            db, tenant_id=consultation.tenant_id, note_id=note.id, version=note.current_version
        )
    assert version is not None
    return note, version


async def _note_events(tenant_id: str) -> list[Any]:
    async with get_session_factory()() as db:
        return [
            e for e in await list_recent(db, tenant_id=tenant_id) if e.action.startswith("note.")
        ]


# --- the happy path ------------------------------------------------------------------


async def test_soap_note_is_generated_from_the_extraction_with_title_and_sections(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    webhooks: WebhookRecorder,
) -> None:
    """Scenario: Note generated after session end."""
    consultation = await make_consultation(db_session, pool, "note-happy")
    await webhooks.register(db_session, consultation.tenant_id)
    fake_llm.script(NOTE_PROMPT_NAME, soap_draft())

    job_id = await run_note(pool, consultation)

    note, version = await _only_note(consultation)
    assert (note.status, note.lens, note.lens_version, note.trigger) == (
        "draft",
        "soap",
        1,
        "request",
    )
    assert note.title == "Cefalea tensional"
    assert note.extraction_id == consultation.extraction_id and note.job_id == job_id
    assert (note.current_version, version.version) == (1, 1)
    sections = load_sections(version)
    assert [(s.heading, bool(s.content)) for s in sections] == [
        ("Subjetivo", True),
        ("Objetivo", True),
        ("Análisis", True),
        ("Plan", True),
    ]
    assert all(s.authorship == "ai" and s.provenance_spans for s in sections)
    assert version.discarded_citations == [] and version.uncited_facts == []
    assert (version.author_type, version.change_kind, version.author_ref) == (
        "ai",
        "generated",
        None,
    )

    # Provenance and usage columns (plan section 3.3 rule 5).
    assert (version.provider, version.model, version.profile_key) == (
        "fake",
        "fake-scripted",
        "fake/scripted",
    )
    assert (version.prompt_name, version.prompt_version) == (NOTE_PROMPT_NAME, 1)
    assert version.input_tokens > 0 and version.output_tokens > 0 and version.llm_attempts == 1

    # The model saw the extraction's facts and the lens -- never the
    # transcript: segment 0 has no fact and its words appear nowhere.
    (call,) = fake_llm.calls_for(NOTE_PROMPT_NAME)
    assert "allergies[0].substance: penicilina" in call.variables["facts"]
    assert "vital_signs.blood_pressure[0]: 128/84 mmHg" in call.variables["facts"]
    assert call.variables["lens_name"] == "Nota SOAP" and call.variables["locale"] == "es-CL"
    assert "qué lo trae" not in call.system + call.user
    assert CONSULTATION[3] not in call.user  # the allergy segment's own wording

    # Audit event and webhook, both without PHI.
    (event,) = await _note_events(consultation.tenant_id)
    assert event.action == "note.generated" and event.resource_id == note.id
    details = event.details or {}
    assert details["lens"] == "soap" and details["prompt"] == "clinical.note@v1"
    assert details["section_count"] == 4 and details["empty_section_count"] == 0
    assert "penicilina" not in json.dumps(details) and "Cefalea" not in json.dumps(details)
    (hook,) = webhooks.of_type("note.generated")
    assert hook["note_id"] == note.id and hook["session_id"] == consultation.session_id
    assert (hook["version"], hook["status"], hook["lens"]) == (1, "draft", "soap")
    assert hook["extraction_id"] == consultation.extraction_id
    assert "title" not in hook and "Cefalea" not in json.dumps(hook)


async def test_allergy_statement_provenance_is_the_declaring_segment(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    """Scenario: Verify an allergy statement (stage side; the API returns the
    segments, tests/test_notes_api.py)."""
    consultation = await make_consultation(db_session, pool, "note-allergy")
    fake_llm.script(NOTE_PROMPT_NAME, soap_draft())

    await run_note(pool, consultation)

    _, version = await _only_note(consultation)
    subjetivo = load_sections(version)[0]
    allergy_facts = [f for f in subjetivo.cited_facts if f.path.startswith("allergies[0]")]
    assert {span for f in allergy_facts for span in f.spans} == {consultation.segment_ids[3]}
    assert subjetivo.provenance_spans == [
        consultation.segment_ids[1],
        consultation.segment_ids[3],
    ]
    plan = load_sections(version)[3]
    assert plan.content == SOAP_PLAN
    assert plan.provenance_spans == [consultation.segment_ids[5], consultation.segment_ids[7]]


async def test_invented_fact_paths_are_discarded_and_recorded(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    consultation = await make_consultation(db_session, pool, "note-invented")
    reply = soap_draft()
    reply["sections"]["analisis"] = section(
        "Cefalea tensional. Hipertensión arterial.",
        "assessment[0].description",
        "assessment[1].description",  # no second diagnosis was extracted
        "hipertensión arterial",  # not a path at all
    )
    fake_llm.script(NOTE_PROMPT_NAME, reply)

    await run_note(pool, consultation)

    _, version = await _only_note(consultation)
    analisis = load_sections(version)[2]
    assert [f.path for f in analisis.cited_facts] == ["assessment[0].description"]
    assert analisis.review_reasons == ["citations_discarded"]
    assert version.discarded_citations == [
        {"section": "analisis", "path": "assessment[1].description", "reason": "unknown_fact_path"},
        {"section": "analisis", "path": None, "reason": "malformed_fact_path"},
    ]
    assert "hipertensi" not in json.dumps(version.discarded_citations)


async def test_section_with_no_supporting_fact_comes_out_empty(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    consultation = await make_consultation(db_session, pool, "note-unsupported")
    reply = soap_draft()
    reply["sections"]["objetivo"] = section(
        "Examen físico sin hallazgos. Afebril.", "physical_examination[0]"
    )
    fake_llm.script(NOTE_PROMPT_NAME, reply)

    await run_note(pool, consultation)

    note, version = await _only_note(consultation)
    objetivo = load_sections(version)[1]
    assert (objetivo.content, objetivo.cited_facts, objetivo.provenance_spans) == ("", [], [])
    assert {"section": "objetivo", "path": None, "reason": "unsupported_content"} in (
        version.discarded_citations
    )
    # The blood pressure is now cited by no section: listed for the reviewer.
    assert version.uncited_facts == ["vital_signs.blood_pressure[0]"]


async def test_needs_review_facts_surface_on_the_note(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    consultation = await make_consultation(
        db_session, pool, "note-review", extraction=consultation_draft(reaction_confidence=0.4)
    )
    fake_llm.script(NOTE_PROMPT_NAME, soap_draft())

    await run_note(pool, consultation)

    note, version = await _only_note(consultation)
    subjetivo, objetivo, _, plan = load_sections(version)
    assert subjetivo.needs_review and subjetivo.needs_review_count == 1
    assert subjetivo.review_reasons == ["fact_needs_review"]
    (flagged,) = [f for f in subjetivo.cited_facts if f.needs_review]
    assert flagged.path == "allergies[0].reaction"
    assert not objetivo.needs_review and not plan.needs_review
    assert note.needs_review_count == version.needs_review_count == 1


async def test_extraction_without_facts_gives_an_empty_note_without_a_model_call(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    consultation = await make_consultation(
        db_session, pool, "note-nofacts", texts=["Hola.", "Hasta luego."], extraction=draft()
    )

    await run_note(pool, consultation)

    note, version = await _only_note(consultation)
    assert note.title == "Consulta médica"
    assert [s.content for s in load_sections(version)] == ["", "", "", ""]
    assert (version.provider, version.prompt_name, version.llm_attempts) == (None, None, 0)
    assert fake_llm.calls == []


async def test_retried_job_does_not_write_a_second_note(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    consultation = await make_consultation(db_session, pool, "note-idem")
    fake_llm.script(NOTE_PROMPT_NAME, soap_draft())

    job_id = await run_note(pool, consultation)
    await run_note(pool, consultation, job_id=job_id, job_try=2)

    assert len(await _notes(consultation)) == 1
    assert len(fake_llm.calls) == 1


async def test_notes_are_tenant_isolated(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    consultation = await make_consultation(db_session, pool, "note-iso-a")
    other = await make_tenant(db_session, "note-iso-b")
    await db_session.commit()
    fake_llm.script(NOTE_PROMPT_NAME, soap_draft())
    await run_note(pool, consultation)
    (note,) = await _notes(consultation)

    async with get_session_factory()() as db:
        assert await list_session_notes(
            db, tenant_id=other.id, session_id=consultation.session_id
        ) == []
        assert await get_note_version(db, tenant_id=other.id, note_id=note.id, version=1) is None


async def test_database_enforces_note_immutability(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    """The service is the only writer; the triggers refuse the same changes
    from anywhere else (migration c4f7a2e9d1b5)."""
    consultation = await make_consultation(db_session, pool, "note-triggers")
    fake_llm.script(NOTE_PROMPT_NAME, soap_draft())
    await run_note(pool, consultation)
    note, version = await _only_note(consultation)
    tenant_id = consultation.tenant_id

    async def refused(statement: str, params: dict[str, Any], match: str) -> None:
        async with get_session_factory()() as db:
            await TenantScopedRepository.create(db, tenant_id, Note)  # RLS GUC
            with pytest.raises(DBAPIError, match=match):
                await db.execute(text(statement), params)
            await db.rollback()

    await refused(
        "UPDATE note_versions SET sections = '[]' WHERE id = :id", {"id": version.id}, "immutable"
    )

    async with get_session_factory()() as db:
        await sign_note(db, tenant_id=tenant_id, note_id=note.id, professional_ref="dr-x",
                        actor_id=None)
        _, addendum = await add_addendum(
            db, tenant_id=tenant_id, note_id=note.id, content="Adenda.", professional_ref="dr-x",
            actor_id=None,
        )
        await db.commit()

    await refused("UPDATE notes SET title = 'otro' WHERE id = :id", {"id": note.id}, "signed")
    await refused(
        "UPDATE note_addenda SET content = 'otro' WHERE id = :id", {"id": addendum.id}, "immutable"
    )
    await refused(
        "INSERT INTO note_versions (id, tenant_id, note_id, version, sections, author_type, "
        "change_kind) VALUES ('01JZZZZZZZZZZZZZZZZZZZZZZZ', :tenant, :note, 9, '[]', "
        "'professional', 'section_edited')",
        {"tenant": tenant_id, "note": note.id},
        "signed",
    )


# --- failures ---------------------------------------------------------------------------


async def test_refusal_records_note_failed_and_stores_no_note(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    webhooks: WebhookRecorder,
    dead_letters: None,
) -> None:
    consultation = await make_consultation(db_session, pool, "note-refusal")
    await webhooks.register(db_session, consultation.tenant_id)
    fake_llm.script(NOTE_PROMPT_NAME, FakeRefusal(category="test"))

    # Not retryable: final on the first attempt, failure recorded, re-raised.
    with pytest.raises(LLMRefusalError):
        await run_note(pool, consultation, lens="emergency", job_try=1)

    assert await _notes(consultation) == []
    (event,) = await _note_events(consultation.tenant_id)
    assert event.action == "note.failed" and event.resource_id == consultation.session_id
    details = event.details or {}
    assert details["error_code"] == "llm_refusal" and details["cause"] == "refusal"
    assert details["lens"] == "emergency" and details["prompt"] == "clinical.note@v1"
    assert details["extraction_id"] == consultation.extraction_id
    assert "penicilina" not in json.dumps(details)

    (hook,) = webhooks.of_type("note.failed")
    assert hook["session_id"] == consultation.session_id and hook["status"] == "failed"
    assert (hook["error_code"], hook["lens"]) == ("llm_refusal", "emergency")
    (entry,) = [
        e
        for e in await purge_note_dead_letters(pool)
        if e["tenant_id"] == consultation.tenant_id
    ]
    assert entry["error"] == "llm_refusal"  # an error code, never a message


def _rate_limited(call: object) -> Any:
    raise LLMRateLimitError("slow down (test)", provider="fake")


async def test_transient_failure_retries_then_records_on_the_last_attempt(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    dead_letters: None,
) -> None:
    consultation = await make_consultation(db_session, pool, "note-transient")
    fake_llm.script(NOTE_PROMPT_NAME, _rate_limited)

    with pytest.raises(Retry):
        await run_note(pool, consultation, job_try=1)
    assert await _note_events(consultation.tenant_id) == []

    with pytest.raises(LLMRateLimitError):
        await run_note(pool, consultation, job_try=3)
    (event,) = await _note_events(consultation.tenant_id)
    assert (event.action, (event.details or {})["error_code"]) == (
        "note.failed",
        "llm_rate_limited",
    )
    assert await _notes(consultation) == []


class _SlowProvider:
    """An LLM that never answers in time."""

    name = "fake"

    @property
    def profile(self) -> LLMProfile:
        return DEFAULT_FAKE_PROFILE

    @property
    def model(self) -> str:
        return DEFAULT_FAKE_PROFILE.model

    async def complete_structured[T: BaseModel](
        self, *, prompt: PromptRef, variables: Mapping[str, Any], schema: type[T]
    ) -> LLMResult[T]:
        await asyncio.sleep(30)
        raise AssertionError("unreachable")


async def test_model_call_timeout_is_handled_inside_the_job(
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
    dead_letters: None,
) -> None:
    consultation = await make_consultation(db_session, pool, "note-timeout")
    monkeypatch.setattr(get_settings(), "notes_timeout_seconds", 0.05)

    with override_llm(_SlowProvider(), "llm.notes"):
        with pytest.raises(Retry):
            await run_note(pool, consultation, job_try=1)
        with pytest.raises(TimeoutError):
            await run_note(pool, consultation, job_try=3)

    (event,) = await _note_events(consultation.tenant_id)
    assert (event.details or {})["error_code"] == "note_timeout"


async def test_unknown_lens_and_bad_extraction_are_final_input_errors(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    dead_letters: None,
) -> None:
    consultation = await make_consultation(db_session, pool, "note-input")
    other = await make_consultation(
        db_session, pool, "note-input-other", tenant_id=consultation.tenant_id
    )

    with pytest.raises(UnknownLensError):
        await run_note(pool, consultation, lens="cardiology")
    # An extraction of another session of the same tenant.
    with pytest.raises(NoteInputError):
        await run_note(pool, consultation, extraction_id=other.extraction_id)
    with pytest.raises(NoteInputError):
        await run_note(pool, consultation, extraction_id="01JNOSUCHEXTRACTION0000000")

    codes = [(e.details or {})["error_code"] for e in await _note_events(consultation.tenant_id)]
    assert sorted(codes) == ["note_input_missing", "note_input_missing", "unknown_lens"]
    assert await _notes(consultation) == [] and fake_llm.calls == []


@pytest.mark.parametrize(
    ("exc", "retryable"),
    [
        (LLMRateLimitError("x"), True),
        (LLMTransportError("x"), True),
        (TimeoutError(), True),
        (LLMProviderError("x", upstream_status=529), True),
        (LLMProviderError("x", upstream_status=400), False),
        (LLMRefusalError("x"), False),
        (LLMTruncatedError("x"), False),
        (LLMSchemaValidationError("x", errors=[]), False),
        (LLMCredentialsError("x"), False),
        (OperationalError("SELECT 1", {}, Exception("connection lost")), True),
        (NoteInputError("x"), False),
        (UnknownLensError("x"), False),
        (ValueError("x"), False),
    ],
)
def test_retry_classification(exc: BaseException, retryable: bool) -> None:
    assert is_retryable(exc) is retryable


async def test_assembly_validation_error_is_sanitized(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    monkeypatch: pytest.MonkeyPatch,
    dead_letters: None,
) -> None:
    """A pydantic error quotes its input; ARQ logs the message of a failed
    job -- so the stage replaces it with one that carries no values."""

    def broken_assembly(*args: Any, **kwargs: Any) -> Any:
        Measurement.model_validate({"value": "penicilina-secreta", "unit": "bpm"})

    monkeypatch.setattr(note_jobs, "assemble_note", broken_assembly)
    consultation = await make_consultation(db_session, pool, "note-assembly")
    fake_llm.script(NOTE_PROMPT_NAME, soap_draft())

    with pytest.raises(NoteAssemblyError) as raised:
        await run_note(pool, consultation)

    assert "penicilina" not in str(raised.value)
    assert raised.value.__suppress_context__
    (event,) = await _note_events(consultation.tenant_id)
    assert (event.details or {})["error_code"] == "note_assembly_failed"


async def test_note_built_from_a_specific_extraction_version(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    """A note records the extraction version it was built from; a later
    extraction does not change it."""
    consultation = await make_consultation(db_session, pool, "note-version")
    fake_llm.script(NOTE_PROMPT_NAME, soap_draft())
    await run_note(pool, consultation)
    newer = await run_extraction(
        pool, consultation.tenant_id, consultation.session_id, consultation_draft()
    )
    fake_llm.script(
        NOTE_PROMPT_NAME,
        note_draft(subjetivo=section("Dolor de cabeza.", "chief_complaint")),
    )
    await run_note(pool, consultation, extraction_id=newer.id)

    first, second = await _notes(consultation)
    assert (first.extraction_id, first.extraction_version) == (consultation.extraction_id, 1)
    assert (second.extraction_id, second.extraction_version) == (newer.id, 2)
    assert first.title == "Cefalea tensional"
