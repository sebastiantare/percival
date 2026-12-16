"""Consultation session -- specs/audio-ingestion: Consultation session lifecycle."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, TenantScopedModel, TimestampMixin


class SessionStatus(StrEnum):
    CREATED = "created"
    ACTIVE = "active"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset(
    {SessionStatus.COMPLETED, SessionStatus.FAILED, SessionStatus.CANCELLED}
)

# Every non-terminal status can move to failed/cancelled at any time (specs/
# audio-ingestion: failed/cancelled reachable from any non-terminal state),
# plus its own forward progression. CREATED -> PROCESSING (skipping ACTIVE)
# is the batch-upload path: there's no live "in progress" phase once a
# complete file has been uploaded, unlike WebSocket streaming, which passes
# through ACTIVE while audio is arriving live (specs/audio-ingestion:
# Batch audio upload vs. Real-time audio streaming).
ALLOWED_TRANSITIONS: dict[SessionStatus, frozenset[SessionStatus]] = {
    SessionStatus.CREATED: frozenset(
        {
            SessionStatus.ACTIVE,
            SessionStatus.PROCESSING,
            SessionStatus.FAILED,
            SessionStatus.CANCELLED,
        }
    ),
    SessionStatus.ACTIVE: frozenset(
        {SessionStatus.PROCESSING, SessionStatus.FAILED, SessionStatus.CANCELLED}
    ),
    SessionStatus.PROCESSING: frozenset(
        {SessionStatus.COMPLETED, SessionStatus.FAILED, SessionStatus.CANCELLED}
    ),
    SessionStatus.COMPLETED: frozenset(),
    SessionStatus.FAILED: frozenset(),
    SessionStatus.CANCELLED: frozenset(),
}


class InvalidTransitionError(ValueError):
    def __init__(self, current: SessionStatus, target: SessionStatus) -> None:
        self.current = current
        self.target = target
        super().__init__(f"Cannot transition session from {current!r} to {target!r}.")


class ConsultationMode(StrEnum):
    PRESENTIAL = "presential"
    REMOTE = "remote"


class FailureStage(StrEnum):
    """The pipeline stage a `failed` session failed in (Session.error_stage,
    GET /v1/sessions/{id}, the session.failed webhook)."""

    # The batch ASR job of an uploaded file (or queuing it).
    TRANSCRIPTION = "transcription"
    # Live transcription of a WebSocket stream.
    REALTIME = "realtime"


class Session(Base, TenantScopedModel, TimestampMixin):
    """The unit of work for a consultation -- specs/audio-ingestion."""

    __tablename__ = "sessions"

    professional_ref: Mapped[str] = mapped_column(String(200), nullable=False)
    patient_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    mode: Mapped[str] = mapped_column(String(20), nullable=False)
    locale: Mapped[str] = mapped_column(String(10), nullable=False, default="es-CL")
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=SessionStatus.CREATED.value
    )
    # Set on batch upload (api/v1/session_audio.py) -- lets the transcription
    # job (transcripts/jobs.py) reconstruct the S3 key without a list call.
    audio_format: Mapped[str | None] = mapped_column(String(10), nullable=True)

    # Consent tracking (structural fields now; enforcement is M5 -- see
    # specs/compliance-security: Patient-consent tracking).
    consent_attested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    consent_method: Mapped[str | None] = mapped_column(String(50), nullable=True)
    consent_attested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Real-time streaming state -- specs/audio-ingestion: Real-time audio
    # streaming, Disconnect resilience, Session control commands.
    # last_ack_seq lives on the row (not in any per-connection object) so a
    # reconnect is just a fresh WebSocket that reads it back from the DB --
    # no separate "resume token" bookkeeping needed.
    stream_codec: Mapped[str | None] = mapped_column(String(20), nullable=True)
    stream_sample_rate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_ack_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_chunk_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_intervals: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, default=list, nullable=False
    )
    stream_interrupted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Bytes of streamed audio accepted (acknowledged and stored, not
    # duplicates, not discarded while paused) over every connection of the
    # session. A reconnect's live transcriber starts its audio clock at 0;
    # the bridge adds the duration of these bytes to its segment times so
    # they continue from the audio already accepted (WP6).
    stream_audio_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    # Set when (part of) a stream is not transcribed live: the provider's
    # realtime session failed to open or broke mid-stream, its credentials
    # are not configured, or the stream's codec/sample rate is one the
    # asr.realtime adapter does not take (api/v1/session_stream.py). Its
    # audio is still stored, but no transcript covers it, so the session
    # ends `failed` instead of `completed`, with realtime_unavailable_code
    # as the error code (realtime_unavailable / stream_format_unsupported;
    # null on rows from before the code existed = realtime_unavailable).
    realtime_unavailable: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    realtime_unavailable_code: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # Why a `failed` session failed (WP6): a machine-readable code and the
    # FailureStage, set by transcripts/finalize.py::fail_session -- the only
    # path to FAILED. Codes only, never provider error text. Null on every
    # other status, and on failed rows from before the columns existed (see
    # failure_reason() for their fallback).
    error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    error_stage: Mapped[str | None] = mapped_column(String(30), nullable=True)

    def failure_reason(self) -> tuple[str | None, str | None]:
        """(error_code, error_stage) for a failed session, (None, None)
        otherwise. A failed row from before WP6 has no stored code: if its
        stream was flagged realtime_unavailable that flag is the cause (the
        only failure such a row can carry a code for); otherwise unknown."""
        if self.status != SessionStatus.FAILED.value:
            return None, None
        if self.error_code is not None:
            return self.error_code, self.error_stage
        if self.realtime_unavailable:
            return (
                self.realtime_unavailable_code or "realtime_unavailable",
                FailureStage.REALTIME.value,
            )
        return None, None

    def status_enum(self) -> SessionStatus:
        return SessionStatus(self.status)

    def validate_transition(self, target: SessionStatus) -> None:
        current = self.status_enum()
        if target not in ALLOWED_TRANSITIONS[current]:
            raise InvalidTransitionError(current, target)

    def transition(self, target: SessionStatus) -> None:
        self.validate_transition(target)
        self.status = target.value

    @property
    def is_terminal(self) -> bool:
        return self.status_enum() in TERMINAL_STATUSES
