"""Transcript persistence -- specs/audio-ingestion: task 2.8 (real
Postgres, no mocking the database layer)."""

from sqlalchemy.ext.asyncio import AsyncSession

from percival.asr.models import TranscriptResult, TranscriptSegment, TranscriptWord
from percival.db.repository import TenantScopedRepository
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
from percival.platform.models import Tenant
from percival.transcripts.service import (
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
