"""Idempotency-key middleware -- specs/api-platform: Consistent error model
(idempotent retries on mutating endpoints).

Scoped by a hash of (Authorization header, method, path, Idempotency-Key) so
two tenants presenting the same client-chosen key never collide, without
needing to run full auth resolution inside middleware (which runs before
route dependencies, including get_current_tenant, are resolved).
"""

import base64
import hashlib
import json
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from starlette.responses import Response as StarletteResponse

from percival.platform.redis_client import get_redis

_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_LOCK_TTL_SECONDS = 30
_RESULT_TTL_SECONDS = 24 * 60 * 60  # 24h, per design.md D9
_IN_PROGRESS = "IN_PROGRESS"


def _redis_key(request: Request, idempotency_key: str) -> str:
    authorization = request.headers.get("authorization", "")
    raw = f"{authorization}:{request.method}:{request.url.path}:{idempotency_key}"
    return f"idem:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


async def _buffer_response(response: StarletteResponse) -> tuple[bytes, StarletteResponse]:
    """Consumes the streaming response body, returns (body, a fresh response
    that can still be sent -- the original's iterator is exhausted)."""
    chunks = [section async for section in response.body_iterator]  # type: ignore[attr-defined]
    body = b"".join(chunks)
    replacement = Response(
        content=body,
        status_code=response.status_code,
        headers=dict(response.headers),
        media_type=response.media_type,
    )
    return body, replacement


def install_idempotency_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def idempotency_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[StarletteResponse]]
    ) -> StarletteResponse:
        idempotency_key = request.headers.get("idempotency-key")
        if request.method not in _MUTATING_METHODS or not idempotency_key:
            return await call_next(request)

        redis_client = get_redis()
        cache_key = _redis_key(request, idempotency_key)

        acquired = await redis_client.set(
            cache_key, _IN_PROGRESS, nx=True, ex=_LOCK_TTL_SECONDS
        )
        if not acquired:
            existing = await redis_client.get(cache_key)
            if existing is None or existing == _IN_PROGRESS:
                return Response(
                    content=json.dumps(
                        {
                            "error": {
                                "code": "idempotency_key_in_progress",
                                "message": (
                                    "A request with this Idempotency-Key is already "
                                    "being processed."
                                ),
                                "request_id": getattr(request.state, "request_id", None),
                            }
                        }
                    ),
                    status_code=409,
                    media_type="application/json",
                )
            cached = json.loads(existing)
            return Response(
                content=base64.b64decode(cached["body_b64"]),
                status_code=cached["status"],
                media_type=cached.get("media_type"),
                headers={"Idempotency-Replayed": "true"},
            )

        response = await call_next(request)
        body, replacement = await _buffer_response(response)
        await redis_client.set(
            cache_key,
            json.dumps(
                {
                    "status": response.status_code,
                    "media_type": response.media_type,
                    "body_b64": base64.b64encode(body).decode("ascii"),
                }
            ),
            ex=_RESULT_TTL_SECONDS,
        )
        return replacement
