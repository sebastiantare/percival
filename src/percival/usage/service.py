"""Usage metering read side -- specs/api-platform: Usage metering ("a usage
record per processed consultation ... queryable usage summaries per
period"); plan 2026-11-22 section 3.3 rule 5 and WP4.

Nothing is counted separately: every figure is read from the artifacts the
stages store, so usage can never drift from what was actually produced.

- Transcription: a transcript's audio seconds (`duration_seconds`) and the
  ASR profile's list price per minute recorded on it at transcription time
  (`price_per_minute_usd`, with `profile_key`). For a live stream the audio
  seconds are the audio clock at the end of the last recognised turn, so
  trailing silence is not counted. Transcripts from before these columns
  existed have no price: they are counted and reported unpriced, never
  priced by guessing from the provider/model names.
- Extraction: every stored version (completed or failed), with its token
  counts and the cost the LLM layer computed from the profile's prices when
  it ran (llm/base.py::estimate_cost_usd). A version made without a model
  call (empty transcript) costs nothing. The transcript review stored with
  a version (extraction/transcript_review.py) is a second run of this stage,
  marked `step: "transcript_review"`, with its own model, tokens and cost.
- Notes: every AI draft (note version 1 of each note) with its tokens and
  cost. Professional edits, signatures and addenda call no model.
- Templates (added WP5): every stored template output with the mapper's
  tokens and cost summed over its calls; built-ins and fully bound
  templates call no model and cost nothing. Dry-runs store nothing and are
  not counted (their model calls, if any, are not metered).

Money is always an estimate from catalog list prices (USD), flagged as such
in every response. Not counted, because nothing stores them: attempts that
failed before writing an artifact (a note generation that failed for good,
a transcription that never finished), and provider-side discounts or taxes.

Tenant isolation: every query runs under the tenant's RLS GUC and filters
tenant_id explicitly (TenantScopedRepository).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from percival.db.repository import TenantScopedRepository
from percival.extraction.models import STATUS_COMPLETED, STATUS_FAILED, Extraction
from percival.extraction.service import list_extractions
from percival.ingestion.models import Session
from percival.notes.models import Note, NoteVersion
from percival.notes.service import list_session_notes
from percival.templates.models import TemplateOutput
from percival.templates.service import list_session_outputs
from percival.transcripts.models import Transcript

PRICING_NOTE = (
    "Estimated cost in USD from the model catalog's list prices at the time each artifact was "
    "produced; not an invoice. Excludes provider discounts and taxes, and attempts that "
    "failed without storing an artifact."
)
_AI_AUTHOR = "ai"
_COST_DIGITS = 6
_MINUTE_DIGITS = 4


# --- response shapes ---------------------------------------------------------------


class TranscriptionRun(BaseModel):
    transcript_id: str
    created_at: datetime
    provider: str
    model: str
    profile_key: str | None = Field(description="Catalog profile that transcribed the audio.")
    audio_seconds: float | None
    audio_minutes: float | None
    price_per_minute_usd: float | None = Field(
        description="The profile's list price when the audio was transcribed."
    )
    estimated_cost_usd: float | None = Field(
        description="audio_minutes x price_per_minute_usd; null when unpriced."
    )
    priced: bool


class ModelRun(BaseModel):
    """One stored artifact produced by an LLM stage: an extraction version,
    a note's AI draft, or a template output."""

    artifact_id: str = Field(description="The extraction id, the note id, or the output id.")
    version: int = Field(description="Extraction or note version; template version for outputs.")
    status: str = Field(
        description="extraction: completed | failed; note: draft | signed; output: ready."
    )
    lens: str | None = Field(default=None, description="Notes only: the lens of the note.")
    template: str | None = Field(
        default=None, description="Template outputs only: the template name."
    )
    step: str | None = Field(
        default=None,
        description=(
            "Extraction only: 'transcript_review' for the transcript review call stored "
            "with the version (its own model and cost); absent for the extraction call."
        ),
    )
    created_at: datetime
    model_called: bool = Field(
        description="False when the stage stored its artifact without calling a model."
    )
    provider: str | None = None
    model: str | None = None
    profile_key: str | None = None
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    llm_attempts: int
    estimated_cost_usd: float | None
    priced: bool


