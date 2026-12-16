"""Tenant and API-key models -- specs/api-platform: API-key authentication."""

from datetime import datetime

from sqlalchemy import ARRAY, Boolean, DateTime, ForeignKey, String, false
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, IdMixin, TenantScopedModel, TimestampMixin


class Tenant(Base, IdMixin, TimestampMixin):
    """The root of multi-tenancy. Not itself tenant-scoped."""

    __tablename__ = "tenants"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # specs/compliance-security: Patient-consent tracking. When set, audio
    # is refused (batch upload, stream handshake) for a session without a
    # consent attestation -- compliance/consent.py. Off by default.
    consent_required: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )


class ApiKey(Base, TenantScopedModel, TimestampMixin):
    """A tenant's API credential. The raw key is shown to the caller exactly
    once at creation time; only its hash is ever persisted (see
    percival.platform.auth.hash_key -- SHA-256 over a high-entropy secret is
    the standard pattern for machine credentials, cf. Stripe/GitHub PATs;
    slow KDFs like bcrypt/argon2 are for low-entropy human passwords and are
    unnecessary here).

    Deliberately NOT protected by Postgres row-level security, unlike other
    tenant-owned tables: authenticate() must look up a key by hash *before*
    any tenant is known -- that's a chicken-and-egg problem RLS (which keys
    off a tenant_id GUC that isn't set yet) cannot solve without a second,
    RLS-bypassing database role. Isolation here relies on
    TenantScopedRepository's application-level filtering plus the unique
    index on key_hash. RLS is the right defense-in-depth tool for business
    resources accessed *after* a tenant is established (sessions,
    transcripts, notes, ...), not for the identity table itself."""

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
