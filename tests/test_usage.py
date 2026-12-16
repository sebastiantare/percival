"""Usage metering (usage/service.py, api/v1/usage.py): per-session and
per-period usage derived from the stored artifacts, priced from the list
prices recorded with each one. The stages run for real with fake LLMs given
priced profiles and fixed token counts, so the cost arithmetic is checked
against hand-computed numbers."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.db.session import get_session_factory
from percival.extraction.jobs import extract_session, rerun_job_id
from percival.extraction.service import get_latest_extraction
from percival.llm.base import LLMUsage
from percival.llm.fake_provider import DEFAULT_FAKE_PROFILE, FakeLLMProvider
from percival.llm.registry import override_llm
from percival.notes.jobs import generate_note, request_job_id
from percival.platform.auth import issue_api_key
from percival.platform.queue import get_arq_pool
from percival.usage.service import current_month, transcript_cost
from tests.extraction_fakes import make_session, make_tenant, make_transcript, transcript_result
from tests.notes_fakes import CONSULTATION, consultation_draft, soap_draft

# $2 / $10 per million tokens in / out; cache reads at the default 0.1x.
PRICED = DEFAULT_FAKE_PROFILE.model_copy(
    update={"key": "test/priced", "price_in_per_mtok_usd": 2.0, "price_out_per_mtok_usd": 10.0}
)
EXTRACTION_USAGE = LLMUsage(input_tokens=1000, output_tokens=500)
NOTE_USAGE = LLMUsage(input_tokens=2000, output_tokens=800, cache_read_input_tokens=1000)
# 150 s at $0.006/min; 1000x2 + 500x10; 2000x2 + 800x10 + 1000x0.2 (per million).
TRANSCRIPT_COST = 0.015
EXTRACTION_COST = 0.007
NOTE_COST = 0.0122


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _priced_consultation(db: AsyncSession, tenant_id: str) -> str:
    """A completed session with a priced transcript, one extraction version
    and one note, each produced by the real stage."""
    clinical_session = await make_session(db, tenant_id)
    await db.commit()
    result = transcript_result(list(CONSULTATION)).model_copy(
        update={
            "duration_seconds": 150.0,
            "profile_key": "openai/whisper-1",
            "price_per_minute_usd": 0.006,
        }
    )
    await make_transcript(db, tenant_id, clinical_session.id, result)
    pool = await get_arq_pool()

    extractor = FakeLLMProvider(
        {"clinical.extract": consultation_draft()}, profile=PRICED, usage=EXTRACTION_USAGE
    )
    with override_llm(extractor, "llm.extractor"):
        await extract_session(
            {
                "job_try": 1,
                "max_tries": 3,
                "redis": pool,
                "job_id": rerun_job_id(clinical_session.id),
            },
            tenant_id,
            clinical_session.id,
            "rerun",
        )
    async with get_session_factory()() as fresh:
        extraction = await get_latest_extraction(
            fresh, tenant_id=tenant_id, session_id=clinical_session.id
        )
    assert extraction is not None and extraction.status == "completed"

    note_model = FakeLLMProvider({"clinical.note": soap_draft()}, profile=PRICED, usage=NOTE_USAGE)
    with override_llm(note_model, "llm.notes"):
        await generate_note(
            {
                "job_try": 1,
                "max_tries": 3,
                "redis": pool,
                "job_id": request_job_id(clinical_session.id),
            },
            tenant_id,
            clinical_session.id,
            extraction.id,
            "soap",
            "request",
        )
    return clinical_session.id


async def _key(db: AsyncSession, tenant_id: str, *scopes: str) -> dict[str, str]:
    issued = await issue_api_key(db, tenant_id=tenant_id, scopes=list(scopes))
    await db.commit()
    return {"Authorization": f"Bearer {issued.raw_key}"}


def test_transcript_cost_is_minutes_times_the_recorded_price() -> None:
    assert transcript_cost(150.0, 0.006) == pytest.approx(0.015)
    assert transcript_cost(None, 0.006) is None
    assert transcript_cost(150.0, None) is None


def test_current_month_wraps_the_year() -> None:
    start, end = current_month(datetime(2026, 12, 31, 23, 59, tzinfo=UTC))
    assert (start, end) == (datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))


async def test_session_usage_breaks_down_every_stage_with_estimated_cost(
    db_session: AsyncSession, client: httpx.AsyncClient
) -> None:
    tenant = await make_tenant(db_session, "usage-session")
    session_id = await _priced_consultation(db_session, tenant.id)
    headers = await _key(db_session, tenant.id, "usage:read")

    resp = await client.get(f"/v1/sessions/{session_id}/usage", headers=headers)

    assert resp.status_code == 200, resp.text
    usage = resp.json()
    assert (usage["estimate"], usage["currency"], usage["session_status"]) == (
        True,
        "USD",
        "completed",
    )
    assert "list prices" in usage["pricing"]
    (asr,) = usage["transcription"]
    assert (asr["profile_key"], asr["audio_seconds"], asr["audio_minutes"]) == (
        "openai/whisper-1",
        150.0,
        2.5,
    )
    assert asr["price_per_minute_usd"] == 0.006
    assert asr["estimated_cost_usd"] == pytest.approx(TRANSCRIPT_COST)
    (extraction,) = usage["extraction"]
    assert (extraction["input_tokens"], extraction["output_tokens"]) == (1000, 500)
    assert extraction["model_called"] is True and extraction["profile_key"] == "test/priced"
    assert extraction["estimated_cost_usd"] == pytest.approx(EXTRACTION_COST)
    (note,) = usage["notes"]
    assert (note["lens"], note["status"], note["version"]) == ("soap", "draft", 1)
    assert note["cache_read_input_tokens"] == 1000
    assert note["estimated_cost_usd"] == pytest.approx(NOTE_COST)

    stages = usage["stages"]
    assert stages["transcription"]["estimated_cost_usd"] == pytest.approx(TRANSCRIPT_COST)
    assert stages["extraction"]["runs"] == 1 and stages["notes"]["runs"] == 1
    total = usage["total"]
    assert total["runs"] == 3
    assert total["estimated_cost_usd"] == pytest.approx(
        TRANSCRIPT_COST + EXTRACTION_COST + NOTE_COST
    )
    assert (total["input_tokens"], total["output_tokens"]) == (3000, 1300)
    assert total["audio_minutes"] == 2.5 and total["unpriced_runs"] == 0


async def test_an_unpriced_transcript_is_counted_but_never_priced_by_guessing(
    db_session: AsyncSession, client: httpx.AsyncClient
) -> None:
    tenant = await make_tenant(db_session, "usage-unpriced")
    clinical_session = await make_session(db_session, tenant.id)
    await db_session.commit()
    # As written before profile_key / price were recorded.
    await make_transcript(db_session, tenant.id, clinical_session.id, transcript_result(["hola"]))
    headers = await _key(db_session, tenant.id, "usage:read")

    usage = (
        await client.get(f"/v1/sessions/{clinical_session.id}/usage", headers=headers)
    ).json()

    (asr,) = usage["transcription"]
    assert (asr["priced"], asr["estimated_cost_usd"], asr["profile_key"]) == (False, None, None)
    assert usage["total"]["unpriced_runs"] == 1
    assert usage["total"]["estimated_cost_usd"] == 0.0
    assert usage["total"]["audio_seconds"] == 2.0


async def test_period_summary_counts_consultations_minutes_tokens_cost_and_features(
    db_session: AsyncSession, client: httpx.AsyncClient
) -> None:
    tenant = await make_tenant(db_session, "usage-period")
    await _priced_consultation(db_session, tenant.id)
    unpriced = await make_session(db_session, tenant.id)
    await db_session.commit()
    await make_transcript(
        db_session, tenant.id, unpriced.id, transcript_result(["uno", "dos", "tres"])
    )
    headers = await _key(db_session, tenant.id, "usage:read")
    today = datetime.now(UTC).date()

    resp = await client.get(
        f"/v1/usage?from={today.isoformat()}&to={(today + timedelta(days=1)).isoformat()}",
        headers=headers,
    )

    assert resp.status_code == 200, resp.text
    summary = resp.json()
    assert summary["estimate"] is True and summary["currency"] == "USD"
    assert summary["period_start"].startswith(today.isoformat())
    assert summary["consultations"] == 2
    assert summary["audio_seconds"] == 156.0  # 150 + 3 x 2 s
    assert summary["tokens"] == {
        "input": 3000,
        "output": 1300,
        "cache_read_input": 1000,
        "cache_creation_input": 0,
    }
    cost = summary["estimated_cost_usd"]
    assert cost["transcription"] == pytest.approx(TRANSCRIPT_COST)
    assert cost["extraction"] == pytest.approx(EXTRACTION_COST)
    assert cost["notes"] == pytest.approx(NOTE_COST)
    assert cost["total"] == pytest.approx(TRANSCRIPT_COST + EXTRACTION_COST + NOTE_COST)
    assert summary["features"] == {
        "transcription": 2,
        "extraction": 1,
        "extraction_failed": 0,
        "note_generated": 1,
        "note_signed": 0,
        "template_output": 0,
    }
    assert summary["unpriced"] == {
        "transcription": 1,
        "extraction": 0,
        "notes": 0,
        "templates": 0,
    }

    # Default period: the current UTC month.
    default = (await client.get("/v1/usage", headers=headers)).json()
    assert default["consultations"] == 2

    # A period with nothing in it.
    later = today + timedelta(days=10)
    empty = (
        await client.get(
            f"/v1/usage?from={later.isoformat()}&to={(later + timedelta(days=1)).isoformat()}",
            headers=headers,
        )
    ).json()
    assert empty["consultations"] == 0
    assert (empty["audio_seconds"], empty["estimated_cost_usd"]["total"]) == (0.0, 0.0)


async def test_period_must_be_well_formed(
    db_session: AsyncSession, client: httpx.AsyncClient
) -> None:
    tenant = await make_tenant(db_session, "usage-bad-period")
    headers = await _key(db_session, tenant.id, "usage:read")

    resp = await client.get("/v1/usage?from=2026-11-10&to=2026-11-10", headers=headers)

    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_failed"


async def test_usage_needs_its_scope_and_never_crosses_tenants(
    db_session: AsyncSession, client: httpx.AsyncClient
) -> None:
    owner = await make_tenant(db_session, "usage-owner")
    clinical_session = await make_session(db_session, owner.id)
    await db_session.commit()
    await make_transcript(db_session, owner.id, clinical_session.id, transcript_result(["hola"]))
    clinical_only = await _key(db_session, owner.id, "sessions:read", "sessions:write")
    other = await make_tenant(db_session, "usage-other")
    other_headers = await _key(db_session, other.id, "usage:read")

    for path in (f"/v1/sessions/{clinical_session.id}/usage", "/v1/usage"):
        assert (await client.get(path, headers=clinical_only)).status_code == 403

    # Another tenant's session is a 404, never a 403...
    resp = await client.get(f"/v1/sessions/{clinical_session.id}/usage", headers=other_headers)
    assert resp.status_code == 404
    assert (await client.get("/v1/sessions/nope/usage", headers=other_headers)).status_code == 404
    # ...and its usage is not in theirs.
    assert (await client.get("/v1/usage", headers=other_headers)).json()["consultations"] == 0
