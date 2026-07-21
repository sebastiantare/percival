"""Tenant and API-key models -- specs/api-platform: API-key authentication."""

from datetime import datetime

from sqlalchemy import ARRAY, Boolean, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, IdMixin, TenantScopedMixin, TimestampMixin


class Tenant(Base, IdMixin, TimestampMixin):
    """The root of multi-tenancy. Not itself tenant-scoped."""

    __tablename__ = "tenants"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ApiKey(Base, IdMixin, TimestampMixin, TenantScopedMixin):
    """A tenant's API credential. The raw key is shown to the caller exactly
    once at creation time; only its hash is ever persisted (see
    percival.platform.auth.hash_key -- SHA-256 over a high-entropy secret is
    the standard pattern for machine credentials, cf. Stripe/GitHub PATs;
    slow KDFs like bcrypt/argon2 are for low-entropy human passwords and are
    unnecessary here)."""

    __tablename__ = "api_keys"

    tenant_id: Mapped[str] = mapped_column(
        String(26), ForeignKey("tenants.id"), index=True, nullable=False
    )
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None
