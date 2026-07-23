"""OpenAI Realtime transcription bridge -- specs/audio-ingestion: Real-time
audio streaming + specs/transcription: Streaming transcription with interim
results.

Scope: only pcm16 @ 24000 Hz is bridged live -- the only sample rate the
Realtime API's PCM format supports (openai.types.realtime.
realtime_audio_formats_param.AudioPCM has no other option). Sessions
streaming at any other codec/rate still get their chunks stored (existing
behavior, ingestion/streaming.py) but are not live-transcribed by this
bridge -- a documented gap, not a silent one (is_realtime_eligible() below
is the single place that decision is made; api/v1/session_stream.py calls
it before deciding whether to open a bridge).

Turn segmentation relies on server VAD (input_audio_buffer.committed marks
a turn boundary); segment start/end timestamps are therefore approximated
from our own audio-seconds-sent counter (asr/realtime_timing.py), not
provider-native timing -- whisper-1/gpt-4o-mini-transcribe realtime
transcription doesn't expose per-segment timestamps the way the batch
endpoint does (only the separate gpt-4o-transcribe-diarize model emits
`.segment` events with explicit timing, which this bridge doesn't use).
"""

import asyncio
import base64
import logging
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import TYPE_CHECKING

from openai import AsyncOpenAI

from percival.asr.confidence import confidence_from_avg_logprob
from percival.asr.models import TranscriptResult, TranscriptSegment
from percival.asr.realtime_timing import TurnBoundaryTracker
from percival.config import get_settings
from percival.locale.packs import build_boost_instruction, load_locale_pack

if TYPE_CHECKING:
    from openai.resources.realtime.realtime import (
        AsyncRealtimeConnection,
        AsyncRealtimeConnectionManager,
    )
    from openai.types.realtime.log_prob_properties import LogProbProperties

logger = logging.getLogger(__name__)

REALTIME_SAMPLE_RATE_HZ = 24000
REALTIME_CODEC = "pcm16"

OnInterim = Callable[[str, str], Awaitable[None]]  # (item_id, delta_text)
OnFinalSegment = Callable[[TranscriptSegment], Awaitable[None]]


def is_realtime_eligible(codec: str | None, sample_rate: int | None) -> bool:
    return codec == REALTIME_CODEC and sample_rate == REALTIME_SAMPLE_RATE_HZ


def _average_logprob(logprobs: "list[LogProbProperties] | None") -> float | None:
    """logprobs is only populated when the session requests it via
    `include: ["item.input_audio_transcription.logprobs"]` -- None
    otherwise. Each entry has a per-token `.logprob`; averaging gives a
    segment-level signal comparable to the batch path's avg_logprob."""
    if not logprobs:
        return None
    values = [lp.logprob for lp in logprobs]
    return float(sum(values) / len(values))


