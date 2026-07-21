from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from ulid import ULID

from percival.api.v1.router import v1_router
from percival.config import get_settings
from percival.errors import install_error_handlers


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.api_title, version=settings.api_version)

    @app.middleware("http")
    async def request_id_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request.state.request_id = f"req_{ULID()}"
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        return response

    install_error_handlers(app)
    app.include_router(v1_router, prefix="/v1")
    return app


app = create_app()
