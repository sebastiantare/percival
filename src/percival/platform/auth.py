"""API-key issuance and verification -- specs/api-platform: API-key authentication."""

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from percival.config import get_settings
from percival.platform.models import ApiKey

_SECRET_BYTES = 32  # 256 bits of entropy in the raw key
_PREFIX_VISIBLE_CHARS = 8


def _generate_raw_key() -> str:
    prefix = get_settings().api_key_prefix
    secret = secrets.token_urlsafe(_SECRET_BYTES)
    return f"{prefix}_{secret}"


def hash_key(raw_key: str) -> str:
    """SHA-256 of a high-entropy secret. Not a slow KDF on purpose -- the raw
    key already has 256 bits of randomness, so a fast, deterministic hash is
    both sufficient and required for indexed lookup by hash."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IssuedApiKey:
    """Returned exactly once at creation time. The raw key is never stored
    or retrievable again -- only its hash persists."""

    api_key: ApiKey
    raw_key: str


async def issue_api_key(
    session: AsyncSession, *, tenant_id: str, scopes: list[str] | None = None
) -> IssuedApiKey:
    raw_key = _generate_raw_key()
    record = ApiKey(
        tenant_id=tenant_id,
        key_hash=hash_key(raw_key),
        key_prefix=raw_key[:_PREFIX_VISIBLE_CHARS],
        scopes=scopes or [],
    )
    session.add(record)
    await session.flush()
    return IssuedApiKey(api_key=record, raw_key=raw_key)


async def revoke_api_key(session: AsyncSession, *, api_key_id: str) -> None:
    key = await session.get(ApiKey, api_key_id)
    if key is not None and key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)


async def authenticate(session: AsyncSession, raw_key: str) -> ApiKey | None:
    """Resolve a raw API key to its record, or None if it doesn't exist or
    is revoked. Does not distinguish the two cases to the caller -- see
    specs/api-platform: Revoked key rejected."""
    key_hash = hash_key(raw_key)
    stmt = select(ApiKey).where(ApiKey.key_hash == key_hash)
    result = await session.execute(stmt)
    record = result.scalar_one_or_none()
    if record is None or record.is_revoked:
        return None
    record.last_used_at = datetime.now(UTC)
    return record


@dataclass(frozen=True)
class TenantContext:
    """Resolved auth context attached to every authenticated request."""

    tenant_id: str
    api_key_id: str
    scopes: list[str] = field(default_factory=list)

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes
