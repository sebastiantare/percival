"""Transcript persistence -- specs/audio-ingestion: task 2.8 (real
Postgres, no mocking the database layer)."""

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.asr.models import TranscriptResult, TranscriptSegment, TranscriptWord
from percival.db.repository import TenantScopedRepository
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant
from percival.transcripts.service import (
    get_or_create_transcript,
    get_transcript_by_session,
    list_segments,
    persist_transcript,
)


async def _make_tenant(session: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    session.add(tenant)
    await session.flush()
    return tenant


async def _make_clinical_session(session: AsyncSession, tenant_id: str) -> ClinicalSession:
    repo = await TenantScopedRepository.create(session, tenant_id, ClinicalSession)
    clinical_session = ClinicalSession(
        tenant_id=tenant_id,
        professional_ref="dr-transcript-test",
        mode="remote",
        locale="es-CL",
        status=SessionStatus.PROCESSING.value,
    )
    repo.add(clinical_session)
    await session.flush()
    return clinical_session


def _sample_result() -> TranscriptResult:
    return TranscriptResult(
        text="hola mundo adios",
        language="es",
        duration_seconds=2.5,
        provider="openai",
        model="whisper-1",
        segments=[
            TranscriptSegment(
                index=0,
                text="hola mundo",
                start_seconds=0.0,
                end_seconds=1.5,
                words=[
                    TranscriptWord(text="hola", start_seconds=0.0, end_seconds=0.5),
                    TranscriptWord(text="mundo", start_seconds=0.5, end_seconds=1.5),
                ],
                confidence=0.9,
                low_confidence=False,
            ),
            TranscriptSegment(
                index=1,
                text="adios",
                start_seconds=1.5,
                end_seconds=2.5,
                words=[TranscriptWord(text="adios", start_seconds=1.5, end_seconds=2.5)],
                confidence=None,
                low_confidence=True,
            ),
        ],
    )


async def test_persist_and_read_back_transcript(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "transcript-roundtrip")
    clinical_session = await _make_clinical_session(db_session, tenant.id)
    await db_session.commit()

    transcript = await persist_transcript(
        db_session, tenant_id=tenant.id, session_id=clinical_session.id, result=_sample_result()
    )
    await db_session.commit()

    fetched = await get_transcript_by_session(
        db_session, tenant_id=tenant.id, session_id=clinical_session.id
    )
    assert fetched is not None
    assert fetched.id == transcript.id
    assert fetched.text == "hola mundo adios"

    segments = await list_segments(db_session, tenant_id=tenant.id, transcript_id=transcript.id)
    assert [s.index for s in segments] == [0, 1]
    assert segments[0].words == [
        {"text": "hola", "start_seconds": 0.0, "end_seconds": 0.5},
        {"text": "mundo", "start_seconds": 0.5, "end_seconds": 1.5},
    ]
    assert segments[1].low_confidence is True
    assert segments[1].confidence is None


async def test_get_transcript_by_session_returns_none_when_missing(
    db_session: AsyncSession,
) -> None:
    tenant = await _make_tenant(db_session, "transcript-missing")
    await db_session.commit()

    fetched = await get_transcript_by_session(
        db_session, tenant_id=tenant.id, session_id="no-such-session"
    )
    assert fetched is None


async def test_transcript_isolated_across_tenants(db_session: AsyncSession) -> None:
    tenant_a = await _make_tenant(db_session, "transcript-tenant-a")
    tenant_b = await _make_tenant(db_session, "transcript-tenant-b")
    clinical_session = await _make_clinical_session(db_session, tenant_a.id)
    await db_session.commit()

    await persist_transcript(
        db_session,
        tenant_id=tenant_a.id,
        session_id=clinical_session.id,
        result=_sample_result(),
    )
    await db_session.commit()

    fetched = await get_transcript_by_session(
        db_session, tenant_id=tenant_b.id, session_id=clinical_session.id
    )
    assert fetched is None


async def test_timing_source_is_persisted(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "transcript-timing-estimated")
    clinical_session = await _make_clinical_session(db_session, tenant.id)
    await db_session.commit()

    result = _sample_result().model_copy(update={"timing_source": "estimated"})
    await persist_transcript(
        db_session, tenant_id=tenant.id, session_id=clinical_session.id, result=result
    )
    await db_session.commit()

    fetched = await get_transcript_by_session(
        db_session, tenant_id=tenant.id, session_id=clinical_session.id
    )
    assert fetched is not None
    assert fetched.timing_source == "estimated"


async def test_timing_source_defaults_to_provider(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "transcript-timing-default")
    clinical_session = await _make_clinical_session(db_session, tenant.id)
    await db_session.commit()

    transcript = await persist_transcript(
        db_session, tenant_id=tenant.id, session_id=clinical_session.id, result=_sample_result()
    )
    await db_session.commit()

    assert transcript.timing_source == "provider"


async def test_realtime_transcript_records_audio_clock(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "transcript-timing-realtime")
    clinical_session = await _make_clinical_session(db_session, tenant.id)
    await db_session.commit()

    await get_or_create_transcript(
        db_session,
        tenant_id=tenant.id,
        session_id=clinical_session.id,
        provider="test-realtime",
        model="test-model",
        timing_source="audio_clock",
    )
    await db_session.commit()

    fetched = await get_transcript_by_session(
        db_session, tenant_id=tenant.id, session_id=clinical_session.id
    )
    assert fetched is not None
    assert fetched.timing_source == "audio_clock"


async def test_transcript_api_exposes_timing_source(db_session: AsyncSession) -> None:
    tenant = await _make_tenant(db_session, "transcript-timing-api")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:read"])
    clinical_session = await _make_clinical_session(db_session, tenant.id)
    await db_session.commit()

    result = _sample_result().model_copy(update={"timing_source": "estimated"})
    await persist_transcript(
        db_session, tenant_id=tenant.id, session_id=clinical_session.id, result=result
    )
    await db_session.commit()

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(
            f"/v1/sessions/{clinical_session.id}/transcript",
            headers={"Authorization": f"Bearer {issued.raw_key}"},
        )

    assert resp.status_code == 200
    assert resp.json()["timing_source"] == "estimated"