class UsageTotals(BaseModel):
    runs: int
    audio_seconds: float
    audio_minutes: float
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    estimated_cost_usd: float = Field(description="Sum over the priced runs only.")
    unpriced_runs: int = Field(description="Runs with no recorded price (not in the cost).")


def _no_runs() -> "UsageTotals":
    return UsageTotals(
        runs=0,
        audio_seconds=0.0,
        audio_minutes=0.0,
        input_tokens=0,
        output_tokens=0,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
        estimated_cost_usd=0.0,
        unpriced_runs=0,
    )


class StageTotals(BaseModel):
    transcription: UsageTotals
    extraction: UsageTotals
    notes: UsageTotals
    # Added WP5 (additive, hence the default).
    templates: UsageTotals = Field(default_factory=_no_runs)


class SessionUsage(BaseModel):
    session_id: str
    session_status: str
    estimate: Literal[True] = True
    currency: Literal["USD"] = "USD"
    pricing: str = PRICING_NOTE
    transcription: list[TranscriptionRun]
    extraction: list[ModelRun]
    notes: list[ModelRun]
    stages: StageTotals
    total: UsageTotals
    # Added WP5 (additive): every stored template output.
    templates: list[ModelRun] = Field(default_factory=list)


class TokenTotals(BaseModel):
    input: int
    output: int
    cache_read_input: int
    cache_creation_input: int


class CostBreakdown(BaseModel):
    transcription: float
    extraction: float
    notes: float
    total: float
    templates: float = 0.0  # added WP5 (additive)


class FeatureCounts(BaseModel):
    transcription: int = Field(description="Transcripts produced.")
    extraction: int = Field(description="Completed extraction versions (re-runs included).")
    extraction_failed: int = Field(description="Extraction versions stored as failed.")
    note_generated: int = Field(description="Notes generated (one AI draft each).")
    note_signed: int = Field(description="Notes signed in the period.")
    template_output: int = Field(
        default=0, description="Template outputs produced (built-ins included)."
    )


class UnpricedCounts(BaseModel):
    transcription: int
    extraction: int
    notes: int
    templates: int = 0  # added WP5 (additive)


class UsageSummary(BaseModel):
    period_start: datetime = Field(description="Inclusive.")
    period_end: datetime = Field(description="Exclusive.")
    estimate: Literal[True] = True
    currency: Literal["USD"] = "USD"
    pricing: str = PRICING_NOTE
    consultations: int = Field(
        description="Sessions with a transcript produced in the period (processed consultations)."
    )
    audio_seconds: float
    audio_minutes: float
    tokens: TokenTotals
    estimated_cost_usd: CostBreakdown
    features: FeatureCounts
    unpriced: UnpricedCounts = Field(description="Runs counted but without a recorded price.")


# --- pricing ------------------------------------------------------------------------


def _round_cost(value: float) -> float:
    return round(value, _COST_DIGITS)


def _minutes(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds / 60.0, _MINUTE_DIGITS)


def transcript_cost(duration_seconds: float | None, price_per_minute: float | None) -> float | None:
    """Audio minutes x the recorded list price; None when either is unknown."""
    if duration_seconds is None or price_per_minute is None:
        return None
    return _round_cost(duration_seconds / 60.0 * price_per_minute)


def model_run_cost(provider: str | None, cost_usd: float | None) -> float | None:
    """The cost stored with the artifact; zero when no model was called;
    None when a model was called but no cost was recorded."""
    if provider is None:
        return 0.0
    return None if cost_usd is None else _round_cost(cost_usd)


