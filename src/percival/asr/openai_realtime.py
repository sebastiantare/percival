"""OpenAI Realtime transcription bridge -- specs/audio-ingestion: Real-time
audio streaming + specs/transcription: Streaming transcription with interim
results.

Scope: only pcm16 @ 24000 Hz is bridged live -- the only sample rate the
Realtime API's PCM format supports (openai.types.realtime.
realtime_audio_formats_param.AudioPCM has no other option). Sessions
streaming at any other codec/rate still get their chunks stored (existing
behavior, ingestion/streaming.py) but are not live-transcribed by this
bridge -- a documented gap, not a silent one (is_realtime_eligible() below
is the single place that decision is made; asr/registry.py exposes it to
api/v1/session_stream.py).

Everything model-specific comes from the catalog profile
(percival.aimodels): language vs languages, keywords, prompt style, whether
logprobs are requested, and turn detection. With turn_detection =
"server_vad" the provider commits turns (input_audio_buffer.committed);
with "client_commit" the session is opened with turn_detection null and the
bridge's own voice-activity detector (asr/realtime_vad.py) commits each turn
at end of speech. Either way, segment start/end come from our own
audio-seconds counter (asr/realtime_timing.py, timing_source "audio_clock"),
and completed transcriptions are matched to their turn by item_id and
released in turn order.
"""

import asyncio
import base64
import logging
from collections import deque
from types import TracebackType
from typing import TYPE_CHECKING, Any

from openai import AsyncOpenAI

from percival.aimodels import ASRProfile, resolve_asr
from percival.asr.base import OnFinalSegment, OnInterim
from percival.asr.confidence import confidence_from_avg_logprob
from percival.asr.models import TimingSource, TranscriptResult, TranscriptSegment
from percival.asr.realtime_timing import TurnBoundaryTracker, TurnSequencer
from percival.asr.realtime_vad import DEFAULT_SILENCE_MS, EnergyVAD
from percival.config import get_settings
from percival.locale.packs import (
    LocalePack,
    build_boost_instruction,
    build_boost_keywords,
    build_boost_prompt,
    load_locale_pack,
)

if TYPE_CHECKING:
    from openai.resources.realtime.realtime import (
        AsyncRealtimeConnection,
        AsyncRealtimeConnectionManager,
    )
    from openai.types.realtime.log_prob_properties import LogProbProperties

logger = logging.getLogger(__name__)

REALTIME_SAMPLE_RATE_HZ = 24000
REALTIME_CODEC = "pcm16"
LOGPROBS_INCLUDE = "item.input_audio_transcription.logprobs"

__all__ = [
    "OnFinalSegment",
    "OnInterim",
    "OpenAIRealtimeTranscriber",
    "build_realtime_session_config",
    "is_realtime_eligible",
]


def is_realtime_eligible(codec: str | None, sample_rate: int | None) -> bool:
    return codec == REALTIME_CODEC and sample_rate == REALTIME_SAMPLE_RATE_HZ


def _average_logprob(logprobs: "list[LogProbProperties] | None") -> float | None:
    """logprobs is only populated when the session requests it via
    `include: [LOGPROBS_INCLUDE]` (profiles with confidence =
    "token_logprobs") -- None otherwise. Each entry has a per-token
    `.logprob`; averaging gives a segment-level signal comparable to the
    batch path's avg_logprob."""
    if not logprobs:
        return None
    values = [lp.logprob for lp in logprobs]
    return float(sum(values) / len(values))


def _turn_detection(profile: ASRProfile) -> dict[str, object] | None:
    if profile.turn_detection != "server_vad":
        # client_commit: no server-side turn detection; the bridge commits.
        return None
    block: dict[str, object] = {"type": "server_vad"}
    if profile.vad_threshold is not None:
        block["threshold"] = profile.vad_threshold
    if profile.vad_silence_ms is not None:
        block["silence_duration_ms"] = profile.vad_silence_ms
    return block


