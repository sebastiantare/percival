from fastapi import APIRouter

from percival.config import get_settings

v1_router = APIRouter()


@v1_router.get("/health")
async def health() -> dict[str, str]:
    settings = get_settings()
    return {"status": "ok", "version": settings.api_version, "env": settings.env}
