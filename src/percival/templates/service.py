"""Template and output persistence -- the only writer for OutputTemplate and
TemplateOutput rows (like notes/service.py for notes), and the read side the
API and the stage use. specs/output-templates: Template registration,
Template versioning.

Registration: the schema is checked (templates/spec.py; TemplateSchemaError
lists every problem, naming the field and the construct) and stored as the
next version of its name. Versions are numbered under a transaction-scoped
advisory lock on (tenant, name), so two registrations racing each other get
consecutive numbers instead of colliding on the unique constraint.
Re-registering content identical to the latest version (same schema,
locale, description and setting) returns that version unchanged.

Functions here flush but never commit: the caller owns the transaction.
Audit details carry names, versions, counts and codes -- never a schema's
descriptions or any output value.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.audit import record_event
from percival.db.repository import TenantScopedRepository
from percival.errors import ConflictError, ValidationFailedError
from percival.extraction.models import Extraction
from percival.templates.builtins import BUILTINS
from percival.templates.engine import MappingOutcome, TemplateMeta, llm_totals
from percival.templates.models import OutputMode, OutputTemplate, TemplateOutput
from percival.templates.schema import TemplateProblem
from percival.templates.spec import TemplateSpec, order_value, parse_template_schema

NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{1,63}$"
LOCALE_PATTERN = r"^[a-z]{2}(-[A-Z]{2})?$"


class ReservedTemplateNameError(ConflictError):
    code = "template_name_reserved"


class UnknownTemplateError(ValidationFailedError):
    code = "unknown_template"


@dataclass(frozen=True)
class Registration:
    template: OutputTemplate
    created: bool
    spec: TemplateSpec


def content_hash(
    schema: dict[str, Any], *, locale: str, description: str | None, accept_low_confidence: bool
) -> str:
    canonical = json.dumps(
        {
            "schema": schema,
            "locale": locale,
            "description": description or "",
            "accept_low_confidence": accept_low_confidence,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@lru_cache(maxsize=256)
def _parse_cached(schema_json: str) -> TemplateSpec:
    return parse_template_schema(json.loads(schema_json))


def load_spec(template: OutputTemplate) -> TemplateSpec:
    """The checked field tree of a stored version (parsed once per content).

    The cache key keeps the schema's key order: the field tree, and so every
    document built from it, follows the order of `properties` as the client
    registered it (json_schema is a `json` column, which keeps it). Before
    WP6 the key was dumped with sort_keys, so documents came out
    alphabetical."""
    return _parse_cached(json.dumps(template.json_schema))


def order_document(spec: TemplateSpec, document: dict[str, Any]) -> dict[str, Any]:
    """The document with its keys in the template schema's property order,
    nested objects and list items included (templates/spec.py order_value).
    Applied when a document is assembled and again when a stored output is
    read, so outputs stored before WP6 (alphabetical) come back in order."""
    ordered: dict[str, Any] = order_value(spec.root, document)
    return ordered


def template_meta(template: OutputTemplate) -> TemplateMeta:
    return TemplateMeta(
        name=template.name,
        version=template.version,
        locale=template.locale,
        description=template.description or "",
        accept_low_confidence=template.accept_low_confidence,
    )


async def _lock_name(db: AsyncSession, tenant_id: str, name: str) -> None:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"percival:template:{tenant_id}:{name}"},
    )


async def register_template(
    db: AsyncSession,
    *,
    tenant_id: str,
    name: str,
    locale: str,
    description: str | None,
    schema: dict[str, Any],
    accept_low_confidence: bool,
    actor_id: str | None,
) -> Registration:
    """Raises TemplateSchemaError (422, every problem listed) and
    ReservedTemplateNameError (409: the name of a built-in)."""
    if name in BUILTINS:
        raise ReservedTemplateNameError(
            f"'{name}' is the name of a built-in template; choose another name.",
            details={"name": name},
        )
    spec = parse_template_schema(schema)
    digest = content_hash(
        schema, locale=locale, description=description, accept_low_confidence=accept_low_confidence
    )
    repo = await TenantScopedRepository.create(db, tenant_id, OutputTemplate)
    await _lock_name(db, tenant_id, name)
    latest = await get_template(db, tenant_id=tenant_id, name=name)
    if latest is not None and latest.content_hash == digest:
        return Registration(template=latest, created=False, spec=spec)
    slots = spec.slots()
    row = OutputTemplate(
        tenant_id=tenant_id,
        name=name,
        version=(latest.version if latest is not None else 0) + 1,
        locale=locale,
        description=description,
        json_schema=schema,
        accept_low_confidence=accept_low_confidence,
        content_hash=digest,
        warnings=[w.model_dump() for w in spec.warnings],
        field_count=len(slots),
        bound_field_count=sum(1 for s in slots if s.is_bound),
        created_by=actor_id,
    )
    repo.add(row)
    await db.flush()
    await record_event(
        db,
        tenant_id=tenant_id,
        action="template.registered",
        actor_id=actor_id,
        resource_type="template",
        resource_id=row.id,
        details={
            "name": row.name,
            "version": row.version,
            "locale": row.locale,
            "field_count": row.field_count,
            "bound_field_count": row.bound_field_count,
            "warning_count": len(spec.warnings),
            "accept_low_confidence": row.accept_low_confidence,
        },
    )
    return Registration(template=row, created=True, spec=spec)


# --- template reads ------------------------------------------------------------------


async def get_template(
    db: AsyncSession, *, tenant_id: str, name: str, version: int | None = None
) -> OutputTemplate | None:
    """A version by number, or the latest when `version` is None."""
    repo = await TenantScopedRepository.create(db, tenant_id, OutputTemplate)
    condition = OutputTemplate.name == name
    if version is not None:
        condition = condition & (OutputTemplate.version == version)
    rows = await repo.list(where=condition, order_by=OutputTemplate.version.desc(), limit=1)
    return rows[0] if rows else None


async def get_template_by_id(
    db: AsyncSession, *, tenant_id: str, template_id: str
) -> OutputTemplate | None:
    repo = await TenantScopedRepository.create(db, tenant_id, OutputTemplate)
    return await repo.get(template_id)


async def list_templates(db: AsyncSession, *, tenant_id: str) -> list[OutputTemplate]:
    """The latest version of each of the tenant's templates, by name."""
    repo = await TenantScopedRepository.create(db, tenant_id, OutputTemplate)
    rows = await repo.list(order_by=(OutputTemplate.name.asc(), OutputTemplate.version.desc()))
    latest: dict[str, OutputTemplate] = {}
    for row in rows:
        latest.setdefault(row.name, row)
    return list(latest.values())


