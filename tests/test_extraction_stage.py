"""Extraction stage (percival.extraction.jobs.extract_session) against the real
Postgres and Redis, with the LLM replaced by the deterministic fake backend:
persisted transcript -> fake llm.extractor -> grounding -> stored immutable
version -> audit event and webhook. Each spec scenario of
specs/clinical-extraction is exercised here end to end through the stage.

What these tests can and cannot show: the fake returns exactly the draft a
test scripts, so they verify everything Percival does around the model
(citations, grounding, flags, persistence, versioning, failure handling) --
not how a real model fills the schema."""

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
from percival.extraction import jobs as extraction_jobs
from percival.extraction.draft import EXTRACT_PROMPT
from percival.extraction.jobs import (
    ExtractionAssemblyError,
    ExtractionInputError,
    auto_job_id,
    extract_session,
    is_retryable,
    rerun_job_id,
)
from percival.extraction.models import Extraction
from percival.extraction.schema import Measurement
from percival.extraction.service import (
    get_extraction_version,
    get_latest_extraction,
    list_extractions,
    load_payload,
)
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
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
from percival.platform.queue import get_arq_pool
from percival.transcripts.service import list_segments
from tests.extraction_fakes import (
    WebhookRecorder,
    allergy,
    blood_pressure,
    draft,
    fact,
    make_session,
    make_tenant,
    make_transcript,
    measurement,
    medication,
    purge_extraction_dead_letters,
    transcript_result,
)

PROMPT_NAME = "clinical.extract"


@pytest.fixture
async def pool() -> ArqRedis:
    return await get_arq_pool()


@pytest.fixture
def fake_llm() -> Iterator[FakeLLMProvider]:
    fake = FakeLLMProvider()
    with override_llm(fake, "llm.extractor"):
        yield fake


@pytest.fixture
def webhooks(monkeypatch: pytest.MonkeyPatch) -> WebhookRecorder:
    recorder = WebhookRecorder()
    monkeypatch.setattr(extraction_jobs, "_http_client", recorder.client)
    return recorder


@pytest.fixture
async def dead_letters(pool: ArqRedis) -> AsyncIterator[None]:
    """Removes the dead-letter entries the stage writes during the test."""
    yield
    await purge_extraction_dead_letters(pool)


async def _setup(
    db: AsyncSession,
    name: str,
    texts: list[str],
    *,
    low_confidence: frozenset[int] = frozenset(),
    confidence: float | None = None,
    status: SessionStatus = SessionStatus.COMPLETED,
) -> tuple[str, str, list[str]]:
    """(tenant_id, session_id, segment ids by index)."""
    tenant = await make_tenant(db, name)
    clinical_session = await make_session(db, tenant.id, status=status)
    await db.commit()
    transcript = await make_transcript(
        db,
        tenant.id,
        clinical_session.id,
        transcript_result(texts, low_confidence=low_confidence, confidence=confidence),
    )
    segments = await list_segments(db, tenant_id=tenant.id, transcript_id=transcript.id)
    await db.commit()
    return tenant.id, clinical_session.id, [s.id for s in segments]


def _ctx(pool: ArqRedis, job_id: str | None, job_try: int = 1) -> dict[str, Any]:
    return {"job_try": job_try, "max_tries": 3, "redis": pool, "job_id": job_id}


async def _run(
    pool: ArqRedis,
    tenant_id: str,
    session_id: str,
    *,
    trigger: str = "auto",
    job_id: str | None = None,
    job_try: int = 1,
) -> None:
    if job_id is None:
        job_id = auto_job_id(session_id) if trigger == "auto" else rerun_job_id(session_id)
    await extract_session(_ctx(pool, job_id, job_try), tenant_id, session_id, trigger)  # type: ignore[arg-type]


async def _latest(tenant_id: str, session_id: str) -> Extraction:
    async with get_session_factory()() as db:
        row = await get_latest_extraction(db, tenant_id=tenant_id, session_id=session_id)
        assert row is not None
        return row


async def _all(tenant_id: str, session_id: str) -> list[Extraction]:
    async with get_session_factory()() as db:
        return await list_extractions(db, tenant_id=tenant_id, session_id=session_id)


# --- the happy path, end to end --------------------------------------------------


