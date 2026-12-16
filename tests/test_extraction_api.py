"""Extraction API (api/v1/session_extraction.py) -- latest / specific version,
version list, re-run, tenant isolation (404, never 403), scopes. Versions are
produced by running the real stage with the fake LLM backend."""

from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from arq.connections import ArqRedis
from arq.constants import default_queue_name, job_key_prefix
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.v1 import session_extraction
from percival.app import create_app
from percival.compliance.audit import list_recent
from percival.extraction.draft import EXTRACT_PROMPT
from percival.extraction.jobs import auto_job_id, extract_session, rerun_job_id
from percival.ingestion.models import SessionStatus
from percival.llm.base import LLMRefusalError
from percival.llm.fake_provider import FakeLLMProvider, FakeRefusal
from percival.llm.registry import override_llm
from percival.platform.auth import issue_api_key
from percival.platform.queue import get_arq_pool
from percival.transcripts.service import list_segments
from tests.extraction_fakes import (
    allergy,
    blood_pressure,
    draft,
    fact,
    make_session,
    make_tenant,
    make_transcript,
    medication,
    purge_extraction_dead_letters,
    transcript_result,
)

PROMPT_NAME = "clinical.extract"
TEXTS = [
    "Buenas tardes. ¿Alergias?",
    "Sí, a la penicilina.",
    "Tomo levotiroxina, no recuerdo la dosis.",
    "Su presión es 117/82.",
]


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def pool() -> ArqRedis:
    return await get_arq_pool()


@pytest.fixture
def fake_llm() -> Iterator[FakeLLMProvider]:
    fake = FakeLLMProvider()
    fake.script(
        PROMPT_NAME,
        draft(
            allergies=[allergy(fact("penicilina", 1))],
            current_medications=[medication(fact("levotiroxina", 2))],
            vital_signs={"blood_pressure": [blood_pressure(117, 82, 3)]},
        ),
    )
    with override_llm(fake, "llm.extractor"):
        yield fake


class _Setup:
    def __init__(self, tenant_id: str, session_id: str, headers: dict[str, str]) -> None:
        self.tenant_id = tenant_id
        self.session_id = session_id
        self.headers = headers

    @property
    def base(self) -> str:
        return f"/v1/sessions/{self.session_id}/extraction"


async def _setup(
    db: AsyncSession,
    name: str,
    *,
    scopes: list[str] | None = None,
    status: SessionStatus = SessionStatus.COMPLETED,
    with_transcript: bool = True,
) -> _Setup:
    tenant = await make_tenant(db, name)
    issued = await issue_api_key(
        db, tenant_id=tenant.id, scopes=scopes or ["sessions:read", "sessions:write"]
    )
    clinical_session = await make_session(db, tenant.id, status=status)
    await db.commit()
    if with_transcript:
        await make_transcript(db, tenant.id, clinical_session.id, transcript_result(TEXTS))
    return _Setup(tenant.id, clinical_session.id, {"Authorization": f"Bearer {issued.raw_key}"})


async def _extract(pool: ArqRedis, setup: _Setup, trigger: str = "auto") -> None:
    job_id = auto_job_id(setup.session_id) if trigger == "auto" else rerun_job_id(setup.session_id)
    ctx: dict[str, Any] = {"job_try": 1, "max_tries": 3, "redis": pool, "job_id": job_id}
    await extract_session(ctx, setup.tenant_id, setup.session_id, trigger)  # type: ignore[arg-type]


