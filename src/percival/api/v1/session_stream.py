"""Real-time audio streaming WebSocket -- specs/audio-ingestion: Real-time
audio streaming, Disconnect resilience, Session control commands.

Protocol (see percival.ingestion.streaming for the pure logic):

Client -> server:
  text  {"type": "start", "codec": "pcm16"|"opus", "sample_rate": int}
        (first message only; codec, then sample_rate, are validated before
        anything else: an unknown codec is error `unsupported_codec`, a
        missing/non-integer sample_rate or one the codec does not take
        (ingestion.streaming.SUPPORTED_SAMPLE_RATES) is error
        `unsupported_sample_rate`; both close with 4003 and leave the
        session unchanged. Then, for a consent_required tenant, a session
        without a consent attestation gets error `consent_required` and
        close code 4005, also unchanged -- compliance/consent.py)
  text  {"type": "pause" | "resume" | "end"}
  bytes 4-byte big-endian seq prefix + raw audio (one chunk per frame)

Server -> client:
  text  {"type": "started", "session_id": ..., "resumed_from": int|null,
         "live_transcription": bool, "live_transcription_error"?: str}
  text  {"type": "ack", "seq": int, "duplicate"?: true, "discarded"?: true}
  text  {"type": "gap", "expected": int, "got": int}
  text  {"type": "state", "status": "active"|"paused"|"processing"|"completed"|"failed"}
  text  {"type": "transcript", "partial": true, "item_id": str, "delta": str}
  text  {"type": "transcript", "partial": false, "segment": {...}}
  text  {"type": "error", "code": str, "message": str}

Errors are notifications; the connection stays open unless it is closed
with a close code. One of them, code "realtime_unavailable", says live
transcription could not be started (or broke) for this session -- e.g. the
provider rejected the connection with HTTP 429. Audio keeps being accepted,
acknowledged and stored exactly as on the non-live path, but no transcript
covers it, so at the end of the stream (clean "end" or idle timeout) the
session becomes `failed` with error code realtime_unavailable: a
`session.transcription_failed` audit event and a `session.failed` webhook,
then {"type": "state", "status": "failed"}. Never `completed` without the
transcript. A reconnect of such a session does not try live transcription
again (Session.realtime_unavailable).

Streams that are never live-transcribed (WP4b): a codec/sample rate the
asr.realtime adapter does not take (today anything but pcm16 at 24 kHz) or
missing provider credentials. The `started` message says so up front
(live_transcription false, live_transcription_error stream_format_unsupported
or realtime_unavailable); the audio is still acknowledged and stored, and at
the end of the stream (clean "end" or idle timeout) the session is `failed`
with that error code -- before WP4b it stayed `processing` forever. A
live-transcribed stream in which no speech was recognised at all ends
`failed` with no_speech_detected (transcripts/finalize.py), never
`completed` without a transcript.

Close codes are in the 4000-4999 private-use range (RFC 6455 7.4.2), never
the standard 1000-2999 range which the ASGI/browser stack partly owns.

Timestamps: live segment start/end are seconds of audio accepted for the
session, across reconnects -- a reconnect's transcriber starts its own
clock at 0 and the bridge shifts its segments by the audio accepted on
earlier connections (Session.stream_audio_bytes, WP6).

DB access pattern: each discrete operation (handshake, one chunk's ack, one
control command) opens and commits its own short-lived session, rather than
holding one open transaction for the whole connection's lifetime -- a live
consultation can run 30+ minutes, and holding one transaction open that long
(uncommitted, holding a connection out of the pool) is worse than the
overhead of many short ones.
"""

import asyncio
import json
import logging
from contextlib import AsyncExitStack, suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from percival.asr import registry as asr_registry
from percival.asr.models import TranscriptSegment
from percival.asr.registry import (
    get_asr_realtime,
    realtime_asr_available,
    realtime_unavailable_reason,
)
from percival.compliance.audit import record_event
from percival.compliance.consent import (
    CONSENT_REQUIRED,
    CONSENT_REQUIRED_MESSAGE,
    consent_missing,
    record_consent_missing,
)
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.ingestion.models import (
    FailureStage,
    InvalidTransitionError,
    Session,
    SessionStatus,
)
from percival.ingestion.storage import chunk_key, upload_audio
from percival.ingestion.streaming import (
    MalformedChunkFrameError,
    UnsupportedCodecError,
    UnsupportedSampleRateError,
    classify_chunk_sequence,
    is_idle_timed_out,
    parse_chunk_frame,
    pcm16_seconds,
    record_pause_end,
    record_pause_start,
    validate_codec,
    validate_sample_rate,
)
from percival.platform.auth import TenantContext, authenticate
from percival.transcripts.finalize import complete_session, fail_session
from percival.transcripts.service import append_segment, get_or_create_transcript

