"""Webhook endpoints and delivery log -- specs/api-platform: Webhooks for
asynchronous results. Both RLS-protected: created from an already-
authenticated tenant context, same as AuditEvent (contrast ApiKey)."""

from datetime import datetime

from sqlalchemy import ARRAY, JSON, Boolean, ForeignKey, Integer, String
from sqlalchemy import DateTime as SaDateTime
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, TenantScopedModel, TimestampMixin


class WebhookEndpoint(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "webhook_endpoints"

    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    secret: Mapped[str] = mapped_column(String(64), nullable=False)
    # Empty list = subscribed to every event type.
    event_types: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class WebhookDelivery(Base, TenantScopedModel, TimestampMixin):
    __tablename__ = "webhook_deliveries"

    endpoint_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("webhook_endpoints.id"), index=True, nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_attempt_at: Mapped[datetime | None] = mapped_column(SaDateTime(timezone=True))
    next_retry_at: Mapped[datetime | None] = mapped_column(SaDateTime(timezone=True))
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_snippet: Mapped[str | None] = mapped_column(String(500), nullable=True)