def build_realtime_session_config(
    profile: ASRProfile, *, language: str | None, pack: LocalePack | None
) -> dict[str, object]:
    """The transcription-session config sent when creating the client
    secret, built only from the profile's capability fields.

    `keywords` / `languages` are not typed in the installed openai SDK
    (2.46); this dict goes to client_secrets.create() untyped anyway (see
    the type: ignore at the call site), so they are sent as plain keys."""
    transcription: dict[str, object] = {"model": profile.model}
    if language:
        if profile.language_param == "languages":
            transcription["languages"] = [language]
        else:
            transcription["language"] = language
    if pack is not None:
        if profile.prompt_style == "instruction":
            transcription["prompt"] = build_boost_instruction(
                pack, include_brand_examples=not profile.keywords
            )
        elif profile.prompt_style == "glossary":
            glossary = build_boost_prompt(pack)
            if glossary:
                transcription["prompt"] = glossary
        if profile.keywords:
            keywords = build_boost_keywords(pack)
            if keywords:
                transcription["keywords"] = keywords

    session_config: dict[str, object] = {"type": "transcription"}
    if profile.confidence == "token_logprobs":
        session_config["include"] = [LOGPROBS_INCLUDE]
    session_config["audio"] = {
        "input": {
            "format": {"type": "audio/pcm", "rate": REALTIME_SAMPLE_RATE_HZ},
            "transcription": transcription,
            "turn_detection": _turn_detection(profile),
        }
    }
    return session_config