async def test_stage_stores_structured_vitals_with_provenance_and_usage(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    webhooks: WebhookRecorder,
) -> None:
    """Scenario: Structured vitals."""
    texts = [
        "Buenos días, doctora.",
        "Vengo por un control de la presión.",
        "tu presión es 117/82 y frecuencia cardíaca de 63 latidos por minuto",
    ]
    tenant_id, session_id, seg_ids = await _setup(db_session, "extraction-vitals", texts)
    await webhooks.register(db_session, tenant_id)
    fake_llm.script(
        PROMPT_NAME,
        draft(
            chief_complaint=[fact("control de la presión", 1)],
            vital_signs={
                "blood_pressure": [blood_pressure(117, 82, 2)],
                "heart_rate": [measurement(63, "bpm", 2)],
            },
        ),
    )

    await _run(pool, tenant_id, session_id)

    row = await _latest(tenant_id, session_id)
    assert (row.version, row.status, row.trigger) == (1, "completed", "auto")
    assert row.job_id == auto_job_id(session_id)
    payload = row.payload
    assert payload is not None
    bp = payload["vital_signs"]["blood_pressure"][0]
    hr = payload["vital_signs"]["heart_rate"][0]
    assert bp["value"] == {"systolic": 117, "diastolic": 82, "unit": "mmHg"}
    assert hr["value"] == {"value": 63, "unit": "bpm"}
    assert bp["spans"] == hr["spans"] == [seg_ids[2]]
    assert payload["chief_complaint"]["spans"] == [seg_ids[1]]
    assert "allergies" in payload and payload["allergies"] == []
    assert "no_known_allergies" not in payload  # absent, not null

    # Provenance and usage columns (plan section 3.3 rule 5).
    assert (row.provider, row.model, row.requested_model, row.profile_key) == (
        "fake",
        "fake-scripted",
        "fake-scripted",
        "fake/scripted",
    )
    assert (row.prompt_name, row.prompt_version) == (PROMPT_NAME, EXTRACT_PROMPT.version)
    assert row.input_tokens > 0 and row.output_tokens > 0
    assert row.cost_usd == 0.0 and row.latency_seconds is not None
    assert row.llm_attempts == 1
    assert (row.fact_count, row.needs_review_count, row.dropped_facts) == (3, 0, [])
    assert row.overall_confidence == pytest.approx(0.9)

    # What the model was shown: numbered segments and the session locale.
    (call,) = fake_llm.calls_for(PROMPT_NAME)
    assert call.variables["locale"] == "es-CL"
    assert call.variables["segments"].splitlines() == [f"[{i}] {t}" for i, t in enumerate(texts)]

    # Audit event and webhook, both without PHI.
    async with get_session_factory()() as db:
        events = [
            e
            for e in await list_recent(db, tenant_id=tenant_id)
            if e.action.startswith("extraction.")
        ]
    assert [e.action for e in events] == ["extraction.completed"]
    details = events[0].details or {}
    assert details["version"] == 1 and details["fact_count"] == 3
    assert details["prompt"] == f"clinical.extract@v{EXTRACT_PROMPT.version}"
    assert "117" not in json.dumps(details) and "presión" not in json.dumps(details)
    (hook,) = webhooks.of_type("extraction.completed")
    assert hook["session_id"] == session_id and hook["version"] == 1
    assert hook["extraction_id"] == row.id and hook["status"] == "completed"


