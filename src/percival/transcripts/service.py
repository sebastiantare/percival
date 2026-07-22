"""Transcript persistence service -- the only writer for Transcript /
TranscriptSegment rows (mirrors compliance/audit.py's record_event as the
sole AuditEvent writer)."""

from sqlalchemy.ext.asyncio import AsyncSession

from percival.asr.models import TranscriptResult
from percival.asr.models import TranscriptSegment as AsrTranscriptSegment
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


async def get_or_create_transcript(
    session: AsyncSession,
    *,
    tenant_id: str,
    session_id: str,
    provider: str,
    model: str,
    language: str | None = None,
    locale_pack_used: str | None = None,
    locale_pack_fallback: bool = False,
) -> Transcript:
    """For the realtime streaming path (specs/transcription: Streaming
    transcription with interim results), where segments finalize one at a
    time rather than all at once -- unlike persist_transcript's single-shot
    batch write, this lets append_segment() build up a Transcript row
    incrementally across the life of a connection (and across a
    disconnect/reconnect cycle, since it's looked up by session_id, not
    held in the caller's memory)."""
    existing = await get_transcript_by_session(session, tenant_id=tenant_id, session_id=session_id)
    if existing is not None:
        return existing

    repo = await TenantScopedRepository.create(session, tenant_id, Transcript)
    transcript = Transcript(
        tenant_id=tenant_id,
        session_id=session_id,
        text="",
        language=language,
        duration_seconds=None,
        provider=provider,
        model=model,
        locale_pack_used=locale_pack_used,
        locale_pack_fallback=locale_pack_fallback,
    )
    repo.add(transcript)
    await session.flush()
    return transcript


async def append_segment(
    session: AsyncSession, *, tenant_id: str, transcript: Transcript, segment: AsrTranscriptSegment
) -> TranscriptSegment:
    existing = await list_segments(session, tenant_id=tenant_id, transcript_id=transcript.id)

    segment_repo = await TenantScopedRepository.create(session, tenant_id, TranscriptSegment)
    row = TranscriptSegment(
        tenant_id=tenant_id,
        transcript_id=transcript.id,
        index=len(existing),
        text=segment.text,
        start_seconds=segment.start_seconds,
        end_seconds=segment.end_seconds,
        confidence=segment.confidence,
        low_confidence=segment.low_confidence,
        words=[w.model_dump() for w in segment.words],
    )
    segment_repo.add(row)

    transcript.text = f"{transcript.text} {segment.text}".strip()
    transcript.duration_seconds = segment.end_seconds

    await session.flush()
    return row


async def list_segments(
    session: AsyncSession, *, tenant_id: str, transcript_id: str
) -> list[TranscriptSegment]:
    repo = await TenantScopedRepository.create(session, tenant_id, TranscriptSegment)
    return await repo.list(
        where=TranscriptSegment.transcript_id == transcript_id,
        order_by=TranscriptSegment.index,
    )
