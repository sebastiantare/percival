"""OpenAI batch ASR provider -- design.md D4. Every model-specific choice
comes from the catalog profile (percival.aimodels), never from the model
name:

- timestamps != "none": request `verbose_json` with timestamp granularities
  and keep the provider's own segments (timing_source "provider");
  timestamps == "none": request plain `json` text, split it into sentence
  segments and estimate their timing (asr/text_segments.py, timing_source
  "estimated").
- language_param: singular `language` string vs plural `languages` array.
- prompt_style: glossary list vs one-sentence instruction vs no prompt.
- keywords: native literal-term field from the locale pack; when present the
  instruction prompt no longer lists brand names.

`keywords` and `languages` are not typed parameters in the installed openai
SDK (2.46; they are typed from 3.x, which also replaces httpx with httpx2 --
not taken on tonight). They go through `extra_body`, which the SDK merges
into the same multipart form as the typed fields, arrays in the same
`name[]` bracket format it uses for `timestamp_granularities`.

Zero data retention: OpenAI's transcription endpoint has no per-request
"do not store" parameter (confirmed against the SDK's request signature --
unlike the Responses API's `store` field, audio.transcriptions.create has
none). ZDR for this endpoint is an OpenAI-account-level setting (enabled
via the org's data controls in the OpenAI platform dashboard), not
something this adapter can enforce per call -- tracked as an operational
setup step, not application code, per design.md's cross-border-PHI risk
item."""

from dataclasses import dataclass
from typing import Any, Literal

from openai import APIConnectionError, APIError, APIStatusError, AsyncOpenAI, Omit, omit

from percival.aimodels import ASRProfile, resolve_asr
from percival.asr.base import ASRProviderError, ASRTransientError
from percival.asr.confidence import confidence_from_avg_logprob
from percival.asr.models import TranscriptResult, TranscriptSegment, TranscriptWord
from percival.asr.text_segments import estimate_segments, wav_duration_seconds
from percival.config import get_settings
from percival.locale.packs import (
    LocalePack,
    build_boost_instruction,
    build_boost_keywords,
    build_boost_prompt,
    load_locale_pack,
)


def _granularities(profile: ASRProfile) -> list[Literal["word", "segment"]]:
    if profile.timestamps == "word":
        return ["segment", "word"]
    return ["segment"]


def build_prompt(profile: ASRProfile, pack: LocalePack | None) -> str | Omit:
    if pack is None or profile.prompt_style == "none":
        return omit
    if profile.prompt_style == "glossary":
        return build_boost_prompt(pack) or omit
    return build_boost_instruction(pack, include_brand_examples=not profile.keywords)


def build_extra_body(
    profile: ASRProfile, pack: LocalePack | None, language: str | None
) -> dict[str, object] | None:
    """Request fields the installed SDK has no typed parameter for."""
    extra: dict[str, object] = {}
    if language and profile.language_param == "languages":
        extra["languages"] = [language]
    if profile.keywords and pack is not None:
        keywords = build_boost_keywords(pack)
        if keywords:
            extra["keywords"] = keywords
    return extra or None


def provider_error(exc: APIError) -> ASRProviderError:
    """Transient upstream failures (connection, timeout, HTTP 429, 5xx)
    become ASRTransientError, which the transcription stage retries; any
    other API error is final. The message carries the SDK's error text (the
    provider's status and message -- no audio, no transcript)."""
    message = f"OpenAI transcription request failed: {exc}"
    if isinstance(exc, APIConnectionError):  # includes APITimeoutError
        return ASRTransientError(message)
    if isinstance(exc, APIStatusError) and (exc.status_code == 429 or exc.status_code >= 500):
        return ASRTransientError(message)
    return ASRProviderError(message)


def _usage_seconds(response: Any) -> float | None:
    usage = getattr(response, "usage", None)
    if getattr(usage, "type", None) == "duration":
        seconds = getattr(usage, "seconds", None)
        if isinstance(seconds, int | float):
            return float(seconds)
    return None


