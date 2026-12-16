"""Extraction artifacts -- specs/clinical-extraction: Regenerable extraction
(immutable versions, priors retrievable); plan 2026-11-22 section 3.3 rule
5 (every artifact records the provider, model and prompt version that
produced it, and its usage).

One row per extraction run of a session, numbered 1, 2, ... per session
(unique (session_id, version)). Rows are only ever inserted, by
extraction/service.py (the only writer); a database trigger rejects any
UPDATE (migration b3e1c9d2a7f4). A run that failed for good is stored too,
with status "failed", no payload and an error code, so a version history
shows every attempt and which model/prompt it used.
"""

from typing import Any, Literal

from sqlalchemy import JSON, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, TenantScopedModel, TimestampMixin

ExtractionStatus = Literal["completed", "failed"]
ExtractionTrigger = Literal["auto", "rerun"]

STATUS_COMPLETED: ExtractionStatus = "completed"
STATUS_FAILED: ExtractionStatus = "failed"


class Extraction(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "extractions"
    __table_args__ = (
        UniqueConstraint("session_id", "version", name="uq_extractions_session_version"),
        UniqueConstraint("session_id", "job_id", name="uq_extractions_session_job"),
    )

    session_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("sessions.id"), index=True, nullable=False
    )
    # Null only on a failed run whose transcript could not be loaded.
    transcript_id: Mapped[str | None] = mapped_column(
        String(26), ForeignKey("transcripts.id"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    # The ARQ job that produced the row: a retried job finds its own row and
    # stops instead of writing a second version.
    job_id: Mapped[str | None] = mapped_column(String(120), nullable=True)

    # ClinicalExtraction.to_payload() (extraction/schema.py); null when failed.
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    fact_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    needs_review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    overall_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    # [{"path": ..., "reason": ...}] -- facts the grounding validator removed;
    # never the values themselves.
    dropped_facts: Mapped[list[dict[str, str]]] = mapped_column(JSON, nullable=False, default=list)
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # The transcript passages to confirm, with the review's own status,
    # provenance and usage (extraction/transcript_review.py::_stored). Null
    # when no review was attempted, and on versions older than the column.
    transcript_review: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # Provenance (null when no model was called: empty transcript, or a
    # failure before the call).
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)  # served model
    requested_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    profile_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_version: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Usage, summed over the guided retry when there was one.
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_read_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_creation_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    llm_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
