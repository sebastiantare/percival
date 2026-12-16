"""Output templates and template outputs -- specs/output-templates: Template
registration, Template versioning and dry-run, Template-mapped output
generation; plan 2026-11-22 section 3.3 rule 5 (every generated artifact
records the provider, model, prompt version and usage that produced it).

Two tenant-scoped tables with RLS (migrations e3a7c1f5b9d2 and
f5c9e3b7d1a4), written only by templates/service.py:

- output_templates: one row per template *version* (name + version unique
  per tenant). Registering under an existing name inserts version + 1;
  a database trigger rejects every UPDATE, so a version -- above all one
  that has produced outputs -- can never change, and the foreign key from
  template_outputs keeps a used version from being deleted.
- template_outputs: one row per generated output -- the session, the
  template name and version (and template row; null for built-ins), the
  extraction (and note) version it was built from, the document, the
  unmapped fields, per-field provenance, and the mapper's LLM provenance and
  usage (summed over its calls). Immutable (trigger); DELETE stays possible
  for retention and erasure. A generation that fails for good stores no row
  (it is audited as output.failed instead).

Built-in templates (soap-json, note-text, full-extraction) are code, not
rows (templates/builtins.py).
"""

from typing import Any, Literal

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, TenantScopedModel, TimestampMixin

OutputMode = Literal["inline", "queued"]


class OutputTemplate(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "output_templates"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "name", "version", name="uq_output_templates_tenant_name_version"
        ),
    )

    name: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    locale: Mapped[str] = mapped_column(String(10), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The tenant's JSON Schema exactly as registered (descriptions,
    # x-percival-format and x-percival-source included).
    json_schema: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    accept_low_confidence: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # sha256 of the registered content: re-registering identical content
    # returns the existing version instead of a new one.
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # [TemplateProblem.model_dump()] -- registration warnings (paths, codes).
    warnings: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    field_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    bound_field_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The API key that registered the version (audit actor).
    created_by: Mapped[str | None] = mapped_column(String(26), nullable=True)


class TemplateOutput(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "template_outputs"
    __table_args__ = (
        UniqueConstraint("session_id", "job_id", name="uq_template_outputs_session_job"),
    )

    session_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("sessions.id"), index=True, nullable=False
    )
    # Null for a built-in template.
    template_id: Mapped[str | None] = mapped_column(
        String(26), ForeignKey("output_templates.id"), index=True, nullable=True
    )
    template_name: Mapped[str] = mapped_column(String(64), nullable=False)
    template_version: Mapped[int] = mapped_column(Integer, nullable=False)
    template_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    extraction_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("extractions.id"), nullable=False
    )
    extraction_version: Mapped[int] = mapped_column(Integer, nullable=False)
    # The note version read (note-bound fields, soap-json, note-text).
    note_id: Mapped[str | None] = mapped_column(String(26), ForeignKey("notes.id"), nullable=True)
    note_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mode: Mapped[str] = mapped_column(String(20), nullable=False)
    # The ARQ job that produced a queued output: a retried job finds its own
    # row and stops instead of writing a second one.
    job_id: Mapped[str | None] = mapped_column(String(120), nullable=True)

    document: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # [UnmappedField / FieldProvenance / DiscardedCitation .model_dump()]
    # (templates/schema.py): paths, codes and segment ids -- no values.
    unmapped_fields: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    field_provenance: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    discarded_citations: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    filled_field_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unmapped_field_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    needs_review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Mapper provenance (null when no model was called: built-ins, fully
    # bound templates, extractions without facts).
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    requested_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    profile_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Usage, summed over every mapper call (groups and the guided retry).
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_read_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_creation_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    llm_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    llm_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
