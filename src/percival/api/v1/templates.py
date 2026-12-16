"""Output templates API -- specs/output-templates: Template registration,
Template versioning and dry-run, Built-in templates.

POST /v1/templates                    register (a new version under an existing name)
GET  /v1/templates                    the tenant's templates (latest versions) + built-ins
GET  /v1/templates/{name}             one template, latest version (?version=N)
GET  /v1/templates/{name}/versions    every version, oldest first
POST /v1/templates/dry-run            render a draft or stored template against the sample

Scopes: templates:write to register and dry-run (iterating on a format is
template management); sessions:read to read templates. A template of
another tenant is a 404, never a 403. Built-in names are reserved.

Dry-run renders against the bundled synthetic consultation
(fakes/sample_session.py) and stores nothing: no output, no usage. It uses
the configured llm.templates model for fields without a binding -- so a
dry-run on a live deployment spends real tokens that Percival does not
meter -- and when that model cannot be called (no credentials, provider
error) it still answers 200: bound fields are filled exactly as in
production, the others are listed with reason `model_unavailable`, and
`model` explains why (status, error code, message).
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.aimodels import LLMRole
from percival.api.deps import require_scope
from percival.compliance.audit import record_event
from percival.config import get_settings
from percival.db.session import get_db
from percival.errors import NotFoundError
from percival.fakes.sample_session import SampleSession, sample_session
from percival.llm.registry import get_llm, llm_credentials_configured
from percival.platform.auth import TenantContext
from percival.templates.builtins import BUILTINS, BuiltinTemplate, NoteSnapshot, get_builtin
from percival.templates.engine import TemplateGenerationError, TemplateMeta
from percival.templates.generation import ResolvedTemplate, generate, resolve_template
from percival.templates.models import OutputTemplate
from percival.templates.schema import (
    FieldProvenance,
    OutputDiscardedCitation,
    TemplateProblem,
    UnmappedField,
)
from percival.templates.service import (
    LOCALE_PATTERN,
    NAME_PATTERN,
    get_template,
    list_template_versions,
    list_templates,
    load_spec,
    output_counts,
    register_template,
    warnings_of,
)
from percival.templates.spec import FieldSpec, TemplateSpec, parse_template_schema

templates_router = APIRouter(tags=["templates"])

TEMPLATES_WRITE = "templates:write"
TEMPLATES_READ = "sessions:read"
LLM_ROLE: LLMRole = "llm.templates"
DRAFT_NAME = "draft"

TemplateName = Annotated[
    str,
    Field(
        pattern=NAME_PATTERN,
        description=(
            "Lowercase letters, digits, '-' and '_' (2-64 characters). Built-in names "
            "(soap-json, note-text, full-extraction) are reserved."
        ),
    ),
]
_SCHEMA_DESCRIPTION = (
    "The JSON Schema of the target document. Every leaf field (and every list) needs a "
    "`description` saying what clinical information it expects; optional `x-percival-format` "
    "(formatting rules) and `x-percival-source` (deterministic binding to the canonical "
    "model). See docs/templates-onboarding.md."
)


# --- schemas -------------------------------------------------------------------------


class TemplateDefinition(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    locale: str = Field(default="es-CL", pattern=LOCALE_PATTERN, description="e.g. es-CL.")
    description: str | None = Field(
        default=None, max_length=2000, description="What the document is, for the mapper."
    )
    accept_low_confidence: bool = Field(
        default=False,
        description=(
            "Accept values whose every supporting fact is flagged needs_review (default: such "
            "fields are left empty and reported as low_confidence)."
        ),
    )
    json_schema: dict[str, Any] = Field(alias="schema", description=_SCHEMA_DESCRIPTION)


class TemplateRegistrationRequest(TemplateDefinition):
    name: TemplateName


class TemplateDraft(TemplateDefinition):
    name: TemplateName | None = Field(default=None, description="Optional; not stored.")


class TemplateFieldResponse(BaseModel):
    """How Percival reads one field of the template."""

    path: str = Field(description='Field path ("a.b"; "list[].x" for list item properties).')
    kind: Literal["array", "string", "number", "integer", "boolean"]
    required: bool
    nullable: bool
    has_empty_value: bool = Field(
        description='Whether the field has a valid empty value (null, "" or []).'
    )
    filled_by: Literal["binding", "model", "item"] = Field(
        description=(
            "binding: copied through x-percival-source; model: the mapper; item: a property of "
            "list items, filled with its list."
        )
    )
    source: str | None = None
    description: str | None = None


class TemplateSummary(BaseModel):
    name: str
    version: int
    builtin: bool
    locale: str
    description: str | None = None
    field_count: int | None = Field(
        default=None, description="Fields a value is produced for (scalars and lists)."
    )
    bound_field_count: int | None = None
    created_at: datetime | None = None


class TemplatesResponse(BaseModel):
    templates: list[TemplateSummary]


class TemplateResponse(TemplateSummary):
    model_config = ConfigDict(populate_by_name=True)

    json_schema: dict[str, Any] = Field(serialization_alias="schema")
    accept_low_confidence: bool
    warnings: list[TemplateProblem]
    fields: list[TemplateFieldResponse]
    output_count: int = Field(description="Outputs this version has produced.")
    used: bool = Field(description="Whether this version has produced outputs (it never changes).")


class TemplateRegistrationResponse(BaseModel):
    name: str
    version: int
    created: bool = Field(
        description="False when the content equals the latest version (no new version made)."
    )
    locale: str
    field_count: int
    bound_field_count: int
    model_field_count: int
    warnings: list[TemplateProblem]
    created_at: datetime


class TemplateVersionSummary(BaseModel):
    version: int
    created_at: datetime | None = None
    field_count: int | None = None
    bound_field_count: int | None = None
    warning_count: int
    output_count: int
    used: bool


class TemplateVersionsResponse(BaseModel):
    name: str
    builtin: bool
    versions: list[TemplateVersionSummary]


class DryRunRequest(BaseModel):
    template: str | None = Field(
        default=None,
        max_length=64,
        description="A stored template's name (or a built-in's). Give this or `draft`.",
    )
    version: int | None = Field(
        default=None, ge=1, description="Stored version; latest if omitted."
    )
    draft: TemplateDraft | None = Field(
        default=None, description="A template definition to try without storing it."
    )

    @model_validator(mode="after")
    def _one_source(self) -> "DryRunRequest":
        if (self.template is None) == (self.draft is None):
            raise ValueError("give exactly one of `template` or `draft`")
        if self.draft is not None and self.version is not None:
            raise ValueError("`version` applies to a stored template, not a draft")
        return self


class DryRunModelStatus(BaseModel):
    role: Literal["llm.templates"] = "llm.templates"
    status: Literal["not_needed", "used", "skipped_no_facts", "unavailable"] = Field(
        description=(
            "not_needed: every field is bound (or a built-in); used: the mapper ran; "
            "unavailable: it could not be called and the fields it fills are listed as "
            "model_unavailable."
        )
    )
    error_code: str | None = None
    message: str | None = None
    calls: int = 0


class SampleSegmentResponse(BaseModel):
    id: str
    index: int
    text: str
    start_seconds: float
    end_seconds: float
    low_confidence: bool


class SampleSessionResponse(BaseModel):
    synthetic: Literal[True] = True
    locale: str
    consultation_time: datetime
    note_title: str
    segments: list[SampleSegmentResponse] = Field(
        description="The sample transcript: provenance spans in the response point at these ids."
    )


class DryRunError(BaseModel):
    code: str
    message: str
    details: dict[str, Any] | None = None


class DryRunResponse(BaseModel):
    template: str
    version: int | None = Field(default=None, description="Null for a draft.")
    builtin: bool
    draft: bool
    billable: Literal[False] = False
    stored: Literal[False] = False
    document: dict[str, Any] | None = Field(
        description="The rendered document; null when it could not be produced (see `error`)."
    )
    unmapped_fields: list[UnmappedField]
    field_provenance: list[FieldProvenance]
    discarded_citations: list[OutputDiscardedCitation]
    warnings: list[TemplateProblem]
    model: DryRunModelStatus
    error: DryRunError | None = None
    sample: SampleSessionResponse


# --- helpers -------------------------------------------------------------------------


def _fields(spec: TemplateSpec) -> list[TemplateFieldResponse]:
    out: list[TemplateFieldResponse] = []

    def add(field: FieldSpec, filled_by: Literal["binding", "model", "item"]) -> None:
        out.append(
            TemplateFieldResponse(
                path=field.path,
                kind=field.kind,  # objects are never listed
                required=field.required,
                nullable=field.nullable,
                has_empty_value=field.has_empty,
                filled_by=filled_by,
                source=field.source,
                description=field.description,
            )
        )

    for slot in spec.slots():
        add(slot, "binding" if slot.is_bound else "model")
        if slot.is_object_list and slot.items is not None:
            for prop in slot.items.properties:
                add(prop, "item")
    return out


def _builtin_summary(builtin: BuiltinTemplate) -> TemplateSummary:
    return TemplateSummary(
        name=builtin.name,
        version=builtin.version,
        builtin=True,
        locale=builtin.locale,
        description=builtin.description,
    )


def _row_summary(row: OutputTemplate) -> TemplateSummary:
    return TemplateSummary(
        name=row.name,
        version=row.version,
        builtin=False,
        locale=row.locale,
        description=row.description,
        field_count=row.field_count,
        bound_field_count=row.bound_field_count,
        created_at=row.created_at,
    )


async def _row_response(
    db: DbAsyncSession, tenant_id: str, row: OutputTemplate
) -> TemplateResponse:
    count = (await output_counts(db, tenant_id=tenant_id, template_ids=[row.id])).get(row.id, 0)
    return TemplateResponse(
        **_row_summary(row).model_dump(),
        json_schema=row.json_schema,
        accept_low_confidence=row.accept_low_confidence,
        warnings=warnings_of(row),
        fields=_fields(load_spec(row)),
        output_count=count,
        used=count > 0,
    )


def _builtin_response(builtin: BuiltinTemplate) -> TemplateResponse:
    return TemplateResponse(
        **_builtin_summary(builtin).model_dump(),
        json_schema=builtin.schema,
        accept_low_confidence=False,
        warnings=[],
        fields=[],
        output_count=0,
        used=False,
    )


def _sample_note(sample: SampleSession) -> NoteSnapshot:
    return NoteSnapshot(
        note_id="sample-note",
        version=1,
        lens="soap",
        title=sample.note_title,
        status="draft",
        sections=tuple(sample.note.sections),
    )


def _sample_response(sample: SampleSession) -> SampleSessionResponse:
    return SampleSessionResponse(
        locale=sample.locale,
        consultation_time=sample.consultation_time,
        note_title=sample.note_title,
        segments=[
            SampleSegmentResponse(
                id=s.id,
                index=s.index,
                text=s.text,
                start_seconds=s.start_seconds,
                end_seconds=s.end_seconds,
                low_confidence=s.low_confidence,
            )
            for s in sample.segments
        ],
    )


def _unavailable_message(code: str) -> str:
    if code == "llm_credentials":
        return (
            f"The mapper model ({LLM_ROLE}) has no credentials in this environment, so fields "
            "without an x-percival-source are listed as model_unavailable. Bound fields are "
            "filled exactly as in production."
        )
    return (
        f"The mapper model ({LLM_ROLE}) could not be called ({code}), so fields without an "
        "x-percival-source are listed as model_unavailable. Bound fields are filled exactly as "
        "in production; try again later."
    )


# --- registration and reads --------------------------------------------------------------


@templates_router.post(
    "/templates",
    status_code=201,
    responses={
        200: {
            "model": TemplateRegistrationResponse,
            "description": "Identical to the latest version: no new version was made.",
        }
    },
)
async def register_output_template(
    body: TemplateRegistrationRequest,
    response: Response,
    tenant: Annotated[TenantContext, Depends(require_scope(TEMPLATES_WRITE))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> TemplateRegistrationResponse:
    """Registers a template, or a new version of an existing one (a version
    never changes once stored). The schema is validated: a field without a
    description, or a construct Percival cannot fill, is a 422 naming the
    field and the construct. Warnings (e.g. a required field with no valid
    empty value) do not block registration."""
    registration = await register_template(
        db,
        tenant_id=tenant.tenant_id,
        name=body.name,
        locale=body.locale,
        description=body.description,
        schema=body.json_schema,
        accept_low_confidence=body.accept_low_confidence,
        actor_id=tenant.api_key_id,
    )
    await db.commit()
    row = registration.template
    if not registration.created:
        response.status_code = 200
    slots = registration.spec.slots()
    return TemplateRegistrationResponse(
        name=row.name,
        version=row.version,
        created=registration.created,
        locale=row.locale,
        field_count=len(slots),
        bound_field_count=sum(1 for s in slots if s.is_bound),
        model_field_count=sum(1 for s in slots if not s.is_bound),
        warnings=list(registration.spec.warnings),
        created_at=row.created_at,
    )


@templates_router.get("/templates", response_model_exclude_none=True)
async def list_output_templates(
    tenant: Annotated[TenantContext, Depends(require_scope(TEMPLATES_READ))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> TemplatesResponse:
    """The built-in templates, then the tenant's own (latest version each)."""
    rows = await list_templates(db, tenant_id=tenant.tenant_id)
    return TemplatesResponse(
        templates=[_builtin_summary(b) for b in BUILTINS.values()] + [_row_summary(r) for r in rows]
    )


