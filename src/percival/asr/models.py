"""Provider-agnostic transcription result shape -- specs/audio-ingestion:
ASR adapter interface. Kept separate from percival.transcripts (task 2.8,
not yet built) since this is what a *provider* returns, before persistence
assigns ULID segment ids and applies the immutable-transcript model."""

from typing import Literal

from pydantic import BaseModel

# Where a transcript's segment start/end times came from (plan decision V4):
#   provider    -- timestamps returned by the ASR provider itself
#   audio_clock -- realtime path: our own count of audio seconds between
#                  committed turns (asr/realtime_timing.py)
#   estimated   -- text-only batch response: sentences spread proportionally
#                  over the audio duration (asr/text_segments.py)
TimingSource = Literal["provider", "audio_clock", "estimated"]


class TranscriptWord(BaseModel):
    text: str
    start_seconds: float
    end_seconds: float


class TranscriptSegment(BaseModel):
    index: int
    text: str
    start_seconds: float
    end_seconds: float
    words: list[TranscriptWord]
    # None when the provider doesn't expose a confidence signal at all
    # (kept optional rather than defaulted to 1.0, which would silently
    # imply confidence where the provider gave none).
    confidence: float | None
    low_confidence: bool


class TranscriptResult(BaseModel):
    text: str
    language: str | None
    duration_seconds: float | None
    segments: list[TranscriptSegment]
    provider: str
    model: str
    # specs/transcription: Locale pack selection -- which pack actually
    # boosted this transcription, and whether it was the requested locale
    # or the es-base fallback. None when no locale was supplied at all.
    locale_pack_used: str | None = None
    locale_pack_fallback: bool = False
    timing_source: TimingSource = "provider"
    # The catalog profile that produced the result and its list price at
    # that moment (usage metering prices the transcript from these, not from
    # whatever the catalog says later). None when the adapter does not say.
    profile_key: str | None = None
    price_per_minute_usd: float | None = None
