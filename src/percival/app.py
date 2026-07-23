from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from ulid import ULID

from percival.api.v1.router import v1_router
from percival.config import get_settings
from percival.errors import install_error_handlers
from percival.platform.idempotency import install_idempotency_middleware


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.api_title, version=settings.api_version)

    # Starlette runs the *last-registered* http middleware first (outermost).
    # request_id_middleware must run before idempotency middleware so
    # request.state.request_id exists when idempotency builds its 409 body
    # -- so idempotency is installed first (inner), request_id last (outer).
    install_idempotency_middleware(app)

    @app.middleware("http")
    async def request_id_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request.state.request_id = f"req_{ULID()}"
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        return response

    if settings.is_dev:
        # Dev-only, added last so it's the outermost layer (handles
        # preflight OPTIONS before auth/idempotency ever see it, and
        # stamps CORS headers on every response including error ones).
        # Lets a locally-opened demo page (web/demo.html, served from
        # file:// or a throwaway static server) call the API from the
        # browser. Never enabled outside env=dev -- production must set an
        # explicit allowed-origins list, not this wildcard.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["*"],
            allow_headers=["*"],
        )

    install_error_handlers(app)
    app.include_router(v1_router, prefix="/v1")
    return app


app = create_app()