@dataclass(frozen=True)
class _Tokens:
    input: int
    output: int
    cache_read: int
    cache_creation: int


def _totals(
    *,
    runs: int,
    audio_seconds: Iterable[float | None] = (),
    tokens: Iterable[_Tokens] = (),
    costs: Iterable[float | None],
) -> UsageTotals:
    seconds = sum(s for s in audio_seconds if s is not None)
    token_list = list(tokens)
    cost_list = list(costs)
    return UsageTotals(
        runs=runs,
        audio_seconds=round(seconds, 3),
        audio_minutes=round(seconds / 60.0, _MINUTE_DIGITS),
        input_tokens=sum(t.input for t in token_list),
        output_tokens=sum(t.output for t in token_list),
        cache_read_input_tokens=sum(t.cache_read for t in token_list),
        cache_creation_input_tokens=sum(t.cache_creation for t in token_list),
        estimated_cost_usd=_round_cost(sum(c for c in cost_list if c is not None)),
        unpriced_runs=sum(1 for c in cost_list if c is None),
    )


def _sum_totals(parts: Sequence[UsageTotals]) -> UsageTotals:
    seconds = sum(p.audio_seconds for p in parts)
    return UsageTotals(
        runs=sum(p.runs for p in parts),
        audio_seconds=round(seconds, 3),
        audio_minutes=round(seconds / 60.0, _MINUTE_DIGITS),
        input_tokens=sum(p.input_tokens for p in parts),
        output_tokens=sum(p.output_tokens for p in parts),
        cache_read_input_tokens=sum(p.cache_read_input_tokens for p in parts),
        cache_creation_input_tokens=sum(p.cache_creation_input_tokens for p in parts),
        estimated_cost_usd=_round_cost(sum(p.estimated_cost_usd for p in parts)),
        unpriced_runs=sum(p.unpriced_runs for p in parts),
    )


def _model_tokens(run: ModelRun) -> _Tokens:
    return _Tokens(
        run.input_tokens,
        run.output_tokens,
        run.cache_read_input_tokens,
        run.cache_creation_input_tokens,
    )


# --- one session --------------------------------------------------------------------


def _transcription_run(row: Transcript) -> TranscriptionRun:
    cost = transcript_cost(row.duration_seconds, row.price_per_minute_usd)
    return TranscriptionRun(
        transcript_id=row.id,
        created_at=row.created_at,
        provider=row.provider,
        model=row.model,
        profile_key=row.profile_key,
        audio_seconds=row.duration_seconds,
        audio_minutes=_minutes(row.duration_seconds),
        price_per_minute_usd=row.price_per_minute_usd,
        estimated_cost_usd=cost,
        priced=cost is not None,
    )


def _extraction_run(row: Extraction) -> ModelRun:
    cost = model_run_cost(row.provider, row.cost_usd)
    return ModelRun(
        artifact_id=row.id,
        version=row.version,
        status=row.status,
        created_at=row.created_at,
        model_called=row.provider is not None,
        provider=row.provider,
        model=row.model,
        profile_key=row.profile_key,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        cache_read_input_tokens=row.cache_read_input_tokens,
        cache_creation_input_tokens=row.cache_creation_input_tokens,
        llm_attempts=row.llm_attempts,
        estimated_cost_usd=cost,
        priced=cost is not None,
    )


def _review_called(review: dict[str, Any] | None) -> bool:
    """Whether the transcript review stored with an extraction version made
    a model call that returned (a failed or skipped review has no usage)."""
    return bool(review and (review.get("provenance") or {}).get("provider"))


def _review_tokens(review: dict[str, Any]) -> _Tokens:
    usage = review.get("usage") or {}
    return _Tokens(
        int(usage.get("input_tokens") or 0),
        int(usage.get("output_tokens") or 0),
        int(usage.get("cache_read_input_tokens") or 0),
        int(usage.get("cache_creation_input_tokens") or 0),
    )