async def list_template_versions(
    db: AsyncSession, *, tenant_id: str, name: str
) -> list[OutputTemplate]:
    repo = await TenantScopedRepository.create(db, tenant_id, OutputTemplate)
    return await repo.list(where=OutputTemplate.name == name, order_by=OutputTemplate.version.asc())


async def output_counts(
    db: AsyncSession, *, tenant_id: str, template_ids: Sequence[str]
) -> dict[str, int]:
    """How many outputs each template version has produced."""
    if not template_ids:
        return {}
    await TenantScopedRepository.create(db, tenant_id, TemplateOutput)  # sets the RLS GUC
    rows = (
        await db.execute(
            select(TemplateOutput.template_id, func.count(TemplateOutput.id))
            .where(
                TemplateOutput.tenant_id == tenant_id,
                TemplateOutput.template_id.in_(list(template_ids)),
            )
            .group_by(TemplateOutput.template_id)
        )
    ).all()
    return {str(template_id): int(count) for template_id, count in rows}


# --- outputs -------------------------------------------------------------------------


async def create_output(
    db: AsyncSession,
    *,
    tenant_id: str,
    output_id: str,
    session_id: str,
    template_name: str,
    template_version: int,
    template: OutputTemplate | None,
    extraction: Extraction,
    note_id: str | None,
    note_version: int | None,
    mode: OutputMode,
    job_id: str | None,
    outcome: MappingOutcome,
) -> TemplateOutput:
    totals = llm_totals(outcome.llm_results)
    prompt = totals.prompt
    repo = await TenantScopedRepository.create(db, tenant_id, TemplateOutput)
    row = TemplateOutput(
        id=output_id,
        tenant_id=tenant_id,
        session_id=session_id,
        template_id=template.id if template is not None else None,
        template_name=template_name,
        template_version=template_version,
        template_builtin=template is None,
        extraction_id=extraction.id,
        extraction_version=extraction.version,
        note_id=note_id,
        note_version=note_version,
        mode=mode,
        job_id=job_id,
        document=outcome.document,
        unmapped_fields=[u.model_dump(mode="json") for u in outcome.unmapped],
        field_provenance=[p.model_dump(mode="json") for p in outcome.provenance],
        discarded_citations=[d.model_dump(mode="json") for d in outcome.discarded],
        filled_field_count=outcome.filled_count,
        unmapped_field_count=len(outcome.unmapped),
        needs_review_count=outcome.needs_review_count,
        provider=totals.provider,
        model=totals.model,
        requested_model=totals.requested_model,
        profile_key=totals.profile_key,
        prompt_name=prompt.name if prompt is not None else None,
        prompt_version=prompt.version if prompt is not None else None,
        input_tokens=totals.usage.input_tokens,
        output_tokens=totals.usage.output_tokens,
        cache_read_input_tokens=totals.usage.cache_read_input_tokens,
        cache_creation_input_tokens=totals.usage.cache_creation_input_tokens,
        cost_usd=totals.cost_usd,
        latency_seconds=totals.latency_seconds,
        llm_attempts=totals.attempts,
        llm_calls=totals.calls,
    )
    repo.add(row)
    await db.flush()
    return row


async def get_output(db: AsyncSession, *, tenant_id: str, output_id: str) -> TemplateOutput | None:
    repo = await TenantScopedRepository.create(db, tenant_id, TemplateOutput)
    return await repo.get(output_id)


async def list_session_outputs(
    db: AsyncSession, *, tenant_id: str, session_id: str
) -> list[TemplateOutput]:
    """Every output of the session, oldest first."""
    repo = await TenantScopedRepository.create(db, tenant_id, TemplateOutput)
    return await repo.list(
        where=TemplateOutput.session_id == session_id,
        order_by=(TemplateOutput.created_at.asc(), TemplateOutput.id.asc()),
    )


def warnings_of(template: OutputTemplate) -> list[TemplateProblem]:
    return [TemplateProblem.model_validate(w) for w in template.warnings]
