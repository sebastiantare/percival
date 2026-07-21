"""Real-time audio streaming WebSocket -- specs/audio-ingestion: Real-time
audio streaming, Disconnect resilience, Session control commands.

Protocol (see percival.ingestion.streaming for the pure logic):

Client -> server:
  text  {"type": "start", "codec": "pcm16"|"opus", "sample_rate": int}
        (first message only; codec is validated before anything else)
  text  {"type": "pause" | "resume" | "end"}
  bytes 4-byte big-endian seq prefix + raw audio (one chunk per frame)

Server -> client:
  text  {"type": "started", "session_id": ..., "resumed_from": int|null}
  text  {"type": "ack", "seq": int, "duplicate"?: true, "discarded"?: true}
  text  {"type": "gap", "expected": int, "got": int}
  text  {"type": "state", "status": "active"|"paused"|"processing"}
  text  {"type": "error", "code": str, "message": str}

Close codes are in the 4000-4999 private-use range (RFC 6455 7.4.2), never
the standard 1000-2999 range which the ASGI/browser stack partly owns.

DB access pattern: each discrete operation (handshake, one chunk's ack, one
control command) opens and commits its own short-lived session, rather than
holding one open transaction for the whole connection's lifetime -- a live
consultation can run 30+ minutes, and holding one transaction open that long
(uncommitted, holding a connection out of the pool) is worse than the
overhead of many short ones.
"""

import asyncio
import json
from datetime import UTC, datetime

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.ingestion.models import InvalidTransitionError, Session, SessionStatus
from percival.ingestion.storage import chunk_key, upload_audio
from percival.ingestion.streaming import (
    MalformedChunkFrameError,
    UnsupportedCodecError,
    classify_chunk_sequence,
    is_idle_timed_out,
    parse_chunk_frame,
    record_pause_end,
    record_pause_start,
    validate_codec,
)
from percival.platform.auth import TenantContext, authenticate

session_stream_router = APIRouter(prefix="/sessions", tags=["sessions"])

# asyncio.create_task() results must be referenced somewhere or the task can
# be garbage-collected mid-execution (a documented asyncio gotcha) -- this
# set is that reference, with each task removing itself when done.
_background_watchdogs: set[asyncio.Task[None]] = set()

WS_CLOSE_AUTH_FAILED = 4000
WS_CLOSE_SESSION_NOT_FOUND = 4001
WS_CLOSE_INVALID_STATE = 4002
WS_CLOSE_UNSUPPORTED_CODEC = 4003
WS_CLOSE_PROTOCOL_ERROR = 4004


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


async def _idle_watchdog(tenant_id: str, session_id: str, timeout_seconds: float) -> None:
    """Spawned when a connection ends without a clean 'end'. If nothing
    reconnects and keeps last_chunk_at fresh before the timeout elapses,
    finalizes the session with whatever audio arrived (specs/audio-
    ingestion: Idle timeout). Safe to have multiple in flight (e.g. rapid
    disconnect/reconnect cycles each spawn one) -- only the one that finds
    the session still genuinely stale at wake-time acts, and a losing
    InvalidTransitionError (someone else already finalized it) is expected,
    not an error."""
    await asyncio.sleep(timeout_seconds)
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        session = await repo.get(session_id)
        if session is None or session.status_enum() != SessionStatus.ACTIVE:
            return
        reference_time = session.last_chunk_at or session.updated_at
        if not is_idle_timed_out(reference_time, timeout_seconds=timeout_seconds):
            return
        try:
            session.transition(SessionStatus.PROCESSING)
        except InvalidTransitionError:
            return
        session.stream_interrupted = True
        await db.commit()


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
    sample_rate = handshake.get("sample_rate")

    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
        session = await repo.get(session_id)
        if session is None:
            await websocket.close(code=WS_CLOSE_SESSION_NOT_FOUND, reason="Session not found.")
            return
        if session.status_enum() == SessionStatus.CREATED:
            session.transition(SessionStatus.ACTIVE)
        session.stream_codec = codec
        session.stream_sample_rate = sample_rate
        session.last_chunk_at = datetime.now(UTC)
        last_ack_seq = session.last_ack_seq
        await db.commit()

    await websocket.send_json(
        {"type": "started", "session_id": session_id, "resumed_from": last_ack_seq}
    )

    is_paused = False
    ended_cleanly = False
    idle_timeout = get_settings().stream_idle_timeout_seconds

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
                    await websocket.close(code=1000, reason="Session ended.")
                    return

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

                key = chunk_key(tenant.tenant_id, session_id, seq)
                await upload_audio(key, audio, content_type=f"audio/{codec}")

                async with get_session_factory()() as db:
                    repo = await TenantScopedRepository.create(db, tenant.tenant_id, Session)
                    session = await repo.get(session_id)
                    if session is not None:
                        prior = session.last_ack_seq
                        session.last_ack_seq = seq if prior is None else max(seq, prior)
                        session.last_chunk_at = datetime.now(UTC)
                        await db.commit()

                await websocket.send_json({"type": "ack", "seq": seq})

    except WebSocketDisconnect:
        pass
    finally:
        if not ended_cleanly:
            task = asyncio.create_task(_idle_watchdog(tenant.tenant_id, session_id, idle_timeout))
            _background_watchdogs.add(task)
            task.add_done_callback(_background_watchdogs.discard)
