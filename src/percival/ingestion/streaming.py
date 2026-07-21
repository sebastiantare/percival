"""Real-time audio streaming protocol logic -- specs/audio-ingestion:
Real-time audio streaming, Disconnect resilience, Session control commands.

Deliberately separated from the WebSocket I/O itself (percival.api.v1.
session_stream): sequence classification, codec validation, chunk framing,
idle-timeout, and pause-interval bookkeeping are all pure functions here,
independently unit-testable without a live socket. The WS handler is a thin
wrapper that calls these and does I/O.
"""

import struct
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

SUPPORTED_CODECS = frozenset({"pcm16", "opus"})

_SEQ_HEADER = struct.Struct(">I")  # 4-byte big-endian unsigned int, one per binary frame


class UnsupportedCodecError(ValueError):
    def __init__(self, codec: str) -> None:
        self.codec = codec
        super().__init__(
            f"Unsupported codec {codec!r}. Supported: {sorted(SUPPORTED_CODECS)}"
        )


def validate_codec(codec: str) -> None:
    if codec not in SUPPORTED_CODECS:
        raise UnsupportedCodecError(codec)


class MalformedChunkFrameError(ValueError):
    pass


def encode_chunk_frame(seq: int, audio: bytes) -> bytes:
    return _SEQ_HEADER.pack(seq) + audio


def parse_chunk_frame(frame: bytes) -> tuple[int, bytes]:
    if len(frame) < _SEQ_HEADER.size:
        raise MalformedChunkFrameError(
            f"Frame too short to contain a {_SEQ_HEADER.size}-byte sequence header "
            f"(got {len(frame)} bytes)."
        )
    (seq,) = _SEQ_HEADER.unpack(frame[: _SEQ_HEADER.size])
    return seq, frame[_SEQ_HEADER.size :]


@dataclass(frozen=True)
class SequenceOutcome:
    kind: Literal["accepted", "duplicate", "gap"]
    expected: int | None = None


def classify_chunk_sequence(last_ack_seq: int | None, seq: int) -> SequenceOutcome:
    """Sequence numbers are 0-indexed; the first chunk of a session is 0.

    - `duplicate`: seq already acked (a resend after reconnect) -- the
      caller must not reprocess it, only re-ack (specs: "accepts the chunks
      exactly once").
    - `gap`: seq skips ahead of what's expected -- caller should report it
      (specs: "use sequence numbers to detect and report gaps") but this
      function doesn't decide whether that's fatal; the caller does.
    - `accepted`: exactly the next expected chunk.
    """
    expected = 0 if last_ack_seq is None else last_ack_seq + 1
    if seq < expected:
        return SequenceOutcome(kind="duplicate")
    if seq == expected:
        return SequenceOutcome(kind="accepted")
    return SequenceOutcome(kind="gap", expected=expected)


def is_idle_timed_out(
    last_activity_at: datetime, *, timeout_seconds: float, now: datetime | None = None
) -> bool:
    now = now or datetime.now(UTC)
    return (now - last_activity_at).total_seconds() >= timeout_seconds


class NoOpenPauseIntervalError(ValueError):
    pass


def record_pause_start(
    paused_intervals: list[dict[str, Any]], *, at: datetime
) -> list[dict[str, Any]]:
    return [*paused_intervals, {"start": at.isoformat(), "end": None}]


def record_pause_end(
    paused_intervals: list[dict[str, Any]], *, at: datetime
) -> list[dict[str, Any]]:
    if not paused_intervals or paused_intervals[-1]["end"] is not None:
        raise NoOpenPauseIntervalError("No open pause interval to close.")
    closed = {**paused_intervals[-1], "end": at.isoformat()}
    return [*paused_intervals[:-1], closed]
