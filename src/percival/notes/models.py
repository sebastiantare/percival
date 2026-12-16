"""Clinical note artifacts -- specs/note-generation: Specialty and format lenses
(each note a separate artifact), Note editing with authorship tracking,
Sign-off state machine; plan 2026-11-22 section 3.3 rule 5 (provenance and
usage recorded with every generated artifact).

Three tables, all tenant-scoped with RLS (migrations c4f7a2e9d1b5 and
e9b3d6a1f4c8), all written only by notes/service.py:

- notes: one row per generated note -- the session, the extraction (id and
  version) it was built from, the lens (key and version), the sign-off
  state (draft -> signed, signer reference and time) and a pointer to the
  current version. Regenerating with another lens creates another row; no
  row is ever repurposed. A database trigger rejects any UPDATE of a row
  that is already signed.
- note_versions: immutable snapshots of the note's sections (1, 2, ... per
  note). Version 1 is the AI draft and carries the LLM provenance and
  usage; every edit inserts the next version, recording which professional
  made it. Triggers reject UPDATE, and INSERT for a signed note.
- note_addenda: corrections added after signing, linked to the signed note
  (1, 2, ... per note). Immutable (trigger).

DELETE stays possible on all three, for retention and erasure.
"""

from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, TenantScopedModel, TimestampMixin

NoteStatus = Literal["draft", "signed"]
NoteTrigger = Literal["auto", "request"]
VersionAuthor = Literal["ai", "professional"]
ChangeKind = Literal["generated", "section_edited", "section_added"]

STATUS_DRAFT: NoteStatus = "draft"
STATUS_SIGNED: NoteStatus = "signed"


class Note(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "notes"
    __table_args__ = (UniqueConstraint("session_id", "job_id", name="uq_notes_session_job"),)

    session_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("sessions.id"), index=True, nullable=False
    )
    extraction_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("extractions.id"), nullable=False
    )
    extraction_version: Mapped[int] = mapped_column(Integer, nullable=False)
    lens: Mapped[str] = mapped_column(String(50), nullable=False)
    lens_version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=STATUS_DRAFT)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Distinct facts flagged needs_review that the current version cites.
    needs_review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    # The ARQ job that generated the note: a retried job finds its own note
    # and stops instead of writing a second one.
    job_id: Mapped[str | None] = mapped_column(String(120), nullable=True)

    # Sign-off (decision B7: the professional reference is supplied by the
    # client under the tenant's API key; the backend has no per-doctor auth).
    signed_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    signed_version: Mapped[int | None] = mapped_column(Integer, nullable=True)

    @property
    def is_signed(self) -> bool:
        return self.status == STATUS_SIGNED


class NoteVersion(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "note_versions"
    __table_args__ = (UniqueConstraint("note_id", "version", name="uq_note_versions_note_version"),)

    note_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("notes.id"), index=True, nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # [NoteSection.model_dump()] (notes/schema.py), in lens order; sections a
    # professional added come after the lens's own.
    sections: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    author_type: Mapped[str] = mapped_column(String(20), nullable=False)
    # The professional reference for an edit; null for the AI draft.
    author_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    change_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    section_key: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # [DiscardedCitation.model_dump()] -- citations the stage removed from the
    # AI draft (paths and reasons, never text). Carried over by edits.
    discarded_citations: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    # Paths of extraction facts no section of the AI draft cites.
    uncited_facts: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    needs_review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # LLM provenance and usage (the AI draft only; null/zero for edits and
    # for a draft built without a model call, i.e. an extraction without
    # facts).
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    requested_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    profile_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_read_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_creation_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    llm_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class NoteAddendum(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "note_addenda"
    __table_args__ = (
        UniqueConstraint("note_id", "sequence", name="uq_note_addenda_note_sequence"),
    )

    note_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("notes.id"), index=True, nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    author_ref: Mapped[str] = mapped_column(String(200), nullable=False)
