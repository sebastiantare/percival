from typing import Annotated

from fastapi import APIRouter, Depends

from percival.api.deps import get_current_tenant
from percival.api.v1.audit import audit_router
from percival.api.v1.notes import notes_router
from percival.api.v1.outputs import outputs_router
from percival.api.v1.session_audio import session_audio_router
from percival.api.v1.session_extraction import session_extraction_router
from percival.api.v1.session_stream import session_stream_router
from percival.api.v1.session_transcript import session_transcript_router
from percival.api.v1.sessions import sessions_router
from percival.api.v1.templates import templates_router
from percival.api.v1.usage import usage_router
from percival.api.v1.webhooks import webhooks_router
from percival.config import get_settings
from percival.platform.auth import TenantContext

v1_router = APIRouter()
v1_router.include_router(audit_router)
v1_router.include_router(sessions_router)
v1_router.include_router(session_audio_router)
v1_router.include_router(session_extraction_router)
v1_router.include_router(session_stream_router)
v1_router.include_router(session_transcript_router)
v1_router.include_router(notes_router)
v1_router.include_router(templates_router)
v1_router.include_router(outputs_router)
v1_router.include_router(usage_router)
v1_router.include_router(webhooks_router)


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