class OpenAIRealtimeTranscriber:
    """One instance per live streaming session -- async context manager
    wrapping a single Realtime transcription-only connection. Implements
    asr.base.RealtimeASRSession; obtain it through
    asr.registry.get_asr_realtime()."""

    name = "openai-realtime"
    timing_source: TimingSource = "audio_clock"

    def __init__(
        self,
        *,
        profile: ASRProfile | None = None,
        api_key: str | None = None,
        language: str | None = None,
        locale: str | None = None,
        on_interim: OnInterim | None = None,
        on_final_segment: OnFinalSegment | None = None,
    ) -> None:
        settings = get_settings()
        resolved_key = api_key if api_key is not None else settings.openai_api_key
        if not resolved_key:
            raise ValueError("OPENAI_API_KEY is not configured.")
        self._profile = profile if profile is not None else resolve_asr("asr.realtime")
        self._client = AsyncOpenAI(api_key=resolved_key)
        self._language = language
        self._on_interim = on_interim
        self._on_final_segment = on_final_segment

        self._tracker = TurnBoundaryTracker()
        self._turns: TurnSequencer[TranscriptSegment] = TurnSequencer()
        self.segments: list[TranscriptSegment] = []
        self.failed_item_ids: list[str] = []

        # client_commit profiles: the bridge decides turn ends. Spans are
        # taken when the commit is *sent* (the audio clock then is exactly
        # what was committed) and paired FIFO with the committed events.
        self._vad: EnergyVAD | None = None
        if self._profile.turn_detection == "client_commit":
            self._vad = EnergyVAD(
                sample_rate_hz=REALTIME_SAMPLE_RATE_HZ,
                silence_ms=self._profile.vad_silence_ms or DEFAULT_SILENCE_MS,
            )
        self._pending_commits: deque[tuple[str, tuple[float, float]]] = deque()
        self._commit_count = 0

        self.locale_pack_used: str | None = None
        self.locale_pack_fallback = False
        self._pack: LocalePack | None = None
        if locale:
            loaded = load_locale_pack(locale)
            self.locale_pack_used = loaded.pack.locale
            self.locale_pack_fallback = loaded.used_fallback
            self._pack = loaded.pack

        self._connection_manager: AsyncRealtimeConnectionManager | None = None
        self._connection: AsyncRealtimeConnection | None = None
        self._consume_task: asyncio.Task[None] | None = None

    @property
    def model(self) -> str:
        return self._profile.model

    @property
    def profile(self) -> ASRProfile:
        return self._profile

    async def __aenter__(self) -> "OpenAIRealtimeTranscriber":
        # A "realtime"-type connection (the default for realtime.connect())
        # cannot be switched to a transcription-type session afterward via
        # session.update -- "Passing a transcription session update to a
        # realtime session is not allowed" (confirmed live). The session
        # type must be fixed at creation time instead: create an ephemeral
        # client secret scoped to a transcription session, then connect
        # using THAT as the API key -- no `model` kwarg needed on connect()
        # since the secret already carries the full session config.
        session_config = build_realtime_session_config(
            self._profile, language=self._language, pack=self._pack
        )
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

        # The two handlers below log the error class only: the consumer and
        # the segment callback write transcript text to the database, so an
        # error's message or traceback can quote it (PHI).
        if self._consume_task is not None:
            try:
                await asyncio.wait_for(self._consume_task, timeout=3.0)
            except TimeoutError:
                self._consume_task.cancel()
            except Exception as exc:  # noqa: BLE001 -- teardown must not raise
                logger.warning(
                    "Realtime event consumer ended with an error (%s)", type(exc).__name__
                )

        # Turns that finished behind one that never did are still owed to
        # the caller -- release them, in order, before closing.
        for segment in self._turns.drain():
            try:
                await self._emit(segment)
            except Exception as exc:  # noqa: BLE001 -- teardown must not raise
                logger.warning(
                    "Delivering a drained realtime segment failed (%s)", type(exc).__name__
                )

        if self._connection_manager is not None:
            await self._connection_manager.__aexit__(exc_type, exc_val, exc_tb)

    async def append_pcm16(self, audio: bytes) -> None:
        if self._connection is None:
            raise RuntimeError("append_pcm16() called before entering the context manager.")
        self._tracker.append(audio)
        await self._connection.input_audio_buffer.append(
            audio=base64.b64encode(audio).decode("ascii")
        )
        if self._vad is not None and self._vad.feed(audio):
            await self._commit_turn()

    async def _commit_turn(self) -> None:
        assert self._connection is not None
        self._commit_count += 1
        event_id = f"evt_bridge_commit_{self._commit_count}"
        self._pending_commits.append((event_id, self._tracker.commit()))
        await self._connection.input_audio_buffer.commit(event_id=event_id)

    def _span_for_committed_turn(self) -> tuple[float, float]:
        if self._pending_commits:
            return self._pending_commits.popleft()[1]
        # Server-VAD commit, or the teardown flush: the turn ends now.
        return self._tracker.commit()

    def _drop_rejected_commit(self, error: Any) -> None:
        """A rejected bridge commit produces an error event (carrying our
        event_id) instead of a committed event; forget its span so the FIFO
        pairing stays aligned. Its audio stays in the provider's buffer and
        becomes part of the next turn, so the next turn's span starts at the
        rejected one's start."""
        rejected_id = getattr(error, "event_id", None)
        if rejected_id is None:
            return
        for index, (event_id, span) in enumerate(self._pending_commits):
            if event_id != rejected_id:
                continue
            del self._pending_commits[index]
            if index < len(self._pending_commits):
                next_id, next_span = self._pending_commits[index]
                self._pending_commits[index] = (next_id, (span[0], next_span[1]))
            else:
                self._tracker.reopen_from(span[0])
            return

    async def _emit(self, segment: TranscriptSegment) -> None:
        if not segment.text.strip():
            # A turn the provider transcribed as nothing (silence, noise):
            # no evidence for provenance or extraction, so not a segment.
            return
        segment = segment.model_copy(update={"index": len(self.segments)})
        self.segments.append(segment)
        if self._on_final_segment is not None:
            await self._on_final_segment(segment)

    async def _consume_events(self) -> None:
        assert self._connection is not None
        async for event in self._connection:
            logger.info("realtime event: %s", event.type)
            if event.type == "input_audio_buffer.committed":
                self._turns.committed(event.item_id, self._span_for_committed_turn())
            elif event.type == "conversation.item.input_audio_transcription.delta":
                if self._on_interim is not None and event.delta:
                    await self._on_interim(event.item_id, event.delta)
            elif event.type == "conversation.item.input_audio_transcription.completed":
                start, end = self._turns.span(event.item_id)
                confidence, low_confidence = confidence_from_avg_logprob(
                    _average_logprob(event.logprobs)
                )
                pending = TranscriptSegment(
                    index=-1,  # assigned in turn order by _emit()
                    text=event.transcript.strip(),
                    start_seconds=start,
                    end_seconds=end,
                    words=[],
                    confidence=confidence,
                    low_confidence=low_confidence,
                )
                for segment in self._turns.completed(event.item_id, pending):
                    await self._emit(segment)
            elif event.type == "conversation.item.input_audio_transcription.failed":
                self.failed_item_ids.append(event.item_id)
                logger.warning(
                    "Realtime transcription failed for item %s: %s", event.item_id, event.error
                )
                for segment in self._turns.failed(event.item_id):
                    await self._emit(segment)
            elif event.type == "error":
                # Top-level protocol/validation errors (bad session config,
                # rejected audio format, rejected commit, etc.) -- surfaced
                # so they explain why no segments ever arrived.
                logger.warning("Realtime API error event: %s", event.error)
                self._drop_rejected_commit(event.error)

    def build_result(self) -> TranscriptResult:
        return TranscriptResult(
            text=" ".join(s.text for s in self.segments),
            language=self._language,
            duration_seconds=self._tracker.seconds_sent,
            segments=self.segments,
            provider=self.name,
            model=self.model,
            locale_pack_used=self.locale_pack_used,
            locale_pack_fallback=self.locale_pack_fallback,
            timing_source=self.timing_source,
            profile_key=self._profile.key,
            price_per_minute_usd=self._profile.price_per_minute_usd,
        )
