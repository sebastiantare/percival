"""Clinical notes API -- specs/note-generation; plan 2026-11-22 WP3.

GET   /v1/note-lenses                                  the lenses a note can use
POST  /v1/sessions/{id}/notes                          202; queues a note with a lens
GET   /v1/sessions/{id}/notes                          the session's notes, oldest first
GET   /v1/notes/{note_id}                              JSON (?version=N); ?format=text|markdown
GET   /v1/notes/{note_id}/versions                     every version, oldest first
GET   /v1/notes/{note_id}/sections/{key}/provenance    transcript segments behind a section
PATCH /v1/notes/{note_id}/sections/{key}               edit or add a section (new version)
POST  /v1/notes/{note_id}/sign                         draft -> signed
POST  /v1/notes/{note_id}/addenda                      correction to a signed note (201)

Scopes follow the session endpoints: sessions:read to read, sessions:write
to generate, edit, sign and add addenda. A note or session of another
tenant is a 404, never a 403.

Professional identity (decision B7): `professional_ref` on an edit,
signature or addendum is the client's own reference for the professional,
trusted under the tenant's API key -- the backend does not authenticate
individual professionals. It is stored on the version / signature /
addendum and in the audit log, next to the API key id.
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession as DbAsyncSession

from percival.api.deps import require_scope
from percival.api.v1.session_transcript import TranscriptSegmentResponse
from percival.compliance.audit import record_enqueue_failure, record_event, record_read
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_db
from percival.errors import ConflictError, NotFoundError, ServiceUnavailableError
from percival.extraction.service import get_extraction, get_latest_extraction
from percival.ingestion.models import Session
from percival.notes.assembly import clean_content
from percival.notes.jobs import enqueue_note, request_job_id, signed_event_payload
from percival.notes.lenses import SECTION_KEY_PATTERN, default_lens_key, get_lens, list_lenses
from percival.notes.models import Note, NoteAddendum, NoteVersion
from percival.notes.render import AddendumView, NoteView, render_markdown, render_text
from percival.notes.schema import CitedFact, DiscardedCitation, NoteSection, SectionAuthorship
from percival.notes.service import (
    NoteSignedError,
    add_addendum,
    edit_section,
    get_note,
    get_note_version,
    list_addenda,
    list_note_versions,
    list_session_notes,
    load_sections,
    sign_note,
)
from percival.platform.auth import TenantContext
from percival.platform.webhook_jobs import publish_event
from percival.transcripts.service import list_segments

notes_router = APIRouter(tags=["notes"])

SectionKey = Annotated[str, Path(pattern=SECTION_KEY_PATTERN, description="Section key.")]
ProfessionalRef = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        description=(
            "The client's reference for the professional acting (decision B7: trusted under "
            "the tenant's API key; the backend does not authenticate professionals)."
        ),
    ),
]
_MAX_TEXT = 20_000


# --- schemas -------------------------------------------------------------------------


class LensSectionResponse(BaseModel):
    key: str
    heading: str


class LensResponse(BaseModel):
    key: str
    version: int
    name: str
    description: str
    sections: list[LensSectionResponse]


class LensesResponse(BaseModel):
    default: str
    lenses: list[LensResponse]


class NoteGenerationRequest(BaseModel):
    lens: str | None = Field(
        default=None,
        max_length=50,
        description="Lens key (GET /v1/note-lenses). The default lens (soap) when omitted.",
    )


class NoteGenerationResponse(BaseModel):
    session_id: str
    status: Literal["queued"]
    job_id: str
    lens: str
    extraction_id: str
    extraction_version: int


class NoteSummary(BaseModel):
    id: str
    session_id: str
    lens: str
    lens_version: int
    title: str
    status: Literal["draft", "signed"]
    trigger: Literal["auto", "request"]
    extraction_id: str
    extraction_version: int
    current_version: int
    needs_review_count: int
    created_at: datetime
    updated_at: datetime
    signed_by: str | None = None
    signed_at: datetime | None = None
    signed_version: int | None = None


class SessionNotesResponse(BaseModel):
    session_id: str
    notes: list[NoteSummary]


class NoteVersionAuthor(BaseModel):
    """Who produced a version: the AI draft, or a professional's edit."""

    type: Literal["ai", "professional"]
    ref: str | None = None
    change_kind: Literal["generated", "section_edited", "section_added"]
    section_key: str | None = None