if TYPE_CHECKING:
    from percival.aimodels import ASRProfile
    from percival.asr.base import RealtimeASRSession

logger = logging.getLogger(__name__)

session_stream_router = APIRouter(prefix="/sessions", tags=["sessions"])

REALTIME_UNAVAILABLE = asr_registry.REALTIME_UNAVAILABLE
STREAM_FORMAT_UNSUPPORTED = asr_registry.STREAM_FORMAT_UNSUPPORTED
# Audit `error` for a stream whose format is fine but whose realtime
# provider has no credentials configured.
_CREDENTIALS_MISSING = "credentials_not_configured"
_REALTIME_UNAVAILABLE_MESSAGE = {
    "type": "error",
    "code": REALTIME_UNAVAILABLE,
    "message": (
        "Live transcription is unavailable for this session. Audio is still received and "
        "stored, but it will not be transcribed: the session will end as failed."
    ),
}

# asyncio.create_task() results must be referenced somewhere or the task can
# be garbage-collected mid-execution (a documented asyncio gotcha) -- this
# set is that reference, with each task removing itself when done.
_background_watchdogs: set[asyncio.Task[None]] = set()

WS_CLOSE_AUTH_FAILED = 4000
WS_CLOSE_SESSION_NOT_FOUND = 4001
WS_CLOSE_INVALID_STATE = 4002
# Unsupported codec or sample rate.
WS_CLOSE_UNSUPPORTED_CODEC = 4003
WS_CLOSE_PROTOCOL_ERROR = 4004
# The tenant is consent_required and the session has no attestation.
WS_CLOSE_CONSENT_REQUIRED = 4005


async def _authenticate_ws(websocket: WebSocket) -> TenantContext | None:
    raw_key = None
    auth_header = websocket.headers.get("authorization")
    if auth_header and auth_header.startswith("Bearer "):
        raw_key = auth_header.removeprefix("Bearer ").strip()
    if raw_key is None:
        # Browsers cannot set custom headers on a WebSocket handshake --
        # query-param auth is the standard fallback for browser JS clients.
        raw_key = websocket.query_params.get("token")
    if not raw_key:
        return None

    async with get_session_factory()() as db:
        record = await authenticate(db, raw_key)
        await db.commit()
        if record is None:
            return None
        return TenantContext(tenant_id=record.tenant_id, api_key_id=record.id, scopes=record.scopes)


async def _idle_watchdog(
    tenant_id: str,
    session_id: str,
    timeout_seconds: float,
    *,
    realtime_provider: str | None = None,
) -> None:
    """Spawned when a connection ends without a clean 'end'. If nothing
    reconnects and keeps last_chunk_at fresh before the timeout elapses,
    finalizes the session with whatever audio arrived (specs/audio-
    ingestion: Idle timeout). Safe to have multiple in flight (e.g. rapid
    disconnect/reconnect cycles each spawn one) -- only the one that finds
    the session still genuinely stale at wake-time acts, and a losing
    InvalidTransitionError (someone else already finalized it) is expected,
    not an error.

    Sessions with a realtime bridge (realtime_provider set: the bridge's
    provider name, recorded in the completion details) already have every
    segment persisted live (each was written to the DB as it finalized, see
    api/v1/session_stream.py's _on_final_segment) -- there's no separate
    ASR job to run, so timing out here goes straight to complete_session()
    (COMPLETED, or FAILED no_speech_detected when nothing was recognised).

    A session without a live transcription -- lost, never possible for its
    format, or without provider credentials (Session.realtime_unavailable,
    or no bridge at all) -- goes to FAILED with the session's
    realtime_unavailable_code: its audio has no transcript. Before WP4b the
    no-bridge case was left in PROCESSING with nothing to move it on."""
    await asyncio.sleep(timeout_seconds)
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        session = await repo.get(session_id)
        if session is None or session.status_enum() != SessionStatus.ACTIVE:
            return
        reference_time = session.last_chunk_at or session.updated_at
        if not is_idle_timed_out(reference_time, timeout_seconds=timeout_seconds):
            return

        if session.realtime_unavailable or realtime_provider is None:
            session.stream_interrupted = True
            await fail_session(
                db,
                None,
                tenant_id=tenant_id,
                session_id=session_id,
                error_code=session.realtime_unavailable_code or REALTIME_UNAVAILABLE,
                stage=FailureStage.REALTIME,
                details={"idle_timeout": True},
            )
            return

        try:
            session.transition(SessionStatus.PROCESSING)
        except InvalidTransitionError:
            return
        session.stream_interrupted = True
        await db.flush()
        await complete_session(
            db,
            None,
            tenant_id=tenant_id,
            session_id=session_id,
            transcribed_details={"provider": realtime_provider, "idle_timeout": True},
            stage=FailureStage.REALTIME,
        )
        await db.commit()