class OpenAIRealtimeTranscriber:
    """One instance per live streaming session -- async context manager
    wrapping a single Realtime transcription-only connection."""

    name = "openai-realtime"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = "gpt-4o-mini-transcribe",
        language: str | None = None,
        locale: str | None = None,
        on_interim: OnInterim | None = None,
        on_final_segment: OnFinalSegment | None = None,
    ) -> None:
        settings = get_settings()
        resolved_key = api_key if api_key is not None else settings.openai_api_key
        if not resolved_key:
            raise ValueError("OPENAI_API_KEY is not configured.")
        self._client = AsyncOpenAI(api_key=resolved_key)
        self._model = model
        self._language = language
        self._on_interim = on_interim
        self._on_final_segment = on_final_segment

        self._tracker = TurnBoundaryTracker()
        self._pending_item_spans: dict[str, tuple[float, float]] = {}
        self.segments: list[TranscriptSegment] = []
        self.failed_item_ids: list[str] = []

        self.locale_pack_used: str | None = None
        self.locale_pack_fallback = False
        self._boost_prompt = ""
        if locale:
            loaded = load_locale_pack(locale)
            self.locale_pack_used = loaded.pack.locale
            self.locale_pack_fallback = loaded.used_fallback
            self._boost_prompt = build_boost_instruction(loaded.pack)

        self._connection_manager: AsyncRealtimeConnectionManager | None = None
        self._connection: AsyncRealtimeConnection | None = None
        self._consume_task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> "OpenAIRealtimeTranscriber":
        # A "realtime"-type connection (the default for realtime.connect())
        # cannot be switched to a transcription-type session afterward via
        # session.update -- "Passing a transcription session update to a
        # realtime session is not allowed" (confirmed live). The session
        # type must be fixed at creation time instead: create an ephemeral
        # client secret scoped to a transcription session, then connect
        # using THAT as the API key -- no `model` kwarg needed on connect()
        # since the secret already carries the full session config.
        transcription: dict[str, object] = {"model": self._model}
        if self._language:
            transcription["language"] = self._language
        if self._boost_prompt:
            transcription["prompt"] = self._boost_prompt

        session_config: dict[str, object] = {
            "type": "transcription",
            "include": ["item.input_audio_transcription.logprobs"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": REALTIME_SAMPLE_RATE_HZ},
                    "transcription": transcription,
                    "turn_detection": {
                        "type": "server_vad",
                        # Defaults (threshold 0.5, silence_duration_ms 500)
                        # were tripping on background noise/short pauses,
                        # committing near-silent "turns" that the model
                        # would then hallucinate text for rather than
                        # return empty -- confirmed live (see git log for
                        # this commit). Slightly less trigger-happy, not a
                        # precisely tuned value.
                        "threshold": 0.6,
                        "silence_duration_ms": 700,
                    },
                }
            },
        }
        secret = await self._client.realtime.client_secrets.create(session=session_config)  # type: ignore[arg-type]
        realtime_client = AsyncOpenAI(api_key=secret.value)

        self._connection_manager = realtime_client.realtime.connect()
        self._connection = await self._connection_manager.__aenter__()
        self._consume_task = asyncio.create_task(self._consume_events())
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._connection is not None:
            try:
                # Flush any in-flight utterance so its .completed event has
                # a chance to arrive before we tear the connection down.
                await self._connection.input_audio_buffer.commit()
            except Exception:  # noqa: BLE001 -- best-effort flush, never fatal
                logger.warning("input_audio_buffer.commit() during teardown failed", exc_info=True)

        if self._consume_task is not None:
            try:
                await asyncio.wait_for(self._consume_task, timeout=3.0)
            except TimeoutError:
                self._consume_task.cancel()
            except Exception:  # noqa: BLE001 -- teardown must not raise
                logger.warning("Realtime event consumer ended with an error", exc_info=True)

        if self._connection_manager is not None:
            await self._connection_manager.__aexit__(exc_type, exc_val, exc_tb)

    async def append_pcm16(self, audio: bytes) -> None:
        if self._connection is None:
            raise RuntimeError("append_pcm16() called before entering the context manager.")
        self._tracker.append(audio)
        await self._connection.input_audio_buffer.append(
            audio=base64.b64encode(audio).decode("ascii")
        )

    async def _consume_events(self) -> None:
        assert self._connection is not None
        async for event in self._connection:
            logger.info("realtime event: %s", event.type)
            if event.type == "input_audio_buffer.committed":
                self._pending_item_spans[event.item_id] = self._tracker.commit()
            elif event.type == "conversation.item.input_audio_transcription.delta":
                if self._on_interim is not None and event.delta:
                    await self._on_interim(event.item_id, event.delta)
            elif event.type == "conversation.item.input_audio_transcription.completed":
                start, end = self._pending_item_spans.pop(event.item_id, (0.0, 0.0))
                confidence, low_confidence = confidence_from_avg_logprob(
                    _average_logprob(event.logprobs)
                )
                segment = TranscriptSegment(
                    index=len(self.segments),
                    text=event.transcript.strip(),
                    start_seconds=start,
                    end_seconds=end,
                    words=[],
                    confidence=confidence,
                    low_confidence=low_confidence,
                )
                self.segments.append(segment)
                if self._on_final_segment is not None:
                    await self._on_final_segment(segment)
            elif event.type == "conversation.item.input_audio_transcription.failed":
                self.failed_item_ids.append(event.item_id)
                logger.warning(
                    "Realtime transcription failed for item %s: %s", event.item_id, event.error
                )
            elif event.type == "error":
                # Top-level protocol/validation errors (bad session config,
                # rejected audio format, etc.) -- previously unhandled here,
                # which meant they vanished silently instead of explaining
                # why no segments ever arrived.
                logger.warning("Realtime API error event: %s", event.error)

    def build_result(self) -> TranscriptResult:
        return TranscriptResult(
            text=" ".join(s.text for s in self.segments),
            language=self._language,
            duration_seconds=self._tracker.seconds_sent,
            segments=self.segments,
            provider=self.name,
            model=self._model,
            locale_pack_used=self.locale_pack_used,
            locale_pack_fallback=self.locale_pack_fallback,
        )