def _review_cost(review: dict[str, Any]) -> float | None:
    provenance = review.get("provenance") or {}
    return model_run_cost(provenance.get("provider"), (review.get("usage") or {}).get("cost_usd"))


def _review_run(row: Extraction) -> ModelRun | None:
    """The transcript review call of an extraction version
    (extraction/transcript_review.py), as its own run of the extraction
    stage: another model, its own cost."""
    review = row.transcript_review
    if review is None or not _review_called(review):
        return None
    provenance = review.get("provenance") or {}
    tokens = _review_tokens(review)
    cost = _review_cost(review)
    return ModelRun(
        artifact_id=row.id,
        version=row.version,
        status=str(review.get("status")),
        step="transcript_review",
        created_at=row.created_at,
        model_called=True,
        provider=provenance.get("provider"),
        model=provenance.get("model"),
        profile_key=provenance.get("profile_key"),
        input_tokens=tokens.input,
        output_tokens=tokens.output,
        cache_read_input_tokens=tokens.cache_read,
        cache_creation_input_tokens=tokens.cache_creation,
        llm_attempts=int((review.get("usage") or {}).get("llm_attempts") or 0),
        estimated_cost_usd=cost,
        priced=cost is not None,
    )


def _note_run(note: Note, draft: NoteVersion) -> ModelRun:
    cost = model_run_cost(draft.provider, draft.cost_usd)
    return ModelRun(
        artifact_id=note.id,
        version=draft.version,
        status=note.status,
        lens=note.lens,
        created_at=draft.created_at,
        model_called=draft.provider is not None,
        provider=draft.provider,
        model=draft.model,
        profile_key=draft.profile_key,
        input_tokens=draft.input_tokens,
        output_tokens=draft.output_tokens,
        cache_read_input_tokens=draft.cache_read_input_tokens,
        cache_creation_input_tokens=draft.cache_creation_input_tokens,
        llm_attempts=draft.llm_attempts,
        estimated_cost_usd=cost,
        priced=cost is not None,
    )


def _output_run(row: TemplateOutput) -> ModelRun:
    cost = model_run_cost(row.provider, row.cost_usd)
    return ModelRun(
        artifact_id=row.id,
        version=row.template_version,
        status="ready",
        template=row.template_name,
        created_at=row.created_at,
        model_called=row.provider is not None,
        provider=row.provider,
        model=row.model,
        profile_key=row.profile_key,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        cache_read_input_tokens=row.cache_read_input_tokens,
        cache_creation_input_tokens=row.cache_creation_input_tokens,
        llm_attempts=row.llm_attempts,
        estimated_cost_usd=cost,
        priced=cost is not None,
    )