async def _mark_realtime_unavailable(
    tenant_id: str, session_id: str, cause: str, *, code: str = REALTIME_UNAVAILABLE
) -> None:
    """Records, once per session, that (part of) its audio is not
    live-transcribed: the flag and error code the end-of-stream paths read,
    and an audit event with the cause -- an error class name (never its
    message) or a reason code."""
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        session = await repo.get(session_id)
        if session is None or session.realtime_unavailable:
            return
        session.realtime_unavailable = True
        session.realtime_unavailable_code = code
        await record_event(
            db,
            tenant_id=tenant_id,
            action="session.realtime_unavailable",
            actor_type="system",
            resource_type="session",
            resource_id=session_id,
            details={"error": cause},
        )
        await db.commit()


async def _session_status(tenant_id: str, session_id: str) -> str | None:
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        session = await repo.get(session_id)
        return session.status if session is not None else None


async def _fail_without_transcript(tenant_id: str, session_id: str) -> None:
    """The stream ended cleanly but (part of) its audio was never
    live-transcribed: fail the session with the cause recorded on it."""
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        session = await repo.get(session_id)
        code = (session.realtime_unavailable_code if session is not None else None) or (
            REALTIME_UNAVAILABLE
        )
        await fail_session(
            db,
            None,
            tenant_id=tenant_id,
            session_id=session_id,
            error_code=code,
            stage=FailureStage.REALTIME,
        )


async def _close_transcriber(exit_stack: AsyncExitStack, session_id: str) -> None:
    """Closes a realtime transcriber that has already failed; a second
    failure while closing is only logged."""
    try:
        await exit_stack.aclose()
    except Exception as exc:
        logger.warning(
            "Closing the broken realtime transcriber of session %s failed (%s)",
            session_id,
            type(exc).__name__,
        )