class NoteProvenance(BaseModel):
    """Which model and prompt produced the AI draft (absent for edits and
    for a draft built without a model call)."""

    provider: str | None = None
    model: str | None = None
    requested_model: str | None = None
    profile_key: str | None = None
    prompt_name: str | None = None
    prompt_version: int | None = None


class NoteUsage(BaseModel):
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    cost_usd: float | None = None
    latency_seconds: float | None = None
    llm_attempts: int


class AddendumResponse(BaseModel):
    id: str
    note_id: str
    sequence: int
    content: str
    author_ref: str
    created_at: datetime


class NoteResponse(NoteSummary):
    version: int = Field(description="The version shown (the current one unless ?version=).")
    version_created_at: datetime
    author: NoteVersionAuthor
    review_section_keys: list[str] = Field(
        description="Sections that should be checked before signing (needs_review)."
    )
    sections: list[NoteSection]
    addenda: list[AddendumResponse]
    discarded_citations: list[DiscardedCitation]
    uncited_facts: list[str] = Field(
        description="Paths of extraction facts that no section of the AI draft cites."
    )
    provenance: NoteProvenance
    usage: NoteUsage


class NoteVersionSummary(BaseModel):
    version: int
    created_at: datetime
    author: NoteVersionAuthor
    needs_review_count: int
    provenance: NoteProvenance


class NoteVersionsResponse(BaseModel):
    note_id: str
    current_version: int
    versions: list[NoteVersionSummary]


class SectionProvenanceResponse(BaseModel):
    note_id: str
    version: int
    section_key: str
    heading: str
    authorship: SectionAuthorship
    provenance_spans: list[str]
    cited_facts: list[CitedFact]
    segments: list[TranscriptSegmentResponse] = Field(
        description="The transcript segments behind the section (or behind the facts "
        "selected with ?fact=), in transcript order."
    )


class SectionEditRequest(BaseModel):
    content: str = Field(max_length=_MAX_TEXT, description="The section's new text.")
    heading: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Required to add a section the note does not have; optional otherwise.",
    )
    professional_ref: ProfessionalRef
    expected_version: int | None = Field(
        default=None,
        ge=1,
        description="When given, the edit is refused (409) unless this is the current version.",
    )


class SignRequest(BaseModel):
    professional_ref: ProfessionalRef
    expected_version: int | None = Field(
        default=None,
        ge=1,
        description=(
            "The version the professional reviewed; the signature is refused (409) if the "
            "note has changed since."
        ),
    )


class AddendumRequest(BaseModel):
    content: str = Field(min_length=1, max_length=_MAX_TEXT)
    professional_ref: ProfessionalRef


# --- helpers -------------------------------------------------------------------------


async def _require_session(db: DbAsyncSession, tenant_id: str, session_id: str) -> Session:
    repo = await TenantScopedRepository.create(db, tenant_id, Session)
    session = await repo.get(session_id)
    if session is None:
        raise NotFoundError("Session not found.")
    return session


async def _require_note(db: DbAsyncSession, tenant_id: str, note_id: str) -> Note:
    note = await get_note(db, tenant_id=tenant_id, note_id=note_id)
    if note is None:
        raise NotFoundError("Note not found.")
    return note


async def _require_version(
    db: DbAsyncSession, tenant_id: str, note: Note, version: int | None
) -> NoteVersion:
    number = version if version is not None else note.current_version
    row = await get_note_version(db, tenant_id=tenant_id, note_id=note.id, version=number)
    if row is None:
        raise NotFoundError(f"Note version {number} does not exist.")
    return row


def _summary_fields(note: Note) -> dict[str, object]:
    return {
        "id": note.id,
        "session_id": note.session_id,
        "lens": note.lens,
        "lens_version": note.lens_version,
        "title": note.title,
        "status": note.status,
        "trigger": note.trigger,
        "extraction_id": note.extraction_id,
        "extraction_version": note.extraction_version,
        "current_version": note.current_version,
        "needs_review_count": note.needs_review_count,
        "created_at": note.created_at,
        "updated_at": note.updated_at,
        "signed_by": note.signed_by,
        "signed_at": note.signed_at,
        "signed_version": note.signed_version,
    }


def _author(version: NoteVersion) -> NoteVersionAuthor:
    return NoteVersionAuthor.model_validate(
        {
            "type": version.author_type,
            "ref": version.author_ref,
            "change_kind": version.change_kind,
            "section_key": version.section_key,
        }
    )


def _provenance(version: NoteVersion) -> NoteProvenance:
    return NoteProvenance(
        provider=version.provider,
        model=version.model,
        requested_model=version.requested_model,
        profile_key=version.profile_key,
        prompt_name=version.prompt_name,
        prompt_version=version.prompt_version,
    )


