"""Scripted ASR provider "fake" -- development, tests and the no-keys demo
only. SCRIPTED OUTPUT, NOT SPEECH RECOGNITION: whatever audio it is given,
it returns the bundled synthetic consultation (fakes/consultation.py).

Selected like any provider, through the model catalog: the packaged catalog
has a profile "fake/scripted-transcript" (modes batch and realtime), so

    PERCIVAL_MODEL_ROLES={"asr.batch": "fake/scripted-transcript",
                          "asr.realtime": "fake/scripted-transcript"}

runs uploads and WebSocket streams with no OpenAI key. It can never serve a
role when PERCIVAL_ENV=prod: the catalog refuses the profile at startup and
again at resolution (aimodels.schema.NON_PRODUCTION_PROVIDERS).

Like the real adapters it reads its behaviour from the profile:
- batch, timestamps != "none": the scripted segments, their times scaled to
  the audio's length when it is a WAV (timing_source "provider");
  timestamps == "none": the full text split into sentences with estimated
  timing, as the OpenAI text-only path does (timing_source "estimated");
- confidence != "none": each segment's scripted log-probability becomes a
  confidence and low_confidence flag through asr/confidence.py, exactly as
  for a real provider; "none": confidence null.
- realtime: pcm16 at 24 kHz only (the same format the realtime bridge
  carries for the real adapter). A segment is released once the audio
  received reaches its scripted end time; whatever is left is released
  when the stream closes, packed into the audio that remains. Timing is the
  audio clock, as on the real realtime path.
"""

import logging
from types import TracebackType
from typing import Final

from percival.aimodels import ASRProfile
from percival.asr.base import OnFinalSegment, OnInterim
from percival.asr.confidence import confidence_from_avg_logprob
from percival.asr.models import TimingSource, TranscriptResult, TranscriptSegment
from percival.asr.text_segments import estimate_segments, wav_duration_seconds
from percival.fakes.consultation import (
    FULL_TEXT,
    SCRIPT_DURATION_SECONDS,
    SEGMENTS,
    SPOKEN_LANGUAGE,
    ScriptedSegment,
)
from percival.locale.packs import load_locale_pack

logger = logging.getLogger(__name__)

PROVIDER_NAME: Final = "fake"
REALTIME_PROVIDER_NAME: Final = "fake-realtime"
STREAM_CODEC: Final = "pcm16"
STREAM_SAMPLE_RATE_HZ: Final = 24000
_BYTES_PER_SECOND = 2 * STREAM_SAMPLE_RATE_HZ  # 16-bit mono


def accepts_stream(codec: str | None, sample_rate: int | None) -> bool:
    return codec == STREAM_CODEC and sample_rate == STREAM_SAMPLE_RATE_HZ


def _confidence(profile: ASRProfile, segment: ScriptedSegment) -> tuple[float | None, bool]:
    if profile.confidence == "none":
        return None, False
    return confidence_from_avg_logprob(segment.avg_logprob)


def _locale_pack(locale: str | None) -> tuple[str | None, bool]:
    if not locale:
        return None, False
    loaded = load_locale_pack(locale)
    return loaded.pack.locale, loaded.used_fallback


class FakeBatchASRProvider:
    """Implements asr.base.ASRProvider; obtain it through
    asr.registry.get_asr_batch() with a "fake" profile."""

    name = PROVIDER_NAME

    def __init__(self, *, profile: ASRProfile) -> None:
        self._profile = profile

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
        duration = wav_duration_seconds(audio)
        if duration is None or duration <= 0:
            duration = SCRIPT_DURATION_SECONDS
        timing_source: TimingSource
        if self._profile.timestamps == "none":
            segments = estimate_segments(FULL_TEXT, duration)
            timing_source = "estimated"
        else:
            scale = duration / SCRIPT_DURATION_SECONDS
            segments = []
            for index, scripted in enumerate(SEGMENTS):
                confidence, low_confidence = _confidence(self._profile, scripted)
                segments.append(
                    TranscriptSegment(
                        index=index,
                        text=scripted.text,
                        start_seconds=round(scripted.start_seconds * scale, 3),
                        end_seconds=round(scripted.end_seconds * scale, 3),
                        words=[],
                        confidence=confidence,
                        low_confidence=low_confidence,
                    )
                )
            timing_source = "provider"
        pack_used, pack_fallback = _locale_pack(locale)
        return TranscriptResult(
            text=FULL_TEXT,
            language=language or SPOKEN_LANGUAGE,
            duration_seconds=round(duration, 3),
            segments=segments,
            provider=self.name,
            model=self._profile.model,
            locale_pack_used=pack_used,
            locale_pack_fallback=pack_fallback,
            timing_source=timing_source,
            profile_key=self._profile.key,
            price_per_minute_usd=self._profile.price_per_minute_usd,
        )


