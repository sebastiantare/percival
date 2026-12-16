"""Transcript persistence service -- the only writer for Transcript /
TranscriptSegment rows (mirrors compliance/audit.py's record_event as the
sole AuditEvent writer).

A session can have more than one Transcript row: re-transcription is meant
to add a new row, never to rewrite one (transcripts/models.py), so there is
deliberately no uniqueness constraint on session_id. Readers therefore take
the *latest* row (get_transcript_by_session), and the realtime path's
create-or-get and append are serialized per session with a transaction-
scoped Postgres advisory lock (session_lock): two WebSocket connections of
one session overlapping across a reconnect cannot create two transcripts or
give two segments the same index."""

import hashlib

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from percival.asr.models import TimingSource, TranscriptResult
from percival.asr.models import TranscriptSegment as AsrTranscriptSegment
from percival.db.repository import TenantScopedRepository
from percival.transcripts.models import Transcript, TranscriptSegment

_LOCK_NAMESPACE = "percival.transcript:"


def session_lock_key(session_id: str) -> int:
    """A stable signed 64-bit advisory-lock key for one session's transcript
    writes (Python's hash() is salted per process, so it cannot be used)."""
    digest = hashlib.sha256(f"{_LOCK_NAMESPACE}{session_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def session_lock(session: AsyncSession, session_id: str) -> None:
    """Takes the session's transcript-write lock until the end of the
    caller's transaction (pg_advisory_xact_lock: released on commit or
    rollback, never leaked to the next user of the pooled connection)."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": session_lock_key(session_id)}
    )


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
        timing_source=result.timing_source,
        profile_key=result.profile_key,
        price_per_minute_usd=result.price_per_minute_usd,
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
    """The session's latest transcript (newest created_at; the ULID id, which
    is time-ordered, breaks a tie), or None."""
    repo = await TenantScopedRepository.create(session, tenant_id, Transcript)
    matches = await repo.list(
        where=Transcript.session_id == session_id,
        order_by=(Transcript.created_at.desc(), Transcript.id.desc()),
        limit=1,
    )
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
    timing_source: TimingSource = "audio_clock",
    profile_key: str | None = None,
    price_per_minute_usd: float | None = None,
) -> Transcript:
    """For the realtime streaming path (specs/transcription: Streaming
    transcription with interim results), where segments finalize one at a
    time rather than all at once -- unlike persist_transcript's single-shot
    batch write, this lets append_segment() build up a Transcript row
    incrementally across the life of a connection (and across a
    disconnect/reconnect cycle, since it's looked up by session_id, not
    held in the caller's memory).

    Safe under concurrency: when no transcript exists yet, the session lock
    is taken and the lookup repeated before creating one, so a second
    connection creating at the same moment waits and then finds the first
    one's row (READ COMMITTED: the repeated lookup sees the other
    transaction's commit). The caller must commit to release the lock."""
    existing = await get_transcript_by_session(session, tenant_id=tenant_id, session_id=session_id)
    if existing is not None:
        return existing

    await session_lock(session, session_id)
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
        timing_source=timing_source,
        profile_key=profile_key,
        price_per_minute_usd=price_per_minute_usd,
    )
    repo.add(transcript)
    await session.flush()
    return transcript


async def append_segment(
    session: AsyncSession, *, tenant_id: str, transcript: Transcript, segment: AsrTranscriptSegment
) -> TranscriptSegment:
    """Appends one finalized segment with the next index. A constant number
    of statements however long the transcript is: the session lock, the
    current maximum index, a refresh of the transcript's running text, the
    insert and the update. The lock (held until the caller commits) makes
    the index and the running text safe against a concurrent appender."""
    await session_lock(session, transcript.session_id)
    segment_repo = await TenantScopedRepository.create(session, tenant_id, TranscriptSegment)
    last_index = await session.scalar(
        select(func.max(TranscriptSegment.index)).where(
            TranscriptSegment.tenant_id == tenant_id,
            TranscriptSegment.transcript_id == transcript.id,
        )
    )
    # Another connection may have appended since this object was loaded.
    await session.refresh(transcript, attribute_names=["text", "duration_seconds"])

    row = TranscriptSegment(
        tenant_id=tenant_id,
        transcript_id=transcript.id,
        index=0 if last_index is None else last_index + 1,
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


async def count_segments(session: AsyncSession, *, tenant_id: str, transcript_id: str) -> int:
    await TenantScopedRepository.create(session, tenant_id, TranscriptSegment)  # RLS GUC
    count = await session.scalar(
        select(func.count())
        .select_from(TranscriptSegment)
        .where(
            TranscriptSegment.tenant_id == tenant_id,
            TranscriptSegment.transcript_id == transcript_id,
        )
    )
    return int(count or 0)