def _addendum(row: NoteAddendum) -> AddendumResponse:
    return AddendumResponse(
        id=row.id,
        note_id=row.note_id,
        sequence=row.sequence,
        content=row.content,
        author_ref=row.author_ref,
        created_at=row.created_at,
    )


async def _audit_note_read(
    db: DbAsyncSession, tenant: TenantContext, note: Note, version: int, **details: object
) -> None:
    """One `note.read` audit event for a read of a note's content (WP6):
    ids, the version, and the view/format/section key -- never content."""
    await record_read(
        db,
        tenant_id=tenant.tenant_id,
        actor_id=tenant.api_key_id,
        resource_type="note",
        resource_id=note.id,
        session_id=note.session_id,
        details={"version": version, **details},
    )


async def _note_response(
    db: DbAsyncSession, tenant_id: str, note: Note, version: NoteVersion
) -> NoteResponse:
    sections = load_sections(version)
    addenda = await list_addenda(db, tenant_id=tenant_id, note_id=note.id)
    return NoteResponse.model_validate(
        {
            **_summary_fields(note),
            "version": version.version,
            "version_created_at": version.created_at,
            "author": _author(version),
            "review_section_keys": [s.key for s in sections if s.needs_review],
            "sections": sections,
            "addenda": [_addendum(a) for a in addenda],
            "discarded_citations": [
                DiscardedCitation.model_validate(d) for d in version.discarded_citations
            ],
            "uncited_facts": list(version.uncited_facts),
            "provenance": _provenance(version),
            "usage": NoteUsage(
                input_tokens=version.input_tokens,
                output_tokens=version.output_tokens,
                cache_read_input_tokens=version.cache_read_input_tokens,
                cache_creation_input_tokens=version.cache_creation_input_tokens,
                cost_usd=version.cost_usd,
                latency_seconds=version.latency_seconds,
                llm_attempts=version.llm_attempts,
            ),
        }
    )


