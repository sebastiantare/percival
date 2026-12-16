"""Finalized transcript persistence -- specs/audio-ingestion: task 2.8,
immutable finalized transcript with ULID segments.

Immutability: nothing in this module updates a Transcript/TranscriptSegment
row after creation -- persist_transcript() (service.py) is the only writer,
called once per session from the transcription job. A re-transcription
would create a *new* Transcript row (not update this one), matching the
"priors retrievable" versioning posture used elsewhere (extraction
versioning, task 3.8) -- not needed yet since nothing re-runs ASR, but the
schema (no session_id uniqueness constraint) doesn't foreclose it."""

from typing import Any

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, TenantScopedModel, TimestampMixin


class Transcript(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "transcripts"

    session_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("sessions.id"), index=True, nullable=False
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str | None] = mapped_column(String(20), nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    # specs/transcription: Locale pack selection -- which pack boosted this
    # run, and whether it was the requested locale or the es-base fallback.
    locale_pack_used: Mapped[str | None] = mapped_column(String(20), nullable=True)
    locale_pack_fallback: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Where segment start/end came from: provider | audio_clock | estimated
    # (asr.models.TimingSource; plan decision V4).
    timing_source: Mapped[str] = mapped_column(String(20), default="provider", nullable=False)
    # The catalog profile that transcribed the audio and its list price per
    # audio minute at that moment -- what usage metering prices this
    # transcript with (usage/service.py). Null on transcripts written before
    # 2026-11-23 (reported as unpriced, never guessed).
    profile_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    price_per_minute_usd: Mapped[float | None] = mapped_column(Float, nullable=True)


class TranscriptSegment(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "transcript_segments"

    transcript_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("transcripts.id"), index=True, nullable=False
    )
    index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    start_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    end_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    # Speaker-role inference is task 3.3 (M2) -- column exists now so that
    # stage can annotate existing rows without a schema change, but nothing
    # populates it yet.
    speaker_label: Mapped[str | None] = mapped_column(String(50), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    low_confidence: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    words: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
