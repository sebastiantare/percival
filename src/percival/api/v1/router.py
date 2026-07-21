from typing import Annotated

from fastapi import APIRouter, Depends

from percival.api.deps import get_current_tenant
from percival.config import get_settings
from percival.platform.auth import TenantContext

v1_router = APIRouter()


@v1_router.get("/health")
async def health() -> dict[str, str]:
    settings = get_settings()
    return {"status": "ok", "version": settings.api_version, "env": settings.env}


@v1_router.get("/whoami")
async def whoami(
    tenant: Annotated[TenantContext, Depends(get_current_tenant)],
) -> dict[str, object]:
    """Confirms an API key resolves to a tenant. Clients' first integration
    test target."""
    return {"tenant_id": tenant.tenant_id, "api_key_id": tenant.api_key_id, "scopes": tenant.scopes}