async def session_usage(
    db: AsyncSession, *, tenant_id: str, session_id: str
) -> SessionUsage | None:
    """Per-stage usage of one session; None when the session does not exist
    in this tenant (the API answers 404)."""
    session_repo = await TenantScopedRepository.create(db, tenant_id, Session)
    clinical_session = await session_repo.get(session_id)
    if clinical_session is None:
        return None

    transcript_repo = await TenantScopedRepository.create(db, tenant_id, Transcript)
    transcripts = await transcript_repo.list(
        where=Transcript.session_id == session_id,
        order_by=(Transcript.created_at.asc(), Transcript.id.asc()),
    )
    extractions = await list_extractions(db, tenant_id=tenant_id, session_id=session_id)
    notes = await list_session_notes(db, tenant_id=tenant_id, session_id=session_id)
    drafts: dict[str, NoteVersion] = {}
    if notes:
        version_repo = await TenantScopedRepository.create(db, tenant_id, NoteVersion)
        for draft in await version_repo.list(
            where=NoteVersion.note_id.in_([n.id for n in notes])
            & (NoteVersion.author_type == _AI_AUTHOR),
            order_by=NoteVersion.version.asc(),
        ):
            drafts.setdefault(draft.note_id, draft)

    transcription = [_transcription_run(t) for t in transcripts]
    extraction: list[ModelRun] = []
    for row in extractions:
        extraction.append(_extraction_run(row))
        review_run = _review_run(row)
        if review_run is not None:
            extraction.append(review_run)
    note_runs = [_note_run(n, drafts[n.id]) for n in notes if n.id in drafts]
    output_runs = [
        _output_run(o)
        for o in await list_session_outputs(db, tenant_id=tenant_id, session_id=session_id)
    ]

    stages = StageTotals(
        transcription=_totals(
            runs=len(transcription),
            audio_seconds=(r.audio_seconds for r in transcription),
            costs=[r.estimated_cost_usd for r in transcription],
        ),
        extraction=_totals(
            runs=len(extraction),
            tokens=(_model_tokens(r) for r in extraction),
            costs=[r.estimated_cost_usd for r in extraction],
        ),
        notes=_totals(
            runs=len(note_runs),
            tokens=(_model_tokens(r) for r in note_runs),
            costs=[r.estimated_cost_usd for r in note_runs],
        ),
        templates=_totals(
            runs=len(output_runs),
            tokens=(_model_tokens(r) for r in output_runs),
            costs=[r.estimated_cost_usd for r in output_runs],
        ),
    )
    return SessionUsage(
        session_id=session_id,
        session_status=clinical_session.status,
        transcription=transcription,
        extraction=extraction,
        notes=note_runs,
        templates=output_runs,
        stages=stages,
        total=_sum_totals(
            [stages.transcription, stages.extraction, stages.notes, stages.templates]
        ),
    )


# --- a period --------------------------------------------------------------------------


