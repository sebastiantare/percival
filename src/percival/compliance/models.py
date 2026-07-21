"""Append-only audit log -- specs/compliance-security: Immutable audit log."""

from sqlalchemy import JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, TenantScopedModel, TimestampMixin


class AuditEvent(Base, TenantScopedModel, TimestampMixin):
    """One row per audited action. Never updated or deleted by application
    code -- see percival.compliance.audit.record_event, the only writer.
    RLS-protected like any business resource accessed after a tenant is
    already established (contrast percival.platform.models.ApiKey, which is
    exempt for the auth-bootstrap reason documented there)."""

    __tablename__ = "audit_events"

    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)  # api_key | system
    actor_id: Mapped[str | None] = mapped_column(String(26), nullable=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)  # e.g. "session.created"
    resource_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(26), nullable=True)
    details: Mapped[dict[str, object] | None] = mapped_column(JSON, nullable=True)
