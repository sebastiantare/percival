"""Extraction persistence -- the only writer for Extraction rows (like
transcripts/service.py for transcripts and compliance/audit.py for audit
events), and the read side the API and later stages (notes, WP3) use.

Writers only insert: each run becomes a new version (1, 2, ... per session)
and existing rows are never updated (the extractions_immutable trigger
enforces it). Version numbers are assigned under a row lock on the session,
so two runs finishing at the same time cannot claim the same number.

Reading, for downstream stages:

    extraction = await get_latest_extraction(db, tenant_id=..., session_id=...,
                                             completed_only=True)
    clinical = load_payload(extraction)        # ClinicalExtraction | None
    for ref in iter_facts(clinical):           # extraction/schema.py
        ref.path, ref.fact.value, ref.fact.spans, ref.fact.flags
"""

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from percival.db.repository import TenantScopedRepository
from percival.extraction.assembly import AssembledExtraction
from percival.extraction.models import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    Extraction,
    ExtractionTrigger,
)
from percival.extraction.schema import ClinicalExtraction
from percival.ingestion.models import Session
from percival.llm.base import LLMResult
from percival.llm.prompts import PromptRef


async def _next_version(db: AsyncSession, *, tenant_id: str, session_id: str) -> int:
    # Lock the session row for the rest of the transaction: concurrent runs
    # of the same session serialize here instead of colliding on the
    # (session_id, version) unique constraint.
    await TenantScopedRepository.create(db, tenant_id, Session)  # sets the RLS GUC
    await db.execute(
        select(Session.id)
        .where(Session.id == session_id, Session.tenant_id == tenant_id)
        .with_for_update()
    )
    current = await db.scalar(
        select(func.max(Extraction.version)).where(
            Extraction.session_id == session_id, Extraction.tenant_id == tenant_id
        )
    )
    return int(current or 0) + 1


async def create_completed_extraction(
    db: AsyncSession,
    *,
    tenant_id: str,
    session_id: str,
    transcript_id: str,
    trigger: ExtractionTrigger,
    job_id: str | None,
    assembled: AssembledExtraction,
    llm_result: LLMResult[Any] | None,
    transcript_review: dict[str, Any] | None = None,
) -> Extraction:
    """Stores a finished run. `llm_result` is None when no model was called
    (a transcript without segments). `transcript_review` is what
    extraction/transcript_review.py::review_transcript returned (None when
    no review was attempted)."""
    version = await _next_version(db, tenant_id=tenant_id, session_id=session_id)
    repo = await TenantScopedRepository.create(db, tenant_id, Extraction)
    row = Extraction(
        tenant_id=tenant_id,
        session_id=session_id,
        transcript_id=transcript_id,
        version=version,
        status=STATUS_COMPLETED,
        trigger=trigger,
        job_id=job_id,
        payload=assembled.extraction.to_payload(),
        fact_count=assembled.fact_count,
        needs_review_count=assembled.needs_review_count,
        overall_confidence=assembled.overall_confidence,
        dropped_facts=[d.to_json() for d in assembled.dropped],
        transcript_review=transcript_review,
    )
    if llm_result is not None:
        usage = llm_result.usage
        row.provider = llm_result.provider
        row.model = llm_result.model
        row.requested_model = llm_result.requested_model
        row.profile_key = llm_result.profile_key
        row.prompt_name = llm_result.prompt_name
        row.prompt_version = llm_result.prompt_version
        row.input_tokens = usage.input_tokens
        row.output_tokens = usage.output_tokens
        row.cache_read_input_tokens = usage.cache_read_input_tokens
        row.cache_creation_input_tokens = usage.cache_creation_input_tokens
        row.cost_usd = llm_result.cost_usd
        row.latency_seconds = llm_result.latency_seconds
        row.llm_attempts = llm_result.attempts
    repo.add(row)
    await db.flush()
    return row


async def create_failed_extraction(
    db: AsyncSession,
    *,
    tenant_id: str,
    session_id: str,
    transcript_id: str | None,
    trigger: ExtractionTrigger,
    job_id: str | None,
    error_code: str,
    provider: str | None = None,
    profile_key: str | None = None,
    requested_model: str | None = None,
    prompt: PromptRef | None = None,
) -> Extraction:
    """Stores a run that failed for good: no payload, an error code (never
    an error message -- it could echo PHI) and whatever provenance is known."""
    version = await _next_version(db, tenant_id=tenant_id, session_id=session_id)
    repo = await TenantScopedRepository.create(db, tenant_id, Extraction)
    row = Extraction(
        tenant_id=tenant_id,
        session_id=session_id,
        transcript_id=transcript_id,
        version=version,
        status=STATUS_FAILED,
        trigger=trigger,
        job_id=job_id,
        payload=None,
        fact_count=0,
        needs_review_count=0,
        overall_confidence=None,
        dropped_facts=[],
        error_code=error_code[:100],
        provider=provider,
        profile_key=profile_key,
        requested_model=requested_model,
        prompt_name=prompt.name if prompt is not None else None,
        prompt_version=prompt.version if prompt is not None else None,
    )
    repo.add(row)
    await db.flush()
    return row


async def get_extraction(
    db: AsyncSession, *, tenant_id: str, extraction_id: str
) -> Extraction | None:
    """One version by id (what a note records it was built from)."""
    repo = await TenantScopedRepository.create(db, tenant_id, Extraction)
    return await repo.get(extraction_id)


async def get_extraction_by_job(
    db: AsyncSession, *, tenant_id: str, session_id: str, job_id: str
) -> Extraction | None:
    repo = await TenantScopedRepository.create(db, tenant_id, Extraction)
    rows = await repo.list(
        where=(Extraction.session_id == session_id) & (Extraction.job_id == job_id), limit=1
    )
    return rows[0] if rows else None


async def get_latest_extraction(
    db: AsyncSession, *, tenant_id: str, session_id: str, completed_only: bool = False
) -> Extraction | None:
    """The highest version for the session; with completed_only, the highest
    version that completed (what note generation should read)."""
    repo = await TenantScopedRepository.create(db, tenant_id, Extraction)
    condition = Extraction.session_id == session_id
    if completed_only:
        condition = condition & (Extraction.status == STATUS_COMPLETED)
    rows = await repo.list(where=condition, order_by=Extraction.version.desc(), limit=1)
    return rows[0] if rows else None


async def get_extraction_version(
    db: AsyncSession, *, tenant_id: str, session_id: str, version: int
) -> Extraction | None:
    repo = await TenantScopedRepository.create(db, tenant_id, Extraction)
    rows = await repo.list(
        where=(Extraction.session_id == session_id) & (Extraction.version == version), limit=1
    )
    return rows[0] if rows else None


async def list_extractions(
    db: AsyncSession, *, tenant_id: str, session_id: str
) -> list[Extraction]:
    """Every version of the session, oldest first."""
    repo = await TenantScopedRepository.create(db, tenant_id, Extraction)
    return await repo.list(
        where=Extraction.session_id == session_id, order_by=Extraction.version.asc()
    )


def load_payload(extraction: Extraction) -> ClinicalExtraction | None:
    """The stored payload as the canonical model (None for a failed run)."""
    if extraction.payload is None:
        return None
    return ClinicalExtraction.model_validate(extraction.payload)
