from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from ulid import ULID

from percival.aimodels import get_catalog
from percival.api.v1.router import v1_router
from percival.config import get_settings
from percival.errors import install_error_handlers
from percival.llm.registry import validate_llm_roles
from percival.platform.idempotency import install_idempotency_middleware


def create_app() -> FastAPI:
    settings = get_settings()
    # Plan 2026-11-22 section 3.3 rule 4: a broken model catalog (unknown
    # profile or provider, missing role, wrong profile kind) fails the boot
    # with a readable ModelCatalogError, and near-retirement models log a
    # warning -- rather than surfacing at the first transcription. Every LLM
    # role must also resolve to a provider with a registered adapter (no API
    # keys needed; a missing key fails the first LLM call instead).
    validate_llm_roles(get_catalog())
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
    elif settings.cors_allowed_origins:
        # Production: explicit allowed-origins list only (the promise the
        # dev-only note above makes). No list configured = no browser
        # cross-origin access.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allowed_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    install_error_handlers(app)
    app.include_router(v1_router, prefix="/v1")
    return app


app = create_app()
