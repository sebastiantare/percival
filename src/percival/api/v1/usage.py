"""Usage metering API -- specs/api-platform: Usage metering; plan 2026-11-22
WP4 ("usage records per consultation and a per-session cost summary").

GET /v1/sessions/{id}/usage    per-stage usage of one consultation + total
GET /v1/usage?from=&to=        a tenant's usage over a period

Scope usage:read (usage and cost are billing data, separate from clinical
read access). A session of another tenant is a 404, never a 403. Every
money figure is an estimate from the model catalog's list prices, flagged
`estimate: true`; see usage/service.py for exactly what is counted.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.api.deps import require_scope
from percival.db.session import get_db
from percival.errors import NotFoundError, ValidationFailedError
from percival.platform.auth import TenantContext
from percival.usage.service import (
    SessionUsage,
    UsageSummary,
    as_utc,
    current_month,
    session_usage,
    usage_summary,
)

usage_router = APIRouter(tags=["usage"])

USAGE_SCOPE = "usage:read"


@usage_router.get("/sessions/{session_id}/usage", tags=["sessions"])
async def get_session_usage(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope(USAGE_SCOPE))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> SessionUsage:
    """What one consultation used, stage by stage: audio minutes and the ASR
    price for each transcript, tokens and cost for each extraction version,
    each note's AI draft and each template output, with per-stage and
    overall totals. Costs are estimates from catalog list prices (USD)."""
    usage = await session_usage(db, tenant_id=tenant.tenant_id, session_id=session_id)
    if usage is None:
        raise NotFoundError("Session not found.")
    return usage


@usage_router.get("/usage")
async def get_usage_summary(
    tenant: Annotated[TenantContext, Depends(require_scope(USAGE_SCOPE))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
    period_from: Annotated[
        datetime | None,
        Query(
            alias="from",
            description=(
                "Period start, inclusive: ISO date or date-time (no offset = UTC). Default: "
                "the first day of the current UTC month."
            ),
        ),
    ] = None,
    period_to: Annotated[
        datetime | None,
        Query(
            alias="to",
            description=(
                "Period end, exclusive: ISO date or date-time (no offset = UTC). Default: "
                "the first day of the next UTC month."
            ),
        ),
    ] = None,
) -> UsageSummary:
    """The tenant's usage over a period: processed consultations, audio
    minutes, tokens, estimated cost per stage and counts per feature. Each
    artifact counts in the period it was produced."""
    default_start, default_end = current_month()
    start = as_utc(period_from) if period_from is not None else default_start
    end = as_utc(period_to) if period_to is not None else default_end
    if start >= end:
        raise ValidationFailedError(
            "'from' must be earlier than 'to'.",
            details={"from": start.isoformat(), "to": end.isoformat()},
        )
    return await usage_summary(db, tenant_id=tenant.tenant_id, start=start, end=end)