class OpenAIBatchASRProvider:
    """Implements asr.base.ASRProvider; obtain it through
    asr.registry.get_asr_batch()."""

    name = "openai"

    def __init__(self, *, profile: ASRProfile | None = None, api_key: str | None = None) -> None:
        settings = get_settings()
        resolved_key = api_key if api_key is not None else settings.openai_api_key
        if not resolved_key:
            raise ASRProviderError("OPENAI_API_KEY is not configured.")
        self._profile = profile if profile is not None else resolve_asr("asr.batch")
        self._client = AsyncOpenAI(api_key=resolved_key)

    @property
    def model(self) -> str:
        return self._profile.model

    @property
    def profile(self) -> ASRProfile:
        return self._profile

    async def transcribe_file(
        self,
        audio: bytes,
        *,
        filename: str,
        language: str | None = None,
        locale: str | None = None,
    ) -> TranscriptResult:
        loaded_pack = load_locale_pack(locale) if locale else None
        pack = loaded_pack.pack if loaded_pack else None
        request = _Request(
            file=(filename, audio),
            language=(
                language if language and self._profile.language_param == "language" else omit
            ),
            prompt=build_prompt(self._profile, pack),
            extra_body=build_extra_body(self._profile, pack, language),
        )

        if self._profile.timestamps != "none":
            result = await self._transcribe_timestamped(request)
        else:
            result = await self._transcribe_text_only(request, audio, language)
        if loaded_pack is not None:
            result.locale_pack_used = loaded_pack.pack.locale
            result.locale_pack_fallback = loaded_pack.used_fallback
        result.profile_key = self._profile.key
        result.price_per_minute_usd = self._profile.price_per_minute_usd
        return result

    async def _transcribe_timestamped(self, request: "_Request") -> TranscriptResult:
        try:
            response = await self._client.audio.transcriptions.create(
                model=self._profile.model,
                file=request.file,
                response_format="verbose_json",
                timestamp_granularities=_granularities(self._profile),
                language=request.language,
                prompt=request.prompt,
                extra_body=request.extra_body,
            )
        except APIError as exc:
            raise provider_error(exc) from exc

        segments_field = getattr(response, "segments", None) or []
        words_field = getattr(response, "words", None) or []
        read_confidence = self._profile.confidence == "segment_logprob"
        return TranscriptResult(
            text=response.text,
            language=getattr(response, "language", None),
            duration_seconds=getattr(response, "duration", None),
            segments=[
                _to_segment(index, segment, words_field, read_confidence=read_confidence)
                for index, segment in enumerate(segments_field)
            ],
            provider=self.name,
            model=self._profile.model,
            timing_source="provider",
        )

    async def _transcribe_text_only(
        self, request: "_Request", audio: bytes, language: str | None
    ) -> TranscriptResult:
        try:
            response = await self._client.audio.transcriptions.create(
                model=self._profile.model,
                file=request.file,
                response_format="json",
                language=request.language,
                prompt=request.prompt,
                extra_body=request.extra_body,
            )
        except APIError as exc:
            raise provider_error(exc) from exc

        duration = wav_duration_seconds(audio)
        if duration is None:
            duration = _usage_seconds(response)
        return TranscriptResult(
            text=response.text,
            # A plain-text response names no language; report the hint sent,
            # as the realtime path does.
            language=language,
            duration_seconds=duration,
            segments=estimate_segments(response.text, duration),
            provider=self.name,
            model=self._profile.model,
            timing_source="estimated",
        )


@dataclass(frozen=True)
class _Request:
    file: tuple[str, bytes]
    language: str | Omit
    prompt: str | Omit
    extra_body: dict[str, object] | None


def _to_segment(
    index: int, segment: Any, all_words: list[Any], *, read_confidence: bool = True
) -> TranscriptSegment:
    words = [
        TranscriptWord(text=w.word, start_seconds=w.start, end_seconds=w.end)
        for w in all_words
        if segment.start <= w.start < segment.end
    ]
    avg_logprob = getattr(segment, "avg_logprob", None) if read_confidence else None
    confidence, low_confidence = confidence_from_avg_logprob(avg_logprob)

    return TranscriptSegment(
        index=index,
        text=segment.text.strip(),
        start_seconds=segment.start,
        end_seconds=segment.end,
        words=words,
        confidence=confidence,
        low_confidence=low_confidence,
    )
