"""Transcript review (extraction/transcript_review.py; specs/clinical-extraction:
Transcript review warnings): the passages of a transcript a professional
should confirm, found by the llm.classifier model alongside the extraction
and stored with the extraction version.

The suite runs with the review switched off (tests/conftest.py); these tests
switch it on with a FakeLLMProvider on the llm.classifier role."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from arq.connections import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.v1.session_extraction import _to_response
from percival.config import get_settings
from percival.db.session import get_session_factory
from percival.extraction.grounding import CitedSegment
from percival.extraction.jobs import auto_job_id, extract_session
from percival.extraction.models import Extraction
from percival.extraction.service import get_latest_extraction
from percival.extraction.transcript_review import (
    REVIEW_PROMPT,
    TranscriptReviewDraft,
    assemble_review,
)
from percival.fakes.llm_scripts import scripted_consultation_scripts
from percival.llm.base import LLMRefusalError
from percival.llm.fake_provider import DEFAULT_FAKE_PROFILE, FakeLLMProvider, FakeRefusal
from percival.llm.registry import override_llm
from percival.platform.queue import get_arq_pool
from percival.transcripts.service import list_segments
from percival.usage.service import session_usage, usage_summary
from tests.extraction_fakes import (
    draft,
    fact,
    make_session,
    make_tenant,
    make_transcript,
    transcript_result,
)

TEXTS = [
    "Carlos Mendoza, 34 años, ¿correcto?",
    "Sí, 24 horas.",
    "Me duele el tobillo derecho desde ayer.",
]
SEGMENTS = [CitedSegment(id=f"seg-{i}", index=i, text=text) for i, text in enumerate(TEXTS)]


def _issue(
    *cites: int,
    confidence: float = 0.96,
    kind: str = "answer_mismatch",
    message: str = "Confirme la edad: «24 horas» no responde a la pregunta.",
) -> dict[str, Any]:
    return {"cites": list(cites), "kind": kind, "message": message, "confidence": confidence}


def _draft(*issues: dict[str, Any]) -> TranscriptReviewDraft:
    return TranscriptReviewDraft.model_validate({"issues": list(issues)})


# --- assembling the model's answer ---------------------------------------------


def test_citations_become_segment_ids_in_transcript_order() -> None:
    review = assemble_review(_draft(_issue(1, 0, 1)), SEGMENTS, threshold=0.7)
    assert [issue.segment_ids for issue in review.issues] == [["seg-0", "seg-1"]]
    assert review.issues[0].kind == "answer_mismatch"
    assert review.issues[0].confidence == 0.96


def test_warning_below_the_confidence_threshold_is_suppressed() -> None:
    review = assemble_review(
        _draft(_issue(1, confidence=0.69), _issue(2, confidence=0.7)), SEGMENTS, threshold=0.7
    )
    assert [issue.segment_ids for issue in review.issues] == [["seg-2"]]
    assert (review.suppressed_count, review.invalid_count) == (1, 0)


def test_warning_without_a_resolvable_citation_or_a_message_is_dropped() -> None:
    review = assemble_review(
        _draft(_issue(9), _issue(), _issue(1, message="   "), _issue(1, 9)),
        SEGMENTS,
        threshold=0.7,
    )
    assert [issue.segment_ids for issue in review.issues] == [["seg-1"]]
    assert (review.suppressed_count, review.invalid_count) == (0, 3)


def test_confidence_is_clamped_and_warnings_follow_the_transcript() -> None:
    review = assemble_review(
        _draft(_issue(2, confidence=1.7), _issue(0, confidence=0.8), _issue(1, confidence=-0.2)),
        SEGMENTS,
        threshold=0.5,
    )
    assert [(issue.segment_ids, issue.confidence) for issue in review.issues] == [
        (["seg-0"], 0.8),
        (["seg-2"], 1.0),
    ]
    assert review.suppressed_count == 1


async def test_scripted_stand_in_reports_nothing() -> None:
    fake = FakeLLMProvider(scripted_consultation_scripts())
    result = await fake.complete_structured(
        prompt=REVIEW_PROMPT,
        variables={"locale": "es-CL", "segments": "[0] Buenos días."},
        schema=TranscriptReviewDraft,
    )
    assert result.output.issues == []


# --- inside the extraction stage ---------------------------------------------------


@pytest.fixture
async def pool() -> ArqRedis:
    return await get_arq_pool()


@pytest.fixture
def extractor(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeLLMProvider]:
    monkeypatch.setattr(get_settings(), "notes_auto_enabled", False)
    fake = FakeLLMProvider()
    fake.script("clinical.extract", draft(chief_complaint=[fact("dolor de tobillo derecho", 2)]))
    with override_llm(fake, "llm.extractor"):
        yield fake


@pytest.fixture
def classifier(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeLLMProvider]:
    monkeypatch.setattr(get_settings(), "transcript_review_enabled", True)
    fake = FakeLLMProvider()
    with override_llm(fake, "llm.classifier"):
        yield fake


async def _extract(db: AsyncSession, pool: ArqRedis, name: str) -> tuple[str, str, list[str]]:
    """Runs the extraction job on a completed session with TEXTS as its
    transcript; (tenant id, session id, segment ids by index)."""
    tenant = await make_tenant(db, name)
    clinical_session = await make_session(db, tenant.id)
    await db.commit()
    transcript = await make_transcript(db, tenant.id, clinical_session.id, transcript_result(TEXTS))
    segments = await list_segments(db, tenant_id=tenant.id, transcript_id=transcript.id)
    await db.commit()
    job_id = auto_job_id(clinical_session.id)
    ctx: dict[str, Any] = {"job_try": 1, "max_tries": 3, "redis": pool, "job_id": job_id}
    await extract_session(ctx, tenant.id, clinical_session.id, "auto")
    return tenant.id, clinical_session.id, [segment.id for segment in segments]


async def _latest(tenant_id: str, session_id: str) -> Extraction:
    async with get_session_factory()() as db:
        row = await get_latest_extraction(db, tenant_id=tenant_id, session_id=session_id)
        assert row is not None
        return row


async def test_review_is_stored_with_the_extraction_returned_and_metered(
    db_session: AsyncSession,
    pool: ArqRedis,
    extractor: FakeLLMProvider,
    classifier: FakeLLMProvider,
) -> None:
    """Scenario: An answer that does not fit its question."""
    classifier.script(
        REVIEW_PROMPT.name,
        {"issues": [_issue(0, 1), _issue(2, confidence=0.4, kind="unintelligible")]},
    )
    tenant_id, session_id, seg_ids = await _extract(db_session, pool, "review-stored")

    row = await _latest(tenant_id, session_id)
    assert row.status == "completed" and row.fact_count == 1
    review = row.transcript_review
    assert review is not None
    assert review["status"] == "completed" and review["error_code"] is None
    assert review["issues"] == [
        {
            "segment_ids": [seg_ids[0], seg_ids[1]],
            "kind": "answer_mismatch",
            "message": "Confirme la edad: «24 horas» no responde a la pregunta.",
            "confidence": 0.96,
        }
    ]
    assert review["suppressed_count"] == 1
    assert review["confidence_threshold"] == get_settings().transcript_review_confidence_threshold
    assert review["provenance"]["profile_key"] == DEFAULT_FAKE_PROFILE.key
    assert review["provenance"]["prompt_name"] == "transcript.review"

    # The classifier read the same numbered segments as the extractor.
    (call,) = classifier.calls
    assert "[1] Sí, 24 horas." in call.user
    assert len(extractor.calls) == 1

    response = _to_response(row)
    assert response.summary.transcript_issue_count == 1
    assert response.transcript_review is not None
    assert response.transcript_review.issues[0].segment_ids == [seg_ids[0], seg_ids[1]]
    assert response.transcript_review.usage.llm_attempts == 1

    # Usage: the review is a second run of the extraction stage, with its own cost.
    usage = await session_usage(db_session, tenant_id=tenant_id, session_id=session_id)
    assert usage is not None
    assert [run.step for run in usage.extraction] == [None, "transcript_review"]
    assert usage.stages.extraction.runs == 2
    assert usage.stages.extraction.input_tokens == sum(r.input_tokens for r in usage.extraction)
    assert usage.extraction[1].input_tokens == review["usage"]["input_tokens"] > 0

    hour = timedelta(hours=1)
    now = datetime.now(UTC)
    summary = await usage_summary(
        db_session, tenant_id=tenant_id, start=now - hour, end=now + hour
    )
    assert summary.features.extraction == 1
    assert summary.tokens.input == usage.stages.extraction.input_tokens
    assert summary.estimated_cost_usd.extraction == usage.stages.extraction.estimated_cost_usd


async def test_failed_review_never_fails_the_extraction(
    db_session: AsyncSession,
    pool: ArqRedis,
    extractor: FakeLLMProvider,
    classifier: FakeLLMProvider,
) -> None:
    """Scenario: The review cannot be made."""
    classifier.script(REVIEW_PROMPT.name, FakeRefusal())
    tenant_id, session_id, _ = await _extract(db_session, pool, "review-failed")

    row = await _latest(tenant_id, session_id)
    assert row.status == "completed" and row.fact_count == 1
    review = row.transcript_review
    assert review is not None
    assert (review["status"], review["error_code"]) == ("failed", LLMRefusalError.code)
    assert review["issues"] == []

    response = _to_response(row)
    assert response.transcript_review is not None
    assert response.transcript_review.status == "failed"
    assert response.summary.transcript_issue_count == 0

    # A review that returned nothing has no usage to meter.
    usage = await session_usage(db_session, tenant_id=tenant_id, session_id=session_id)
    assert usage is not None
    assert [run.step for run in usage.extraction] == [None]


async def test_review_switched_off_calls_no_model_and_stores_nothing(
    db_session: AsyncSession,
    pool: ArqRedis,
    extractor: FakeLLMProvider,
    classifier: FakeLLMProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "transcript_review_enabled", False)
    tenant_id, session_id, _ = await _extract(db_session, pool, "review-off")

    row = await _latest(tenant_id, session_id)
    assert row.status == "completed"
    assert row.transcript_review is None
    assert classifier.calls == []
    assert _to_response(row).transcript_review is None