async def test_get_latest_extraction(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    setup = await _setup(db_session, "extraction-api-latest")
    await _extract(pool, setup)

    resp = await client.get(setup.base, headers=setup.headers)

    assert resp.status_code == 200
    body = resp.json()
    assert (body["version"], body["status"], body["trigger"]) == (1, "completed", "auto")
    assert body["summary"] == {
        "fact_count": 3,
        "needs_review_count": 0,
        "dropped_count": 0,
        "overall_confidence": 0.9,
        "transcript_issue_count": 0,
    }
    # No transcript review under test (tests/conftest.py switches it off):
    # like every absent value, the key is left out of the response.
    assert "transcript_review" not in body
    assert body["provenance"] == {
        "provider": "fake",
        "model": "fake-scripted",
        "requested_model": "fake-scripted",
        "profile_key": "fake/scripted",
        "prompt_name": PROMPT_NAME,
        "prompt_version": EXTRACT_PROMPT.version,
    }
    assert body["usage"]["input_tokens"] > 0 and body["usage"]["llm_attempts"] == 1
    assert body["dropped_facts"] == []
    assert "error_code" not in body
    payload = body["payload"]
    assert payload["vital_signs"]["blood_pressure"][0]["value"] == {
        "systolic": 117,
        "diastolic": 82,
        "unit": "mmHg",
    }
    # Absent information is an absent field.
    assert "chief_complaint" not in payload
    assert "dose" not in payload["current_medications"][0]


async def test_allergy_spans_resolve_to_transcript_segments(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    """Scenario: Traceable allergy -- the API can return the cited segments."""
    setup = await _setup(db_session, "extraction-api-trace")
    await _extract(pool, setup)

    extraction = (await client.get(setup.base, headers=setup.headers)).json()
    transcript = (
        await client.get(f"/v1/sessions/{setup.session_id}/transcript", headers=setup.headers)
    ).json()

    segments = {s["id"]: s for s in transcript["segments"]}
    spans = extraction["payload"]["allergies"][0]["substance"]["spans"]
    assert spans and all(span in segments for span in spans)
    assert "penicilina" in segments[spans[0]]["text"]


async def test_versions_and_specific_version(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    setup = await _setup(db_session, "extraction-api-versions")
    await _extract(pool, setup)
    fake_llm.script(PROMPT_NAME, draft(allergies=[allergy(fact("penicilina", 1))]))
    await _extract(pool, setup, trigger="rerun")

    versions = (await client.get(f"{setup.base}/versions", headers=setup.headers)).json()
    assert versions["session_id"] == setup.session_id
    assert [
        (v["version"], v["trigger"], v["summary"]["fact_count"]) for v in versions["versions"]
    ] == [
        (1, "auto", 3),
        (2, "rerun", 1),
    ]
    assert "payload" not in versions["versions"][0]

    latest = (await client.get(setup.base, headers=setup.headers)).json()
    first = (await client.get(f"{setup.base}?version=1", headers=setup.headers)).json()
    assert latest["version"] == 2 and latest["summary"]["fact_count"] == 1
    assert first["version"] == 1 and first["summary"]["fact_count"] == 3

    missing = await client.get(f"{setup.base}?version=7", headers=setup.headers)
    assert missing.status_code == 404
    invalid = await client.get(f"{setup.base}?version=0", headers=setup.headers)
    assert invalid.status_code == 422


async def test_failed_version_is_returned_without_payload(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    fake_llm: FakeLLMProvider,
) -> None:
    setup = await _setup(db_session, "extraction-api-failed")
    fake_llm.script(PROMPT_NAME, FakeRefusal())
    with pytest.raises(LLMRefusalError):
        await _extract(pool, setup)
    assert [e["tenant_id"] for e in await purge_extraction_dead_letters(pool)] == [setup.tenant_id]

    body = (await client.get(setup.base, headers=setup.headers)).json()
    assert (body["status"], body["error_code"]) == ("failed", "llm_refusal")
    assert "payload" not in body


async def test_no_extraction_yet_is_404(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    setup = await _setup(db_session, "extraction-api-none")

    resp = await client.get(setup.base, headers=setup.headers)
    assert resp.status_code == 404
    versions = await client.get(f"{setup.base}/versions", headers=setup.headers)
    assert versions.status_code == 200 and versions.json()["versions"] == []


async def test_other_tenants_session_is_404_not_403(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider
) -> None:
    owner = await _setup(db_session, "extraction-api-owner")
    await _extract(pool, owner)
    intruder = await _setup(db_session, "extraction-api-intruder")

    for method, path in (
        ("GET", owner.base),
        ("GET", f"{owner.base}?version=1"),
        ("GET", f"{owner.base}/versions"),
        ("POST", f"{owner.base}/rerun"),
    ):
        resp = await client.request(method, path, headers=intruder.headers)
        assert resp.status_code == 404, (method, path)
        assert resp.json()["error"]["code"] == "not_found"


async def test_scopes_are_enforced(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    read_only = await _setup(db_session, "extraction-api-readonly", scopes=["sessions:read"])
    no_sessions = await _setup(db_session, "extraction-api-noscope", scopes=["audit:read"])

    rerun = await client.post(f"{read_only.base}/rerun", headers=read_only.headers)
    assert rerun.status_code == 403
    get = await client.get(no_sessions.base, headers=no_sessions.headers)
    assert get.status_code == 403


async def test_rerun_queues_a_job_and_audits(
    client: httpx.AsyncClient, db_session: AsyncSession, pool: ArqRedis
) -> None:
    setup = await _setup(db_session, "extraction-api-rerun")

    resp = await client.post(f"{setup.base}/rerun", headers=setup.headers)

    assert resp.status_code == 202
    body = resp.json()
    assert body["session_id"] == setup.session_id and body["status"] == "queued"
    job_id = body["job_id"]
    assert job_id.startswith(f"extract:{setup.session_id}:rerun:")
    try:
        assert await pool.exists(job_key_prefix + job_id) == 1
    finally:
        await pool.delete(job_key_prefix + job_id)
        await pool.zrem(default_queue_name, job_id)

    events = await list_recent(db_session, tenant_id=setup.tenant_id)
    rerun_events = [e for e in events if e.action == "extraction.rerun_requested"]
    assert len(rerun_events) == 1 and rerun_events[0].resource_id == setup.session_id
    assert rerun_events[0].actor_id is not None
    assert (rerun_events[0].details or {})["job_id"] == job_id


async def test_rerun_with_the_queue_down_is_503_and_audited(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audit record is committed before the enqueue; a queue failure
    after it is audited too, and answered 503 (nothing was queued)."""

    async def broken_enqueue(*args: Any, **kwargs: Any) -> str:
        raise ConnectionError("redis is down (test)")

    monkeypatch.setattr(session_extraction, "enqueue_extraction", broken_enqueue)
    setup = await _setup(db_session, "extraction-api-rerun-queue-down")

    resp = await client.post(f"{setup.base}/rerun", headers=setup.headers)

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "service_unavailable"
    events = await list_recent(db_session, tenant_id=setup.tenant_id)
    (requested,) = [e for e in events if e.action == "extraction.rerun_requested"]
    (failed,) = [e for e in events if e.action == "extraction.enqueue_failed"]
    assert (failed.details or {}) == {
        "job_id": (requested.details or {})["job_id"],
        "error": "ConnectionError",
    }


async def test_rerun_requires_a_completed_session_with_a_transcript(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    processing = await _setup(
        db_session, "extraction-api-processing", status=SessionStatus.PROCESSING
    )
    no_transcript = await _setup(db_session, "extraction-api-notranscript", with_transcript=False)

    first = await client.post(f"{processing.base}/rerun", headers=processing.headers)
    assert first.status_code == 409
    assert first.json()["error"]["details"]["current_status"] == "processing"
    second = await client.post(f"{no_transcript.base}/rerun", headers=no_transcript.headers)
    assert second.status_code == 409


async def test_payload_span_ids_are_segment_ids(
    db_session: AsyncSession, pool: ArqRedis, fake_llm: FakeLLMProvider, client: httpx.AsyncClient
) -> None:
    setup = await _setup(db_session, "extraction-api-spans")
    await _extract(pool, setup)
    body = (await client.get(setup.base, headers=setup.headers)).json()

    transcript_id = body["transcript_id"]
    segment_ids = {
        s.id
        for s in await list_segments(
            db_session, tenant_id=setup.tenant_id, transcript_id=transcript_id
        )
    }
    bp_spans = body["payload"]["vital_signs"]["blood_pressure"][0]["spans"]
    assert set(bp_spans) <= segment_ids