def as_utc(moment: datetime) -> datetime:
    """A naive datetime (e.g. a date-only query parameter) is read as UTC."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def current_month(now: datetime | None = None) -> tuple[datetime, datetime]:
    """[first day of this UTC month, first day of the next)."""
    now = as_utc(now or datetime.now(UTC)).astimezone(UTC)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(
        month=start.month + 1
    )
    return start, end


async def usage_summary(
    db: AsyncSession, *, tenant_id: str, start: datetime, end: datetime
) -> UsageSummary:
    """Usage of every artifact created in [start, end): a transcript counts
    in the period it was produced, an extraction version, AI note draft or
    template output in the period it was stored, a signature when it was
    made."""
    start, end = as_utc(start), as_utc(end)
    # Sets the RLS GUC for the transaction; every query below also filters
    # tenant_id explicitly.
    await TenantScopedRepository.create(db, tenant_id, Transcript)

    transcript_rows = (
        await db.execute(
            select(
                Transcript.session_id,
                Transcript.duration_seconds,
                Transcript.price_per_minute_usd,
            ).where(
                Transcript.tenant_id == tenant_id,
                Transcript.created_at >= start,
                Transcript.created_at < end,
            )
        )
    ).all()
    extraction_rows = (
        await db.execute(
            select(
                Extraction.status,
                Extraction.provider,
                Extraction.cost_usd,
                Extraction.input_tokens,
                Extraction.output_tokens,
                Extraction.cache_read_input_tokens,
                Extraction.cache_creation_input_tokens,
                Extraction.transcript_review,
            ).where(
                Extraction.tenant_id == tenant_id,
                Extraction.created_at >= start,
                Extraction.created_at < end,
            )
        )
    ).all()
    draft_rows = (
        await db.execute(
            select(
                NoteVersion.provider,
                NoteVersion.cost_usd,
                NoteVersion.input_tokens,
                NoteVersion.output_tokens,
                NoteVersion.cache_read_input_tokens,
                NoteVersion.cache_creation_input_tokens,
            ).where(
                NoteVersion.tenant_id == tenant_id,
                NoteVersion.author_type == _AI_AUTHOR,
                NoteVersion.created_at >= start,
                NoteVersion.created_at < end,
            )
        )
    ).all()
    output_rows = (
        await db.execute(
            select(
                TemplateOutput.provider,
                TemplateOutput.cost_usd,
                TemplateOutput.input_tokens,
                TemplateOutput.output_tokens,
                TemplateOutput.cache_read_input_tokens,
                TemplateOutput.cache_creation_input_tokens,
            ).where(
                TemplateOutput.tenant_id == tenant_id,
                TemplateOutput.created_at >= start,
                TemplateOutput.created_at < end,
            )
        )
    ).all()
    signed_count = len(
        (
            await db.execute(
                select(Note.id).where(
                    Note.tenant_id == tenant_id,
                    Note.signed_at.is_not(None),
                    Note.signed_at >= start,
                    Note.signed_at < end,
                )
            )
        ).all()
    )

    transcription = _totals(
        runs=len(transcript_rows),
        audio_seconds=(r.duration_seconds for r in transcript_rows),
        costs=[
            transcript_cost(r.duration_seconds, r.price_per_minute_usd) for r in transcript_rows
        ],
    )
    # The transcript review stored with a version is a second model call of
    # the extraction stage (another model, its own cost).
    reviews = [
        r.transcript_review for r in extraction_rows if _review_called(r.transcript_review)
    ]
    extraction = _totals(
        runs=len(extraction_rows) + len(reviews),
        tokens=[
            *(
                _Tokens(
                    r.input_tokens, r.output_tokens, r.cache_read_input_tokens,
                    r.cache_creation_input_tokens,
                )
                for r in extraction_rows
            ),
            *(_review_tokens(review) for review in reviews),
        ],
        costs=[
            *(model_run_cost(r.provider, r.cost_usd) for r in extraction_rows),
            *(_review_cost(review) for review in reviews),
        ],
    )
    notes = _totals(
        runs=len(draft_rows),
        tokens=(
            _Tokens(
                r.input_tokens, r.output_tokens, r.cache_read_input_tokens,
                r.cache_creation_input_tokens,
            )
            for r in draft_rows
        ),
        costs=[model_run_cost(r.provider, r.cost_usd) for r in draft_rows],
    )
    templates = _totals(
        runs=len(output_rows),
        tokens=(
            _Tokens(
                r.input_tokens,
                r.output_tokens,
                r.cache_read_input_tokens,
                r.cache_creation_input_tokens,
            )
            for r in output_rows
        ),
        costs=[model_run_cost(r.provider, r.cost_usd) for r in output_rows],
    )
    total = _sum_totals([transcription, extraction, notes, templates])
    return UsageSummary(
        period_start=start,
        period_end=end,
        consultations=len({r.session_id for r in transcript_rows}),
        audio_seconds=transcription.audio_seconds,
        audio_minutes=transcription.audio_minutes,
        tokens=TokenTotals(
            input=total.input_tokens,
            output=total.output_tokens,
            cache_read_input=total.cache_read_input_tokens,
            cache_creation_input=total.cache_creation_input_tokens,
        ),
        estimated_cost_usd=CostBreakdown(
            transcription=transcription.estimated_cost_usd,
            extraction=extraction.estimated_cost_usd,
            notes=notes.estimated_cost_usd,
            templates=templates.estimated_cost_usd,
            total=total.estimated_cost_usd,
        ),
        features=FeatureCounts(
            transcription=len(transcript_rows),
            extraction=sum(1 for r in extraction_rows if r.status == STATUS_COMPLETED),
            extraction_failed=sum(1 for r in extraction_rows if r.status == STATUS_FAILED),
            note_generated=len(draft_rows),
            note_signed=signed_count,
            template_output=len(output_rows),
        ),
        unpriced=UnpricedCounts(
            transcription=transcription.unpriced_runs,
            extraction=extraction.unpriced_runs,
            notes=notes.unpriced_runs,
            templates=templates.unpriced_runs,
        ),
    )
