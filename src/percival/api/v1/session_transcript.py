"""Transcript read API -- specs/audio-ingestion: task 2.8 transcript
persistence, read side."""

from typing import Annotated, cast

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.api.deps import require_scope
from percival.asr.models import TimingSource
from percival.compliance.audit import record_read
from percival.db.session import get_db
from percival.errors import NotFoundError
from percival.platform.auth import TenantContext
from percival.transcripts.models import TranscriptSegment
from percival.transcripts.service import get_transcript_by_session, list_segments

session_transcript_router = APIRouter(prefix="/sessions", tags=["sessions"])


class TranscriptSegmentResponse(BaseModel):
    id: str
    index: int
    text: str
    start_seconds: float
    end_seconds: float
    speaker_label: str | None
    confidence: float | None
    low_confidence: bool

    @classmethod
    def from_model(cls, segment: TranscriptSegment) -> "TranscriptSegmentResponse":
        return cls(
            id=segment.id,
            index=segment.index,
            text=segment.text,
            start_seconds=segment.start_seconds,
            end_seconds=segment.end_seconds,
            speaker_label=segment.speaker_label,
            confidence=segment.confidence,
            low_confidence=segment.low_confidence,
        )


class TranscriptResponse(BaseModel):
    id: str
    session_id: str
    text: str
    language: str | None
    duration_seconds: float | None
    provider: str
    model: str
    locale_pack_used: str | None
    locale_pack_fallback: bool
    segments: list[TranscriptSegmentResponse]
    # Added 2026-11-22 (additive, hence the default): where segment
    # start/end times came from -- "provider" (the ASR provider's own
    # timestamps), "audio_clock" (live stream, Percival's count of audio
    # seconds per turn) or "estimated" (text-only transcription; sentence
    # timings spread proportionally over the audio).
    timing_source: TimingSource = "provider"
    # Added 2026-11-23 (additive): the model-catalog profile that produced
    # the transcript; null on transcripts from before it was recorded.
    profile_key: str | None = None


@session_transcript_router.get("/{session_id}/transcript")
async def get_session_transcript(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> TranscriptResponse:
    transcript = await get_transcript_by_session(
        db, tenant_id=tenant.tenant_id, session_id=session_id
    )
    if transcript is None:
        raise NotFoundError("No transcript exists for this session yet.")

    segments = await list_segments(db, tenant_id=tenant.tenant_id, transcript_id=transcript.id)
    await record_read(
        db,
        tenant_id=tenant.tenant_id,
        actor_id=tenant.api_key_id,
        resource_type="transcript",
        resource_id=transcript.id,
        session_id=transcript.session_id,
    )

    return TranscriptResponse(
        id=transcript.id,
        session_id=transcript.session_id,
        text=transcript.text,
        language=transcript.language,
        duration_seconds=transcript.duration_seconds,
        provider=transcript.provider,
        model=transcript.model,
        locale_pack_used=transcript.locale_pack_used,
        locale_pack_fallback=transcript.locale_pack_fallback,
        segments=[TranscriptSegmentResponse.from_model(s) for s in segments],
        timing_source=cast("TimingSource", transcript.timing_source),
        profile_key=transcript.profile_key,
    )