@templates_router.get("/templates/{name}", response_model_exclude_none=True)
async def read_output_template(
    name: str,
    tenant: Annotated[TenantContext, Depends(require_scope(TEMPLATES_READ))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
    version: Annotated[int | None, Query(ge=1, description="A specific version.")] = None,
) -> TemplateResponse:
    """A template version: its schema as registered, how each field is
    filled, its warnings, and whether it has produced outputs."""
    builtin = get_builtin(name)
    if builtin is not None:
        if version is not None and version != builtin.version:
            raise NotFoundError(f"Template version {version} does not exist.")
        return _builtin_response(builtin)
    row = await get_template(db, tenant_id=tenant.tenant_id, name=name, version=version)
    if row is None:
        raise NotFoundError("Template not found.")
    return await _row_response(db, tenant.tenant_id, row)


@templates_router.get("/templates/{name}/versions", response_model_exclude_none=True)
async def list_output_template_versions(
    name: str,
    tenant: Annotated[TenantContext, Depends(require_scope(TEMPLATES_READ))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> TemplateVersionsResponse:
    builtin = get_builtin(name)
    if builtin is not None:
        return TemplateVersionsResponse(
            name=name,
            builtin=True,
            versions=[
                TemplateVersionSummary(
                    version=builtin.version, warning_count=0, output_count=0, used=False
                )
            ],
        )
    rows = await list_template_versions(db, tenant_id=tenant.tenant_id, name=name)
    if not rows:
        raise NotFoundError("Template not found.")
    counts = await output_counts(db, tenant_id=tenant.tenant_id, template_ids=[r.id for r in rows])
    return TemplateVersionsResponse(
        name=name,
        builtin=False,
        versions=[
            TemplateVersionSummary(
                version=r.version,
                created_at=r.created_at,
                field_count=r.field_count,
                bound_field_count=r.bound_field_count,
                warning_count=len(r.warnings),
                output_count=counts.get(r.id, 0),
                used=counts.get(r.id, 0) > 0,
            )
            for r in rows
        ],
    )


# --- dry-run -------------------------------------------------------------------------------


@templates_router.post("/templates/dry-run")
async def dry_run_output_template(
    body: DryRunRequest,
    tenant: Annotated[TenantContext, Depends(require_scope(TEMPLATES_WRITE))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> DryRunResponse:
    """Renders a draft template (not stored) or a stored version against the
    bundled synthetic consultation. Returns the document, unmapped_fields and
    per-field provenance (spans point at the sample's segments, included).
    Stores no output and creates no usage. Bound fields never need a model;
    if the mapper cannot be called, the fields it would fill are listed as
    model_unavailable and `model` says why."""
    warnings: list[TemplateProblem]
    if body.draft is not None:
        spec = parse_template_schema(body.draft.json_schema)  # 422 naming every problem
        name = body.draft.name or DRAFT_NAME
        resolved = ResolvedTemplate(
            name=name,
            version=0,
            spec=spec,
            meta=TemplateMeta(
                name=name,
                version=0,
                locale=body.draft.locale,
                description=body.draft.description or "",
                accept_low_confidence=body.draft.accept_low_confidence,
            ),
        )
        warnings = list(spec.warnings)
    else:
        assert body.template is not None
        resolved = await resolve_template(
            db, tenant_id=tenant.tenant_id, name=body.template, version=body.version
        )
        warnings = warnings_of(resolved.row) if resolved.row is not None else []

    sample = sample_session()
    llm = None
    unavailable: str | None = None
    if resolved.needs_model:
        if llm_credentials_configured(LLM_ROLE):
            llm = get_llm(LLM_ROLE)
        else:
            unavailable = "llm_credentials"

    error: DryRunError | None = None
    document: dict[str, Any] | None = None
    unmapped: list[UnmappedField] = []
    provenance: list[FieldProvenance] = []
    discarded: list[OutputDiscardedCitation] = []
    status: Literal["not_needed", "used", "skipped_no_facts", "unavailable"] = "not_needed"
    code: str | None = unavailable
    calls = 0
    try:
        outcome = await generate(
            resolved,
            clinical=sample.extraction,
            consultation_time=sample.consultation_time,
            note=_sample_note(sample),
            llm=llm,
            timeout_seconds=get_settings().templates_timeout_seconds,
            best_effort=True,
            unavailable_code=unavailable,
        )
        document = outcome.document
        unmapped = outcome.unmapped
        provenance = outcome.provenance
        discarded = outcome.discarded
        status = outcome.model_status
        code = outcome.model_error_code
        calls = len(outcome.llm_results)
    except TemplateGenerationError as exc:
        error = DryRunError(code=exc.code, message=exc.message, details=exc.details)

    await record_event(
        db,
        tenant_id=tenant.tenant_id,
        action="template.dry_run",
        actor_id=tenant.api_key_id,
        resource_type="template",
        resource_id=resolved.row.id if resolved.row is not None else None,
        details={
            "template": resolved.name,
            "version": resolved.version if body.draft is None else None,
            "draft": body.draft is not None,
            "model_status": status,
            "model_error_code": code,
            "unmapped_field_count": len(unmapped),
            "error_code": error.code if error else None,
        },
    )
    await db.commit()
    return DryRunResponse(
        template=resolved.name,
        version=resolved.version if body.draft is None else None,
        builtin=resolved.builtin is not None,
        draft=body.draft is not None,
        document=document,
        unmapped_fields=unmapped,
        field_provenance=provenance,
        discarded_citations=discarded,
        warnings=warnings,
        model=DryRunModelStatus(
            status=status,
            error_code=code,
            message=_unavailable_message(code) if status == "unavailable" and code else None,
            calls=calls,
        ),
        error=error,
        sample=_sample_response(sample),
    )
