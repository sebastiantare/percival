"""Declarative base and common mixins for all Percival models.

Every tenant-owned table uses TenantScopedMixin so tenant_id is present and
indexed from day one -- see openspec specs/api-platform (multi-tenant
isolation) and design.md D6.
"""

from datetime import UTC, datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from ulid import ULID


def new_ulid() -> str:
    return str(ULID())


class Base(DeclarativeBase):
    pass


class IdMixin:
    """ULID primary key. ULIDs are lexicographically sortable and
    collision-safe without a central sequence -- suited to a system that
    will eventually shard or replicate across regions."""

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=new_ulid)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )


class TenantScopedMixin:
    """Every tenant-owned row carries tenant_id. Repository layer (task 1.5)
    requires this column to be present on every query -- see
    specs/api-platform: Multi-tenant isolation."""

    tenant_id: Mapped[str] = mapped_column(String(26), index=True, nullable=False)
