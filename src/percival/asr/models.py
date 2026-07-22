"""Provider-agnostic transcription result shape -- specs/audio-ingestion:
ASR adapter interface. Kept separate from percival.transcripts (task 2.8,
not yet built) since this is what a *provider* returns, before persistence
assigns ULID segment ids and applies the immutable-transcript model."""

from pydantic import BaseModel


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
