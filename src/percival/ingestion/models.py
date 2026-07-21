"""Consultation session -- specs/audio-ingestion: Consultation session lifecycle."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Integer, String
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