@session_stream_router.websocket("/{session_id}/stream")
async def stream_session_audio(websocket: WebSocket, session_id: str) -> None:
    tenant = await _authenticate_ws(websocket)
    if tenant is None:
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="Invalid or missing API key.")
        return
    if "sessions:write" not in tenant.scopes:
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="Missing sessions:write scope.")
        return

    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
        session = await repo.get(session_id)
        if session is None:
            await websocket.close(code=WS_CLOSE_SESSION_NOT_FOUND, reason="Session not found.")
            return
        if session.status_enum() not in (SessionStatus.CREATED, SessionStatus.ACTIVE):
            await websocket.close(
                code=WS_CLOSE_INVALID_STATE,
                reason=f"Session is {session.status!r}, cannot stream.",
            )
            return

    await websocket.accept()

    try:
        raw = await websocket.receive_text()
    except WebSocketDisconnect:
        return
    try:
        handshake = json.loads(raw)
    except json.JSONDecodeError:
        await websocket.close(
            code=WS_CLOSE_PROTOCOL_ERROR, reason="Expected a JSON 'start' message."
        )
        return
    if handshake.get("type") != "start":
        await websocket.close(
            code=WS_CLOSE_PROTOCOL_ERROR, reason="First message must be type 'start'."
        )
        return

    codec = handshake.get("codec", "")
    try:
        validate_codec(codec)
    except UnsupportedCodecError as exc:
        await websocket.send_json(
            {"type": "error", "code": "unsupported_codec", "message": str(exc)}
        )
        await websocket.close(code=WS_CLOSE_UNSUPPORTED_CODEC, reason=str(exc))
        return
    try:
        sample_rate = validate_sample_rate(codec, handshake.get("sample_rate"))
    except UnsupportedSampleRateError as exc:
        # Before WP6 any value (missing, a string, 12345 Hz) was accepted and
        # the session only failed at the end of the stream.
        await websocket.send_json(
            {"type": "error", "code": "unsupported_sample_rate", "message": str(exc)}
        )
        await websocket.close(code=WS_CLOSE_UNSUPPORTED_CODEC, reason="Unsupported sample rate.")
        return

    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
        session = await repo.get(session_id)
        if session is None:
            await websocket.close(code=WS_CLOSE_SESSION_NOT_FOUND, reason="Session not found.")
            return
        # specs/compliance-security: a consent_required tenant's session
        # needs its attestation before any audio is accepted.
        if await consent_missing(db, tenant_id=tenant.tenant_id, attested=session.consent_attested):
            await record_consent_missing(
                db,
                tenant_id=tenant.tenant_id,
                actor_id=tenant.api_key_id,
                session_id=session_id,
                via="stream",
            )
            await db.commit()
            await websocket.send_json(
                {"type": "error", "code": CONSENT_REQUIRED, "message": CONSENT_REQUIRED_MESSAGE}
            )
            await websocket.close(
                code=WS_CLOSE_CONSENT_REQUIRED, reason="Consent attestation required."
            )
            return
        if session.status_enum() == SessionStatus.CREATED:
            session.transition(SessionStatus.ACTIVE)
        session.stream_codec = codec
        session.stream_sample_rate = sample_rate
        session.last_chunk_at = datetime.now(UTC)
        last_ack_seq = session.last_ack_seq
        accepted_audio_bytes = session.stream_audio_bytes or 0
        session_locale = session.locale
        # An earlier connection of this session already lost live
        # transcription: part of its audio has no transcript either way.
        previously_lost = session.realtime_unavailable
        previous_code = session.realtime_unavailable_code
        await db.commit()

    # specs/transcription: Streaming transcription with interim results --
    # only formats the asr.realtime adapter accepts are bridged live (today
    # pcm16 @ 24000 Hz, see asr/openai_realtime.py for why), and only when
    # its provider credentials are configured. Anything else still streams
    # and stores, but has no transcript: the session is flagged now, the
    # client is told in `started`, and the session fails at the end of the
    # stream with the reason as error code (WP4b; it used to stay
    # `processing` forever).
    transcriber: RealtimeASRSession | None = None
    realtime_enabled = realtime_asr_available(codec, sample_rate)
    realtime_lost = previously_lost
    not_live_code: str | None = None
    if previously_lost:
        not_live_code = previous_code or REALTIME_UNAVAILABLE
    elif not realtime_enabled:
        not_live_code = realtime_unavailable_reason(codec, sample_rate) or REALTIME_UNAVAILABLE
        logger.warning(
            "Stream of session %s (%s @ %s) will not be live-transcribed (%s); audio is still "
            "stored, the session will end failed",
            session_id,
            codec,
            sample_rate,
            not_live_code,
        )
        await _mark_realtime_unavailable(
            tenant.tenant_id,
            session_id,
            _CREDENTIALS_MISSING if not_live_code == REALTIME_UNAVAILABLE else not_live_code,
            code=not_live_code,
        )
        realtime_lost = True

    started: dict[str, object] = {
        "type": "started",
        "session_id": session_id,
        "resumed_from": last_ack_seq,
        "live_transcription": not_live_code is None,
    }
    if not_live_code is not None:
        started["live_transcription_error"] = not_live_code
    await websocket.send_json(started)

    is_paused = False
    ended_cleanly = False
    idle_timeout = get_settings().stream_idle_timeout_seconds
    language = session_locale.split("-")[0] if session_locale else None
    # This connection's transcriber starts its audio clock at 0. After a
    # reconnect, its segment times are shifted by the audio the session
    # already accepted on earlier connections, so they continue from there
    # instead of overlapping the earlier segments (WP6).
    clock_offset_seconds = (
        pcm16_seconds(accepted_audio_bytes, sample_rate) if codec == "pcm16" else 0.0
    )

    async def _on_interim(item_id: str, delta: str) -> None:
        with suppress(Exception):  # connection may already be closing
            await websocket.send_json(
                {"type": "transcript", "partial": True, "item_id": item_id, "delta": delta}
            )

    async def _on_final_segment(segment: TranscriptSegment) -> None:
        # Only ever called by the transcriber itself, so it exists by now.
        assert transcriber is not None
        if not segment.text.strip():
            # A turn with no recognised speech: nothing to cite or extract.
            return
        if clock_offset_seconds:
            segment = segment.model_copy(
                update={
                    "start_seconds": segment.start_seconds + clock_offset_seconds,
                    "end_seconds": segment.end_seconds + clock_offset_seconds,
                }
            )
        # The catalog profile behind the adapter, for usage pricing. Real
        # adapters expose it; a test double may not (the transcript is then
        # reported unpriced rather than priced by a guess).
        profile: ASRProfile | None = getattr(transcriber, "profile", None)
        async with get_session_factory()() as seg_db:
            transcript = await get_or_create_transcript(
                seg_db,
                tenant_id=tenant.tenant_id,
                session_id=session_id,
                provider=transcriber.name,
                model=transcriber.model,
                language=language,
                locale_pack_used=transcriber.locale_pack_used,
                locale_pack_fallback=transcriber.locale_pack_fallback,
                timing_source=transcriber.timing_source,
                profile_key=profile.key if profile is not None else None,
                price_per_minute_usd=profile.price_per_minute_usd if profile is not None else None,
            )
            row = await append_segment(
                seg_db, tenant_id=tenant.tenant_id, transcript=transcript, segment=segment
            )
            await seg_db.commit()
        with suppress(Exception):  # connection may already be closing
            await websocket.send_json(
                {
                    "type": "transcript",
                    "partial": False,
                    "segment": {
                        "index": row.index,
                        "text": row.text,
                        "start_seconds": row.start_seconds,
                        "end_seconds": row.end_seconds,
                        "confidence": row.confidence,
                        "low_confidence": row.low_confidence,
                    },
                }
            )

    async def _lose_realtime(cause: BaseException, when: str) -> None:
        nonlocal realtime_lost
        logger.warning(
            "Live transcription of session %s unavailable (%s %s); audio is still stored, "
            "the session will end failed",
            session_id,
            type(cause).__name__,
            when,
        )
        realtime_lost = True
        await _mark_realtime_unavailable(tenant.tenant_id, session_id, type(cause).__name__)
        with suppress(Exception):  # connection may already be closing
            await websocket.send_json(_REALTIME_UNAVAILABLE_MESSAGE)

    exit_stack = AsyncExitStack()
    if realtime_enabled and previously_lost:
        with suppress(Exception):
            await websocket.send_json(_REALTIME_UNAVAILABLE_MESSAGE)
    elif realtime_enabled:
        try:
            transcriber = await exit_stack.enter_async_context(
                get_asr_realtime(
                    language=language,
                    locale=session_locale,
                    on_interim=_on_interim,
                    on_final_segment=_on_final_segment,
                )
            )
        except Exception as exc:
            # E.g. HTTP 429 from the provider. Degrade to the stored-audio
            # path instead of letting the exception kill the socket.
            await _close_transcriber(exit_stack, session_id)
            await _lose_realtime(exc, "opening the provider session")

    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break

            text = message.get("text")
            frame_bytes = message.get("bytes")

            if text is not None:
                try:
                    control = json.loads(text)
                except json.JSONDecodeError:
                    await websocket.send_json(
                        {"type": "error", "code": "protocol_error", "message": "Malformed JSON."}
                    )
                    continue
                msg_type = control.get("type")

                if msg_type == "pause":
                    if not is_paused:
                        is_paused = True
                        async with get_session_factory()() as db:
                            repo = await TenantScopedRepository.create(
                                db, tenant.tenant_id, Session
                            )
                            session = await repo.get(session_id)
                            if session is not None:
                                session.paused_intervals = record_pause_start(
                                    session.paused_intervals, at=datetime.now(UTC)
                                )
                                await db.commit()
                    await websocket.send_json({"type": "state", "status": "paused"})

                elif msg_type == "resume":
                    if is_paused:
                        is_paused = False
                        async with get_session_factory()() as db:
                            repo = await TenantScopedRepository.create(
                                db, tenant.tenant_id, Session
                            )
                            session = await repo.get(session_id)
                            if session is not None:
                                session.paused_intervals = record_pause_end(
                                    session.paused_intervals, at=datetime.now(UTC)
                                )
                                await db.commit()
                    await websocket.send_json({"type": "state", "status": "active"})

                elif msg_type == "end":
                    async with get_session_factory()() as db:
                        repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
                        session = await repo.get(session_id)
                        if session is not None:
                            session.transition(SessionStatus.PROCESSING)
                            await db.commit()
                    await websocket.send_json({"type": "state", "status": "processing"})
                    ended_cleanly = True
                    break

                else:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "code": "protocol_error",
                            "message": f"Unknown message type {msg_type!r}.",
                        }
                    )

            elif frame_bytes is not None:
                try:
                    seq, audio = parse_chunk_frame(frame_bytes)
                except MalformedChunkFrameError as exc:
                    await websocket.send_json(
                        {"type": "error", "code": "protocol_error", "message": str(exc)}
                    )
                    continue

                async with get_session_factory()() as db:
                    repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
                    session = await repo.get(session_id)
                    if session is None:
                        await websocket.close(code=WS_CLOSE_SESSION_NOT_FOUND)
                        return
                    current_last_ack = session.last_ack_seq

                if is_paused:
                    await websocket.send_json({"type": "ack", "seq": seq, "discarded": True})
                    continue

                outcome = classify_chunk_sequence(current_last_ack, seq)
                if outcome.kind == "duplicate":
                    await websocket.send_json({"type": "ack", "seq": seq, "duplicate": True})
                    continue
                if outcome.kind == "gap":
                    await websocket.send_json(
                        {"type": "gap", "expected": outcome.expected, "got": seq}
                    )
                    # Detection, not rejection -- spec says report, not reject.

                if transcriber is not None:
                    try:
                        await transcriber.append_pcm16(audio)
                    except Exception as exc:
                        # The provider connection broke mid-stream. Close
                        # what is left (segments already final are kept),
                        # then go on storing audio without live transcription.
                        await _close_transcriber(exit_stack, session_id)
                        transcriber = None
                        await _lose_realtime(exc, "while streaming")

                key = chunk_key(tenant.tenant_id, session_id, seq)
                await upload_audio(key, audio, content_type=f"audio/{codec}")

                async with get_session_factory()() as db:
                    repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
                    session = await repo.get(session_id)
                    if session is not None:
                        prior = session.last_ack_seq
                        session.last_ack_seq = seq if prior is None else max(seq, prior)
                        session.last_chunk_at = datetime.now(UTC)
                        session.stream_audio_bytes = (session.stream_audio_bytes or 0) + len(audio)
                        await db.commit()

                await websocket.send_json({"type": "ack", "seq": seq})

    except WebSocketDisconnect:
        pass
    finally:
        # Closes the transcriber (if any) in this same task -- flushes any
        # in-flight utterance and waits for its final segment before we
        # decide what to do next. Must happen before the ended_cleanly
        # branch below, which relies on every segment already being
        # persisted.
        await exit_stack.aclose()

    if ended_cleanly and (realtime_lost or transcriber is None):
        # (Part of) this session's audio was never live-transcribed -- lost,
        # or never possible for its format/credentials: the stored audio has
        # no transcript. Say so explicitly rather than completing.
        await _fail_without_transcript(tenant.tenant_id, session_id)
        with suppress(Exception):  # best-effort, connection may already be gone
            await websocket.send_json({"type": "state", "status": "failed"})
        await websocket.close(code=1000, reason="Session ended.")
        return

    if ended_cleanly and transcriber is not None:
        # Webhooks are queued for the worker (http_client=None): the client
        # waiting for the final state never waits on a tenant's endpoint.
        # complete_session fails the session instead (no_speech_detected)
        # when nothing was recognised, so report what it actually did.
        async with get_session_factory()() as db:
            await complete_session(
                db,
                None,
                tenant_id=tenant.tenant_id,
                session_id=session_id,
                transcribed_details={"provider": transcriber.name},
                stage=FailureStage.REALTIME,
            )
            await db.commit()
        final_status = await _session_status(tenant.tenant_id, session_id) or "failed"
        with suppress(Exception):  # best-effort, connection may already be gone
            await websocket.send_json({"type": "state", "status": final_status})
        await websocket.close(code=1000, reason="Session ended.")
        return

    task = asyncio.create_task(
        _idle_watchdog(
            tenant.tenant_id,
            session_id,
            idle_timeout,
            realtime_provider=transcriber.name if transcriber is not None else None,
        )
    )
    _background_watchdogs.add(task)
    task.add_done_callback(_background_watchdogs.discard)
