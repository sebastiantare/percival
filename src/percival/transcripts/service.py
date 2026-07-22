"""Transcript persistence service -- the only writer for Transcript /
TranscriptSegment rows (mirrors compliance/audit.py's record_event as the
sole AuditEvent writer)."""

from sqlalchemy.ext.asyncio import AsyncSession

from percival.asr.models import TranscriptResult
from percival.db.repository import TenantScopedRepository
from percival.transcripts.models import Transcript, TranscriptSegment


async def persist_transcript(
    session: AsyncSession, *, tenant_id: str, session_id: str, result: TranscriptResult
) -> Transcript:
    transcript_repo = await TenantScopedRepository.create(session, tenant_id, Transcript)
    transcript = Transcript(
        tenant_id=tenant_id,
        session_id=session_id,
        text=result.text,
        language=result.language,
        duration_seconds=result.duration_seconds,
        provider=result.provider,
        model=result.model,
        locale_pack_used=result.locale_pack_used,
        locale_pack_fallback=result.locale_pack_fallback,
    )
    transcript_repo.add(transcript)
    await session.flush()

    segment_repo = await TenantScopedRepository.create(session, tenant_id, TranscriptSegment)
    for seg in result.segments:
        segment_repo.add(
            TranscriptSegment(
                tenant_id=tenant_id,
                transcript_id=transcript.id,
                index=seg.index,
                text=seg.text,
                start_seconds=seg.start_seconds,
                end_seconds=seg.end_seconds,
                confidence=seg.confidence,
                low_confidence=seg.low_confidence,
                words=[w.model_dump() for w in seg.words],
            )
        )
    await session.flush()
    return transcript


async def get_transcript_by_session(
    session: AsyncSession, *, tenant_id: str, session_id: str
) -> Transcript | None:
    repo = await TenantScopedRepository.create(session, tenant_id, Transcript)
    matches = await repo.list(where=Transcript.session_id == session_id, limit=1)
    return matches[0] if matches else None


async def list_segments(
    session: AsyncSession, *, tenant_id: str, transcript_id: str
) -> list[TranscriptSegment]:
    repo = await TenantScopedRepository.create(session, tenant_id, TranscriptSegment)
    return await repo.list(
        where=TranscriptSegment.transcript_id == transcript_id,
        order_by=TranscriptSegment.index,
    )
