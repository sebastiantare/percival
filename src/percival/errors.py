"""Consistent problem-style error model (api-platform spec: Consistent error model)."""

from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


class PercivalError(Exception):
    """Base application error rendered as a problem-style JSON response."""

    status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR
    code: str = "internal_error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class NotFoundError(PercivalError):
    status_code = status.HTTP_404_NOT_FOUND
    code = "not_found"


class AuthenticationError(PercivalError):
    status_code = status.HTTP_401_UNAUTHORIZED
    code = "authentication_failed"


class ForbiddenError(PercivalError):
    status_code = status.HTTP_403_FORBIDDEN
    code = "permission_denied"


class ConflictError(PercivalError):
    status_code = status.HTTP_409_CONFLICT
    code = "conflict"


class ValidationFailedError(PercivalError):
    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "validation_failed"


def _problem(
    request: Request, status_code: int, code: str, message: str, details: Any = None
) -> JSONResponse:
    body: dict[str, Any] = {
        "code": code,
        "message": message,
        "request_id": getattr(request.state, "request_id", None),
    }
    if details is not None:
        body["details"] = details
    return JSONResponse(status_code=status_code, content={"error": body})


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(PercivalError)
    async def _app_error(request: Request, exc: PercivalError) -> JSONResponse:
        return _problem(request, exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _problem(
            request,
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "validation_failed",
            "Request validation failed.",
            exc.errors(),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        # PHI-minimization: never echo internals; log carries the request_id only.
        return _problem(
            request,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "internal_error",
            "An internal error occurred.",
        )