def _matches(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(f"{prefix}.") or path.startswith(f"{prefix}[")


# --- lenses ----------------------------------------------------------------------------


@notes_router.get("/note-lenses")
async def list_note_lenses(
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
) -> LensesResponse:
    """The built-in note formats (lenses) and their sections."""
    return LensesResponse(
        default=default_lens_key(),
        lenses=[
            LensResponse(
                key=lens.key,
                version=lens.version,
                name=lens.name,
                description=lens.description,
                sections=[LensSectionResponse(key=s.key, heading=s.heading) for s in lens.sections],
            )
            for lens in list_lenses()
        ],
    )


# --- session notes -----------------------------------------------------------------------


@notes_router.post("/sessions/{session_id}/notes", status_code=202, tags=["sessions"])
async def request_session_note(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
    body: NoteGenerationRequest | None = None,
) -> NoteGenerationResponse:
    """Queues a new note of the session in the requested lens, built from the
    session's latest completed extraction. Every request creates a separate
    note; existing notes are never changed. Completion is signalled by the
    note.generated / note.failed webhooks; the note then appears in GET
    /v1/sessions/{id}/notes."""
    await _require_session(db, tenant.tenant_id, session_id)
    lens = get_lens(body.lens if body is not None and body.lens else default_lens_key())
    extraction = await get_latest_extraction(
        db, tenant_id=tenant.tenant_id, session_id=session_id, completed_only=True
    )
    if extraction is None:
        raise ConflictError(
            "The session has no completed extraction yet; notes are generated from the "
            "extraction (see GET /v1/sessions/{id}/extraction).",
            details={"session_id": session_id},
        )

    # Audit first, then enqueue: a job never runs without its note.requested
    # event. If the queue then fails, a note.enqueue_failed event follows
    # and the client gets 503 (nothing was queued; retrying is safe).
    job_id = request_job_id(session_id)
    await record_event(
        db,
        tenant_id=tenant.tenant_id,
        action="note.requested",
        actor_id=tenant.api_key_id,
        resource_type="session",
        resource_id=session_id,
        details={
            "lens": lens.key,
            "extraction_id": extraction.id,
            "extraction_version": extraction.version,
            "job_id": job_id,
        },
    )
    await db.commit()
    try:
        queued = await enqueue_note(
            tenant.tenant_id,
            session_id,
            extraction_id=extraction.id,
            lens=lens.key,
            trigger="request",
            job_id=job_id,
        )
    except Exception as exc:
        await record_enqueue_failure(
            db,
            tenant_id=tenant.tenant_id,
            action="note.enqueue_failed",
            session_id=session_id,
            job_id=job_id,
            error=exc,
        )
        raise ServiceUnavailableError(
            "The note could not be queued; nothing was started. Try again.",
            details={"session_id": session_id},
        ) from None
    if queued is None:  # pragma: no cover -- request job ids are unique per request
        raise ConflictError("An identical note generation is already queued.")
    return NoteGenerationResponse(
        session_id=session_id,
        status="queued",
        job_id=job_id,
        lens=lens.key,
        extraction_id=extraction.id,
        extraction_version=extraction.version,
    )


@notes_router.get(
    "/sessions/{session_id}/notes", tags=["sessions"], response_model_exclude_none=True
)
async def list_notes_of_session(
    session_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> SessionNotesResponse:
    await _require_session(db, tenant.tenant_id, session_id)
    notes = await list_session_notes(db, tenant_id=tenant.tenant_id, session_id=session_id)
    return SessionNotesResponse(
        session_id=session_id,
        notes=[NoteSummary.model_validate(_summary_fields(n)) for n in notes],
    )


# --- one note ----------------------------------------------------------------------------------


@notes_router.get(
    "/notes/{note_id}",
    response_model=NoteResponse,
    response_model_exclude_none=True,
    responses={
        200: {
            "description": (
                "The note as JSON, or rendered as plain text / Markdown with ?format=text "
                "or ?format=markdown."
            ),
            "content": {
                "text/plain": {"schema": {"type": "string"}},
                "text/markdown": {"schema": {"type": "string"}},
            },
        }
    },
)
async def read_note(
    note_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
    version: Annotated[int | None, Query(ge=1, description="A specific version.")] = None,
    output_format: Annotated[
        Literal["json", "text", "markdown"],
        Query(
            alias="format",
            description="json (default), or text / markdown for pasting into an EHR.",
        ),
    ] = "json",
) -> NoteResponse | Response:
    """The note with its sections, per-section provenance and review flags,
    and its addenda once signed. Status and signature are the note's
    current ones; the sections are those of the version shown."""
    note = await _require_note(db, tenant.tenant_id, note_id)
    row = await _require_version(db, tenant.tenant_id, note, version)
    if output_format == "json":
        response = await _note_response(db, tenant.tenant_id, note, row)
        await _audit_note_read(db, tenant, note, row.version, format="json")
        return response

    # The signature line and the addenda belong to the version that was
    # signed; an earlier version is rendered as the unsigned draft it was.
    is_signed_version = note.is_signed and row.version == note.signed_version
    addenda = (
        await list_addenda(db, tenant_id=tenant.tenant_id, note_id=note.id)
        if is_signed_version
        else []
    )
    await _audit_note_read(db, tenant, note, row.version, format=output_format)
    view = NoteView(
        title=note.title,
        sections=load_sections(row),
        signed_by=note.signed_by if is_signed_version else None,
        signed_at=note.signed_at if is_signed_version else None,
        addenda=[
            AddendumView(
                sequence=a.sequence,
                content=a.content,
                author_ref=a.author_ref,
                created_at=a.created_at,
            )
            for a in addenda
        ],
    )
    if output_format == "text":
        return PlainTextResponse(render_text(view))
    return Response(render_markdown(view), media_type="text/markdown; charset=utf-8")


@notes_router.get("/notes/{note_id}/versions", response_model_exclude_none=True)
async def list_versions_of_note(
    note_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> NoteVersionsResponse:
    note = await _require_note(db, tenant.tenant_id, note_id)
    versions = await list_note_versions(db, tenant_id=tenant.tenant_id, note_id=note.id)
    return NoteVersionsResponse(
        note_id=note.id,
        current_version=note.current_version,
        versions=[
            NoteVersionSummary(
                version=v.version,
                created_at=v.created_at,
                author=_author(v),
                needs_review_count=v.needs_review_count,
                provenance=_provenance(v),
            )
            for v in versions
        ],
    )


@notes_router.get(
    "/notes/{note_id}/sections/{key}/provenance", response_model_exclude_none=True
)
async def read_section_provenance(
    note_id: str,
    key: SectionKey,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:read"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
    version: Annotated[int | None, Query(ge=1, description="A specific version.")] = None,
    fact: Annotated[
        str | None,
        Query(
            max_length=200,
            description=(
                "Only the cited facts at or under this extraction path, e.g. 'allergies' or "
                "'plan.prescribed_medications[0]'."
            ),
        ),
    ] = None,
) -> SectionProvenanceResponse:
    """Where a section's content was said: its cited facts and the
    transcript segments they cite (specs/note-generation: Section-level
    provenance)."""
    note = await _require_note(db, tenant.tenant_id, note_id)
    row = await _require_version(db, tenant.tenant_id, note, version)
    section = next((s for s in load_sections(row) if s.key == key), None)
    if section is None:
        raise NotFoundError(f"Section {key!r} does not exist in version {row.version}.")

    facts = [f for f in section.cited_facts if fact is None or _matches(f.path, fact)]
    span_ids = (
        set(section.provenance_spans)
        if fact is None
        else {span for f in facts for span in f.spans}
    )
    segments: list[TranscriptSegmentResponse] = []
    extraction = await get_extraction(
        db, tenant_id=tenant.tenant_id, extraction_id=note.extraction_id
    )
    if span_ids and extraction is not None and extraction.transcript_id is not None:
        segments = [
            TranscriptSegmentResponse.from_model(s)
            for s in await list_segments(
                db, tenant_id=tenant.tenant_id, transcript_id=extraction.transcript_id
            )
            if s.id in span_ids
        ]
    await _audit_note_read(
        db, tenant, note, row.version, view="section_provenance", section=section.key
    )
    return SectionProvenanceResponse(
        note_id=note.id,
        version=row.version,
        section_key=section.key,
        heading=section.heading,
        authorship=section.authorship,
        provenance_spans=section.provenance_spans,
        cited_facts=facts,
        segments=segments,
    )


@notes_router.patch("/notes/{note_id}/sections/{key}", response_model_exclude_none=True)
async def edit_note_section(
    note_id: str,
    key: SectionKey,
    body: SectionEditRequest,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> NoteResponse:
    """Edits a section of a draft note (authorship becomes human_edited), or
    adds a section the lens did not produce (human_added; `heading`
    required). Each change is a new version; earlier versions stay
    readable. A signed note is refused with 409 (the attempt is audited):
    corrections to a signed note are addenda."""
    try:
        change = await edit_section(
            db,
            tenant_id=tenant.tenant_id,
            note_id=note_id,
            key=key,
            content=clean_content(body.content),
            heading=" ".join(body.heading.split()) if body.heading else None,
            professional_ref=body.professional_ref,
            actor_id=tenant.api_key_id,
            expected_version=body.expected_version,
        )
    except NoteSignedError:
        await db.commit()  # keep the audit record of the refused edit
        raise
    await db.commit()
    return await _note_response(db, tenant.tenant_id, change.note, change.version)


@notes_router.post("/notes/{note_id}/sign", response_model_exclude_none=True)
async def sign_note_endpoint(
    note_id: str,
    body: SignRequest,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> NoteResponse:
    """Signs a draft note: records the signer reference and time, freezes
    the note (later edits are refused with 409) and writes the audit event.
    Emits the note.signed webhook -- queued with the signature in one
    commit and sent by the worker, so the response never waits on the
    tenant's endpoint."""
    try:
        note = await sign_note(
            db,
            tenant_id=tenant.tenant_id,
            note_id=note_id,
            professional_ref=body.professional_ref,
            actor_id=tenant.api_key_id,
            expected_version=body.expected_version,
        )
    except NoteSignedError:
        await db.commit()  # keep the audit record of the refused signature
        raise
    await publish_event(
        db, tenant_id=tenant.tenant_id, event_type="note.signed", payload=signed_event_payload(note)
    )
    row = await _require_version(db, tenant.tenant_id, note, None)
    return await _note_response(db, tenant.tenant_id, note, row)


@notes_router.post("/notes/{note_id}/addenda", status_code=201)
async def add_note_addendum(
    note_id: str,
    body: AddendumRequest,
    tenant: Annotated[TenantContext, Depends(require_scope("sessions:write"))],
    db: Annotated[DbAsyncSession, Depends(get_db)],
) -> AddendumResponse:
    """Adds a correction to a signed note, linked to it; the signed note
    itself never changes. A draft is refused with 409 (edit its sections
    instead)."""
    _, addendum = await add_addendum(
        db,
        tenant_id=tenant.tenant_id,
        note_id=note_id,
        content=clean_content(body.content),
        professional_ref=body.professional_ref,
        actor_id=tenant.api_key_id,
    )
    await db.commit()
    return _addendum(addendum)