class FakeRealtimeTranscriber:
    """Implements asr.base.RealtimeASRSession; obtain it through
    asr.registry.get_asr_realtime() with a "fake" profile."""

    name = REALTIME_PROVIDER_NAME
    timing_source: TimingSource = "audio_clock"

    def __init__(
        self,
        *,
        profile: ASRProfile,
        language: str | None = None,
        locale: str | None = None,
        on_interim: OnInterim | None = None,
        on_final_segment: OnFinalSegment | None = None,
    ) -> None:
        self._profile = profile
        self._language = language
        self._on_interim = on_interim
        self._on_final_segment = on_final_segment
        self.locale_pack_used, self.locale_pack_fallback = _locale_pack(locale)
        self._bytes_received = 0
        self._next = 0
        self._clock = 0.0
        self.segments: list[TranscriptSegment] = []

    @property
    def model(self) -> str:
        return self._profile.model

    @property
    def profile(self) -> ASRProfile:
        return self._profile

    @property
    def seconds_received(self) -> float:
        return self._bytes_received / _BYTES_PER_SECOND

    async def __aenter__(self) -> "FakeRealtimeTranscriber":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        # Like the real bridge's teardown flush: every turn still owed is
        # delivered before the connection closes.
        remaining = len(SEGMENTS) - self._next
        if remaining <= 0:
            return
        end_of_audio = max(self.seconds_received, self._clock)
        step = (end_of_audio - self._clock) / remaining
        try:
            while self._next < len(SEGMENTS):
                await self._release(self._clock + step)
        except Exception as exc:  # noqa: BLE001 -- teardown must not raise
            logger.warning("Delivering a scripted realtime segment failed (%s)", type(exc).__name__)

    async def append_pcm16(self, audio: bytes) -> None:
        self._bytes_received += len(audio)
        received = self.seconds_received
        while self._next < len(SEGMENTS) and SEGMENTS[self._next].end_seconds <= received:
            await self._release(SEGMENTS[self._next].end_seconds)

    async def _release(self, end_seconds: float) -> None:
        scripted = SEGMENTS[self._next]
        index = self._next
        self._next += 1
        confidence, low_confidence = _confidence(self._profile, scripted)
        segment = TranscriptSegment(
            index=index,
            text=scripted.text,
            start_seconds=round(self._clock, 3),
            end_seconds=round(end_seconds, 3),
            words=[],
            confidence=confidence,
            low_confidence=low_confidence,
        )
        self._clock = end_seconds
        self.segments.append(segment)
        if self._on_interim is not None:
            await self._on_interim(f"fake_item_{index}", scripted.text)
        if self._on_final_segment is not None:
            await self._on_final_segment(segment)

    def build_result(self) -> TranscriptResult:
        return TranscriptResult(
            text=" ".join(s.text for s in self.segments),
            language=self._language,
            duration_seconds=round(max(self.seconds_received, self._clock), 3),
            segments=list(self.segments),
            provider=self.name,
            model=self.model,
            locale_pack_used=self.locale_pack_used,
            locale_pack_fallback=self.locale_pack_fallback,
            timing_source=self.timing_source,
            profile_key=self._profile.key,
            price_per_minute_usd=self._profile.price_per_minute_usd,
        )
