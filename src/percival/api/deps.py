"""FastAPI dependencies: DB session, authenticated tenant context, scopes."""

from collections.abc import Awaitable, Callable

from fastapi import Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from percival.db.session import get_db
from percival.errors import AuthenticationError, ForbiddenError
from percival.platform.auth import TenantContext, authenticate

DbSession = Depends(get_db)


async def get_current_tenant(
    authorization: str | None = Header(default=None),
    session: AsyncSession = DbSession,
) -> TenantContext:
    if authorization is None or not authorization.startswith("Bearer "):
        raise AuthenticationError("Missing or malformed Authorization header.")
    raw_key = authorization.removeprefix("Bearer ").strip()
    record = await authenticate(session, raw_key)
    if record is None:
        raise AuthenticationError("Invalid or revoked API key.")
    return TenantContext(tenant_id=record.tenant_id, api_key_id=record.id, scopes=record.scopes)


def require_scope(scope: str) -> Callable[[TenantContext], Awaitable[TenantContext]]:
    """Dependency factory: raises 403 if the authenticated key lacks `scope`.
    See specs/api-platform: Scope enforcement."""

    async def _check(tenant: TenantContext = Depends(get_current_tenant)) -> TenantContext:
        if not tenant.has_scope(scope):
            raise ForbiddenError(
                f"API key is missing required scope: {scope}", details={"scope": scope}
            )
        return tenant

    return _check
