"""Webhook endpoint registration + delivery log -- specs/api-platform:
Webhooks for asynchronous results (delivery log API)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.deps import require_scope
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_db
from percival.errors import NotFoundError, ValidationFailedError
from percival.platform.auth import TenantContext
from percival.platform.webhook_models import WebhookDelivery, WebhookEndpoint
from percival.platform.webhooks import InvalidWebhookUrlError, register_endpoint

webhooks_router = APIRouter(prefix="/webhooks", tags=["webhooks"])


class RegisterWebhookRequest(BaseModel):
    url: str = Field(..., description="Must be HTTPS.")
    event_types: list[str] = Field(default_factory=list, description="Empty = all events.")


class WebhookEndpointResponse(BaseModel):
    id: str
    url: str
    secret: str
    event_types: list[str]
    is_active: bool


@webhooks_router.post("", status_code=201)
async def create_webhook_endpoint(
    body: RegisterWebhookRequest,
    tenant: Annotated[TenantContext, Depends(require_scope("webhooks:manage"))],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> WebhookEndpointResponse:
    try:
        endpoint = await register_endpoint(
            session, tenant_id=tenant.tenant_id, url=body.url, event_types=body.event_types
        )
    except InvalidWebhookUrlError as exc:
        raise ValidationFailedError(str(exc)) from exc
    await session.commit()
    return WebhookEndpointResponse(
        id=endpoint.id,
        url=endpoint.url,
        secret=endpoint.secret,
        event_types=endpoint.event_types,
        is_active=endpoint.is_active,
    )


@webhooks_router.get("/{endpoint_id}/deliveries")
async def list_webhook_deliveries(
    endpoint_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("webhooks:read"))],
    session: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(default=100, ge=1, le=1000),
) -> list[dict[str, object]]:
    endpoint_repo = await TenantScopedRepository.create(session, tenant.tenant_id, WebhookEndpoint)
    if await endpoint_repo.get(endpoint_id) is None:
        raise NotFoundError("Webhook endpoint not found.")

    delivery_repo = await TenantScopedRepository.create(session, tenant.tenant_id, WebhookDelivery)
    deliveries = await delivery_repo.list(
        where=WebhookDelivery.endpoint_id == endpoint_id,
        order_by=WebhookDelivery.created_at.desc(),
        limit=limit,
    )
    return [
        {
            "id": d.id,
            "event_type": d.event_type,
            "status": d.status,
            "attempt_count": d.attempt_count,
            "last_attempt_at": d.last_attempt_at.isoformat() if d.last_attempt_at else None,
            "next_retry_at": d.next_retry_at.isoformat() if d.next_retry_at else None,
            "response_status": d.response_status,
        }
        for d in deliveries
    ]