async def test_out_of_order_condition_lands_in_personal_history(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    """Scenario: Out-of-order information lands correctly. The placement is
    the model's job (the prompt instructs it, checked below); the stage
    must keep the fact where the model put it, citing the segment in the
    middle of the examination."""
    texts = [
        "Ya, recuéstese en la camilla, vamos a examinarla.",
        "Abdomen blando, depresible, sin dolor a la palpación.",
        "Ah, doctora, se me olvidó decirle que yo tengo colitis desde hace años.",
        "Murmullo pulmonar presente, sin ruidos agregados.",
    ]
    tenant_id, session_id, seg_ids = await _setup(db_session, "extraction-order", texts)
    fake_llm.script(
        PROMPT_NAME,
        draft(
            physical_examination=[
                fact("abdomen blando, depresible, sin dolor a la palpación", 1),
                fact("murmullo pulmonar presente, sin ruidos agregados", 3),
            ],
            personal_pathological_history=[fact("colitis desde hace años", 2)],
        ),
    )

    await _run(pool, tenant_id, session_id)

    clinical = load_payload(await _latest(tenant_id, session_id))
    assert clinical is not None
    (history,) = clinical.personal_pathological_history
    assert history.value == "colitis desde hace años" and history.spans == [seg_ids[2]]
    assert all("colitis" not in f.value for f in clinical.physical_examination)
    assert "regardless of when it was said" in fake_llm.calls[0].system


async def test_traceable_allergy_cites_the_exact_segment(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    """Scenario: Traceable allergy (span -> segment; the API side is in
    tests/test_extraction_api.py)."""
    texts = ["¿Alergias a algún medicamento?", "Sí, a la penicilina, me da ronchas."]
    tenant_id, session_id, seg_ids = await _setup(db_session, "extraction-allergy", texts)
    fake_llm.script(
        PROMPT_NAME, draft(allergies=[allergy(fact("penicilina", 1), fact("ronchas", 1))])
    )

    await _run(pool, tenant_id, session_id)

    clinical = load_payload(await _latest(tenant_id, session_id))
    assert clinical is not None
    (entry,) = clinical.allergies
    assert entry.substance.value == "penicilina"
    assert entry.substance.spans == [seg_ids[1]]
    assert entry.reaction is not None and entry.reaction.spans == [seg_ids[1]]


async def test_unstated_dose_is_absent(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    """Scenario: Unstated dose omitted."""
    texts = ["Tomo levotiroxina, pero no me acuerdo de cuántos microgramos."]
    tenant_id, session_id, _ = await _setup(db_session, "extraction-dose", texts)
    fake_llm.script(PROMPT_NAME, draft(current_medications=[medication(fact("levotiroxina", 0))]))

    await _run(pool, tenant_id, session_id)

    row = await _latest(tenant_id, session_id)
    assert row.payload is not None
    (stored,) = row.payload["current_medications"]
    assert stored["name"]["value"] == "levotiroxina"
    assert "dose" not in stored


async def test_low_confidence_segment_propagates_needs_review(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    """Scenario: Low-confidence propagation."""
    texts = ["Le voy a indicar", "amoxicilina", "cada ocho horas por siete días"]
    tenant_id, session_id, _ = await _setup(
        db_session, "extraction-lowconf", texts, low_confidence=frozenset({1}), confidence=0.95
    )
    fake_llm.script(
        PROMPT_NAME,
        draft(
            plan={
                "prescribed_medications": [
                    medication(
                        fact("amoxicilina", 1, confidence=0.95),
                        frequency=fact("cada ocho horas", 2, confidence=0.95),
                    )
                ]
            }
        ),
    )

    await _run(pool, tenant_id, session_id)

    row = await _latest(tenant_id, session_id)
    clinical = load_payload(row)
    assert clinical is not None
    med = clinical.plan.prescribed_medications[0]
    assert med.name.flags == ["needs_review", "low_asr_confidence"]
    assert med.frequency is not None and med.frequency.flags == []
    assert row.needs_review_count == 1


async def test_review_flag_without_asr_confidence(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario: Review flag without ASR confidence -- segments carry no
    confidence at all; the fact's own low confidence triggers the flag, at
    a configurable threshold."""
    texts = ["Tomo enalapril, creo, una vez al día."]
    tenant_id, session_id, _ = await _setup(db_session, "extraction-noasr", texts, confidence=None)
    fake_llm.script(
        PROMPT_NAME,
        draft(current_medications=[medication(fact("enalapril", 0, confidence=0.4))]),
    )

    await _run(pool, tenant_id, session_id)
    flagged = load_payload(await _latest(tenant_id, session_id))
    assert flagged is not None
    assert flagged.current_medications[0].name.flags == [
        "needs_review",
        "low_extraction_confidence",
    ]

    monkeypatch.setattr(get_settings(), "extraction_review_confidence_threshold", 0.3)
    await _run(pool, tenant_id, session_id, trigger="rerun")
    relaxed = load_payload(await _latest(tenant_id, session_id))
    assert relaxed is not None
    assert relaxed.current_medications[0].name.flags == []


async def test_rerun_creates_a_new_version_and_keeps_the_old_one(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    """Scenario: Re-extract (re-run against the same transcript; segment
    reclassification itself does not exist yet)."""
    texts = ["Tengo tos hace tres días.", "Y anoche tuve fiebre."]
    tenant_id, session_id, _ = await _setup(db_session, "extraction-rerun", texts)
    fake_llm.script(PROMPT_NAME, draft(history_of_present_illness=[fact("tos hace tres días", 0)]))
    await _run(pool, tenant_id, session_id)

    fake_llm.script(
        PROMPT_NAME,
        draft(
            history_of_present_illness=[
                fact("tos hace tres días", 0),
                fact("anoche tuvo fiebre", 1),
            ]
        ),
    )
    await _run(pool, tenant_id, session_id, trigger="rerun")

    rows = await _all(tenant_id, session_id)
    assert [(r.version, r.trigger, r.status) for r in rows] == [
        (1, "auto", "completed"),
        (2, "rerun", "completed"),
    ]
    async with get_session_factory()() as db:
        first = await get_extraction_version(
            db, tenant_id=tenant_id, session_id=session_id, version=1
        )
    assert first is not None and first.payload is not None
    assert len(first.payload["history_of_present_illness"]) == 1
    latest = await _latest(tenant_id, session_id)
    assert latest.version == 2 and latest.payload is not None
    assert len(latest.payload["history_of_present_illness"]) == 2


async def test_fabricated_citation_is_dropped_and_recorded(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    texts = ["Sin alergias conocidas, doctora.", "Solo el asma de chica."]
    tenant_id, session_id, _ = await _setup(db_session, "extraction-fabricated", texts)
    fake_llm.script(
        PROMPT_NAME,
        draft(
            personal_pathological_history=[
                fact("asma en la infancia", 1),
                fact("hipertensión arterial", 14),  # no segment 14
                fact("diabetes tipo 2", 0),  # cites a real segment that does not say it
            ]
        ),
    )

    await _run(pool, tenant_id, session_id)

    row = await _latest(tenant_id, session_id)
    assert row.payload is not None
    assert [f["value"] for f in row.payload["personal_pathological_history"]] == [
        "asma en la infancia"
    ]
    assert row.dropped_facts == [
        {"path": "personal_pathological_history[1]", "reason": "invalid_citation"},
        {"path": "personal_pathological_history[1]", "reason": "no_valid_citation"},
        {"path": "personal_pathological_history[2]", "reason": "no_lexical_support"},
    ]
    assert row.fact_count == 1
    assert "hipertensi" not in json.dumps(row.dropped_facts)


# --- idempotency and edge cases ----------------------------------------------------


async def test_retried_job_does_not_write_a_second_version(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    tenant_id, session_id, _ = await _setup(db_session, "extraction-idem", ["Me duele la cabeza."])
    fake_llm.script(PROMPT_NAME, draft(chief_complaint=[fact("dolor de cabeza", 0)]))

    await _run(pool, tenant_id, session_id, job_id=auto_job_id(session_id))
    await _run(pool, tenant_id, session_id, job_id=auto_job_id(session_id), job_try=2)

    assert [r.version for r in await _all(tenant_id, session_id)] == [1]
    assert len(fake_llm.calls) == 1


async def test_transcript_without_segments_stores_an_empty_extraction(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    tenant_id, session_id, _ = await _setup(db_session, "extraction-empty", [])

    await _run(pool, tenant_id, session_id)

    row = await _latest(tenant_id, session_id)
    assert (row.status, row.fact_count, row.overall_confidence, row.provider) == (
        "completed",
        0,
        None,
        None,
    )
    assert fake_llm.calls == []


async def test_session_that_is_not_completed_is_skipped(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    tenant_id, session_id, _ = await _setup(
        db_session, "extraction-processing", ["hola"], status=SessionStatus.PROCESSING
    )

    await _run(pool, tenant_id, session_id)

    assert await _all(tenant_id, session_id) == []
    assert fake_llm.calls == []


async def test_extraction_rows_are_immutable(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    tenant_id, session_id, _ = await _setup(db_session, "extraction-immutable", ["Tos seca."])
    fake_llm.script(PROMPT_NAME, draft(symptoms=[]))
    await _run(pool, tenant_id, session_id)
    row = await _latest(tenant_id, session_id)

    async with get_session_factory()() as db:
        await TenantScopedRepository.create(db, tenant_id, Extraction)  # RLS GUC
        with pytest.raises(DBAPIError, match="immutable"):
            await db.execute(
                text("UPDATE extractions SET status = 'failed' WHERE id = :id"), {"id": row.id}
            )
        await db.rollback()


async def test_extractions_are_tenant_isolated(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    tenant_id, session_id, _ = await _setup(db_session, "extraction-iso-a", ["Tos seca."])
    other = await make_tenant(db_session, "extraction-iso-b")
    await db_session.commit()
    fake_llm.script(PROMPT_NAME, draft())
    await _run(pool, tenant_id, session_id)

    async with get_session_factory()() as db:
        assert await get_latest_extraction(db, tenant_id=other.id, session_id=session_id) is None
        assert await list_extractions(db, tenant_id=other.id, session_id=session_id) == []


# --- failures -----------------------------------------------------------------------


async def test_refusal_records_extraction_failed_and_keeps_session_completed(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    webhooks: WebhookRecorder,
    dead_letters: None,
) -> None:
    texts = ["Me duele el pecho desde ayer."]
    tenant_id, session_id, _ = await _setup(db_session, "extraction-refusal", texts)
    await webhooks.register(db_session, tenant_id)
    fake_llm.script(PROMPT_NAME, FakeRefusal(category="test"))

    # Not retryable: final on the first attempt, failure recorded, re-raised.
    with pytest.raises(LLMRefusalError):
        await _run(pool, tenant_id, session_id, job_try=1)

    row = await _latest(tenant_id, session_id)
    assert (row.version, row.status, row.error_code) == (1, "failed", "llm_refusal")
    assert row.payload is None
    assert (row.provider, row.profile_key, row.prompt_name, row.prompt_version) == (
        "fake",
        "fake/scripted",
        PROMPT_NAME,
        EXTRACT_PROMPT.version,
    )

    async with get_session_factory()() as db:
        events = [
            e
            for e in await list_recent(db, tenant_id=tenant_id)
            if e.action.startswith("extraction.")
        ]
        session_row = await (
            await TenantScopedRepository.create(db, tenant_id, ClinicalSession)
        ).get(session_id)
    assert [e.action for e in events] == ["extraction.failed"]
    details = events[0].details or {}
    assert details["error_code"] == "llm_refusal" and details["cause"] == "refusal"
    assert "pecho" not in json.dumps(details)
    assert session_row is not None and session_row.status == "completed"

    (hook,) = webhooks.of_type("extraction.failed")
    assert hook["session_id"] == session_id and hook["error_code"] == "llm_refusal"
    assert hook["status"] == "failed"
    (entry,) = [e for e in await purge_extraction_dead_letters(pool) if e["tenant_id"] == tenant_id]
    assert entry["error"] == "llm_refusal"  # an error code, never a message


def _rate_limited(call: object) -> Any:
    raise LLMRateLimitError("slow down (test)", provider="fake")


async def test_transient_failure_retries_then_records_on_the_last_attempt(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    dead_letters: None,
) -> None:
    tenant_id, session_id, _ = await _setup(db_session, "extraction-transient", ["Tos."])
    fake_llm.script(PROMPT_NAME, _rate_limited)

    with pytest.raises(Retry):
        await _run(pool, tenant_id, session_id, job_try=1)
    assert await _all(tenant_id, session_id) == []

    with pytest.raises(LLMRateLimitError):
        await _run(pool, tenant_id, session_id, job_try=3)
    row = await _latest(tenant_id, session_id)
    assert (row.status, row.error_code) == ("failed", "llm_rate_limited")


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
    tenant_id, session_id, _ = await _setup(db_session, "extraction-timeout", ["Tos."])
    monkeypatch.setattr(get_settings(), "extraction_timeout_seconds", 0.05)

    with override_llm(_SlowProvider(), "llm.extractor"):
        with pytest.raises(Retry):
            await _run(pool, tenant_id, session_id, job_try=1)
        with pytest.raises(TimeoutError):
            await _run(pool, tenant_id, session_id, job_try=3)

    row = await _latest(tenant_id, session_id)
    assert (row.status, row.error_code) == ("failed", "extraction_timeout")


async def test_missing_transcript_is_a_recorded_failure(
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
    dead_letters: None,
) -> None:
    tenant = await make_tenant(db_session, "extraction-no-transcript")
    clinical_session = await make_session(db_session, tenant.id)
    await db_session.commit()

    with pytest.raises(ExtractionInputError):
        await _run(pool, tenant.id, clinical_session.id, trigger="rerun")

    row = await _latest(tenant.id, clinical_session.id)
    assert (row.status, row.error_code, row.transcript_id, row.trigger) == (
        "failed",
        "extraction_input_missing",
        None,
        "rerun",
    )


@pytest.mark.parametrize(
    ("exc", "retryable"),
    [
        (LLMRateLimitError("x"), True),
        (LLMTransportError("x"), True),
        (TimeoutError(), True),
        (LLMProviderError("x", upstream_status=529), True),
        (LLMProviderError("x", upstream_status=500), True),
        (LLMProviderError("x", upstream_status=400), False),  # e.g. schema rejected
        (LLMRefusalError("x"), False),
        (LLMTruncatedError("x"), False),
        (LLMSchemaValidationError("x", errors=[]), False),
        (LLMCredentialsError("x"), False),
        (OperationalError("SELECT 1", {}, Exception("connection lost")), True),
        (ExtractionInputError("x"), False),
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

    monkeypatch.setattr(extraction_jobs, "assemble_extraction", broken_assembly)
    tenant_id, session_id, _ = await _setup(db_session, "extraction-assembly", ["Tos."])
    fake_llm.script(PROMPT_NAME, draft())

    with pytest.raises(ExtractionAssemblyError) as raised:
        await _run(pool, tenant_id, session_id)

    assert "penicilina" not in str(raised.value)
    assert raised.value.__suppress_context__
    row = await _latest(tenant_id, session_id)
    assert (row.status, row.error_code) == ("failed", "extraction_assembly_failed")
