"""OpenAI batch ASR provider -- design.md D4: OpenAI gpt-4o-mini-transcribe/
Whisper batch fallback. Implemented against whisper-1 (see config.py
asr_openai_model docstring for why) via verbose_json + word/segment
timestamp granularities.

Zero data retention: OpenAI's transcription endpoint has no per-request
"do not store" parameter (confirmed against the SDK's request signature --
unlike the Responses API's `store` field, audio.transcriptions.create has
none). ZDR for this endpoint is an OpenAI-account-level setting (enabled
via the org's data controls in the OpenAI platform dashboard), not
something this adapter can enforce per call -- tracked as an operational
setup step, not application code, per design.md's cross-border-PHI risk
item."""

from typing import Any, Literal

from openai import APIError, AsyncOpenAI, Omit, omit

from percival.asr.base import ASRProviderError
from percival.asr.models import TranscriptResult, TranscriptSegment, TranscriptWord
from percival.config import get_settings
from percival.locale.packs import build_boost_prompt, load_locale_pack

# Below this average log-probability, whisper-1 segments are typically
# garbled or hallucinated (OpenAI/whisper.cpp community heuristic; no
# official threshold is published). Flagging rather than dropping --
# specs/audio-ingestion: low_confidence segments still surface, for human
# review, not silent loss.
_LOW_CONFIDENCE_AVG_LOGPROB = -1.0


class OpenAIBatchASRProvider:
    name = "openai"

    def __init__(self, *, api_key: str | None = None, model: str | None = None) -> None:
        settings = get_settings()
        resolved_key = api_key if api_key is not None else settings.openai_api_key
        if not resolved_key:
            raise ASRProviderError("OPENAI_API_KEY is not configured.")
        self._model = model if model is not None else settings.asr_openai_model
        self._client = AsyncOpenAI(api_key=resolved_key)

    async def transcribe_file(
        self,
        audio: bytes,
        *,
        filename: str,
        language: str | None = None,
        locale: str | None = None,
    ) -> TranscriptResult:
        granularities: list[Literal["word", "segment"]] = ["segment", "word"]

        boost_prompt: str | Omit = omit
        loaded_pack = None
        if locale:
            loaded_pack = load_locale_pack(locale)
            built = build_boost_prompt(loaded_pack.pack)
            if built:
                boost_prompt = built

        try:
            response = await self._client.audio.transcriptions.create(
                model=self._model,
                file=(filename, audio),
                response_format="verbose_json",
                timestamp_granularities=granularities,
                language=language if language else omit,
                prompt=boost_prompt,
            )
        except APIError as exc:
            raise ASRProviderError(f"OpenAI transcription request failed: {exc}") from exc

        segments_field = getattr(response, "segments", None) or []
        words_field = getattr(response, "words", None) or []

        return TranscriptResult(
            text=response.text,
            language=getattr(response, "language", None),
            duration_seconds=getattr(response, "duration", None),
            segments=[
                _to_segment(index, segment, words_field)
                for index, segment in enumerate(segments_field)
            ],
            provider=self.name,
            model=self._model,
            locale_pack_used=loaded_pack.pack.locale if loaded_pack else None,
            locale_pack_fallback=loaded_pack.used_fallback if loaded_pack else False,
        )


def _to_segment(index: int, segment: Any, all_words: list[Any]) -> TranscriptSegment:
    words = [
        TranscriptWord(text=w.word, start_seconds=w.start, end_seconds=w.end)
        for w in all_words
        if segment.start <= w.start < segment.end
    ]
    confidence = None
    low_confidence = False
    avg_logprob = getattr(segment, "avg_logprob", None)
    if avg_logprob is not None:
        # avg_logprob is a log-probability (<= 0); map to a rough (0, 1]
        # confidence proxy purely for display -- not a calibrated
        # probability, just a monotonic signal alongside the flag below.
        confidence = min(1.0, max(0.0, 1.0 + avg_logprob))
        low_confidence = avg_logprob < _LOW_CONFIDENCE_AVG_LOGPROB

    return TranscriptSegment(
        index=index,
        text=segment.text.strip(),
        start_seconds=segment.start,
        end_seconds=segment.end,
        words=words,
        confidence=confidence,
        low_confidence=low_confidence,
    )
