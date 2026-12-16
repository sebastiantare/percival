"""One output, end to end -- shared by the inline API path (built-ins and
fully bound templates) and the ARQ stage (templates/jobs.py): which template
(built-in or a tenant's version), what it is built from (the session's
latest completed extraction, and the note a note-reading template needs),
and running the engine or the built-in projection.

Inputs (specs/output-templates: "filling each field from the session's
canonical extraction (and note, where the field asks for narrative)"):
- extraction: the session's latest completed version; for soap-json and
  note-text, the version the note was built from;
- note: soap-json reads the most recent SOAP note, note-text the most recent
  note in any lens, a tenant template with `note.<section>` sources the most
  recent note that has one of those sections -- always its current version.
A missing input is a 409 (TemplateInputMissingError) at the API, and a final
failure (`template_input_missing`) in the stage.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from percival.errors import ConflictError
from percival.extraction.models import STATUS_COMPLETED, Extraction
from percival.extraction.schema import ClinicalExtraction
from percival.extraction.service import get_extraction, get_latest_extraction, load_payload
from percival.llm.base import LLMProvider
from percival.notes.models import Note
from percival.notes.render import AddendumView
from percival.notes.service import (
    get_note_version,
    list_addenda,
    list_session_notes,
    load_sections,
)
from percival.templates.builtins import (
    SOAP_LENS,
    BuiltinTemplate,
    NoteSnapshot,
    get_builtin,
    render_full_extraction,
    render_note_text,
    render_soap_json,
)
from percival.templates.engine import (
    MappingInput,
    MappingOutcome,
    NoteInput,
    NoteSectionInput,
    TemplateMeta,
    map_template,
)
from percival.templates.models import OutputTemplate
from percival.templates.schema import FieldCitation
from percival.templates.service import (
    UnknownTemplateError,
    get_template,
    get_template_by_id,
    load_spec,
    template_meta,
)
from percival.templates.spec import TemplateSpec


class TemplateInputMissingError(ConflictError):
    code = "template_input_missing"


@dataclass(frozen=True)
class ResolvedTemplate:
    name: str
    version: int
    builtin: BuiltinTemplate | None = None
    row: OutputTemplate | None = None
    spec: TemplateSpec | None = None
    meta: TemplateMeta | None = None

    @property
    def needs_model(self) -> bool:
        """Whether producing it may call the mapper (decides inline vs queued)."""
        return self.spec is not None and bool(self.spec.model_slots)

    @property
    def needs_note(self) -> bool:
        if self.builtin is not None:
            return self.builtin.needs in ("soap_note", "note")
        return self.spec is not None and self.spec.uses_note


@dataclass(frozen=True)
class GenerationInputs:
    extraction: Extraction
    clinical: ClinicalExtraction
    consultation_time: datetime
    note: NoteSnapshot | None = None


def _resolved_row(row: OutputTemplate) -> ResolvedTemplate:
    return ResolvedTemplate(
        name=row.name, version=row.version, row=row, spec=load_spec(row), meta=template_meta(row)
    )


async def resolve_template(
    db: AsyncSession, *, tenant_id: str, name: str, version: int | None
) -> ResolvedTemplate:
    """A built-in by name, or the tenant's version (latest when None).
    Raises UnknownTemplateError (422)."""
    builtin = get_builtin(name)
    if builtin is not None:
        if version is not None and version != builtin.version:
            raise UnknownTemplateError(
                f"Built-in template '{name}' has only version {builtin.version}.",
                details={"template": name, "version": version},
            )
        return ResolvedTemplate(name=builtin.name, version=builtin.version, builtin=builtin)
    row = await get_template(db, tenant_id=tenant_id, name=name, version=version)
    if row is None:
        raise UnknownTemplateError(
            f"No template '{name}'" + (f" version {version}" if version else "") + " exists.",
            details={"template": name, "version": version},
        )
    return _resolved_row(row)


async def resolve_template_by_id(
    db: AsyncSession, *, tenant_id: str, template_id: str | None, builtin_name: str
) -> ResolvedTemplate:
    """The stage's view: the exact version the request resolved."""
    if template_id is None:
        builtin = get_builtin(builtin_name)
        if builtin is None:
            raise UnknownTemplateError(f"No built-in template '{builtin_name}'.")
        return ResolvedTemplate(name=builtin.name, version=builtin.version, builtin=builtin)
    row = await get_template_by_id(db, tenant_id=tenant_id, template_id=template_id)
    if row is None:
        raise UnknownTemplateError(f"Template {template_id} does not exist.")
    return _resolved_row(row)


# --- inputs ------------------------------------------------------------------------------


async def _snapshot(db: AsyncSession, tenant_id: str, note: Note) -> NoteSnapshot | None:
    version = await get_note_version(
        db, tenant_id=tenant_id, note_id=note.id, version=note.current_version
    )
    if version is None:  # pragma: no cover -- every note has its current version
        return None
    is_signed_version = note.is_signed and version.version == note.signed_version
    addenda = (
        await list_addenda(db, tenant_id=tenant_id, note_id=note.id) if is_signed_version else []
    )
    return NoteSnapshot(
        note_id=note.id,
        version=version.version,
        lens=note.lens,
        title=note.title,
        status=note.status,
        sections=tuple(load_sections(version)),
        signed_by=note.signed_by if is_signed_version else None,
        signed_at=note.signed_at if is_signed_version else None,
        addenda=tuple(
            AddendumView(
                sequence=a.sequence,
                content=a.content,
                author_ref=a.author_ref,
                created_at=a.created_at,
            )
            for a in addenda
        ),
    )


async def _note_for(
    db: AsyncSession, tenant_id: str, session_id: str, resolved: ResolvedTemplate
) -> NoteSnapshot | None:
    notes = list(reversed(await list_session_notes(db, tenant_id=tenant_id, session_id=session_id)))
    if resolved.builtin is not None:
        if resolved.builtin.needs == "soap_note":
            notes = [n for n in notes if n.lens == SOAP_LENS]
        return await _snapshot(db, tenant_id, notes[0]) if notes else None
    assert resolved.spec is not None
    wanted = {
        s.source_type.note_section
        for s in resolved.spec.slots()
        if s.source_type is not None and s.source_type.note_section
    }
    for note in notes:
        snapshot = await _snapshot(db, tenant_id, note)
        if snapshot is not None and wanted & {s.key for s in snapshot.sections}:
            return snapshot
    return None


async def load_inputs(
    db: AsyncSession,
    *,
    tenant_id: str,
    session_id: str,
    consultation_time: datetime,
    resolved: ResolvedTemplate,
    extraction_id: str | None = None,
    note_id: str | None = None,
) -> GenerationInputs:
    """What the output is built from. With ids (the stage), exactly those
    versions; without (the API), the session's current ones. Raises
    TemplateInputMissingError (409)."""
    note: NoteSnapshot | None = None
    if resolved.needs_note:
        if note_id is not None:
            found = next(
                (
                    n
                    for n in await list_session_notes(
                        db, tenant_id=tenant_id, session_id=session_id
                    )
                    if n.id == note_id
                ),
                None,
            )
            note = await _snapshot(db, tenant_id, found) if found is not None else None
        else:
            note = await _note_for(db, tenant_id, session_id, resolved)
        if note is None and resolved.builtin is not None:
            what = "SOAP note" if resolved.builtin.needs == "soap_note" else "note"
            raise TemplateInputMissingError(
                f"Template '{resolved.name}' is built from the session's {what}, and the session "
                "has none yet (see POST /v1/sessions/{id}/notes).",
                details={"session_id": session_id, "template": resolved.name},
            )

    extraction: Extraction | None
    if extraction_id is not None:
        extraction = await get_extraction(db, tenant_id=tenant_id, extraction_id=extraction_id)
    elif note is not None and resolved.builtin is not None:
        # A note projection is tied to the extraction the note was built from.
        notes = await list_session_notes(db, tenant_id=tenant_id, session_id=session_id)
        source = next((n for n in notes if n.id == note.note_id), None)
        extraction = (
            await get_extraction(db, tenant_id=tenant_id, extraction_id=source.extraction_id)
            if source is not None
            else None
        )
    else:
        extraction = await get_latest_extraction(
            db, tenant_id=tenant_id, session_id=session_id, completed_only=True
        )
    clinical = (
        load_payload(extraction)
        if extraction is not None
        and extraction.session_id == session_id
        and extraction.status == STATUS_COMPLETED
        else None
    )
    if extraction is None or clinical is None:
        raise TemplateInputMissingError(
            "The session has no completed extraction yet; outputs are built from the extraction "
            "(see GET /v1/sessions/{id}/extraction).",
            details={"session_id": session_id},
        )
    return GenerationInputs(
        extraction=extraction, clinical=clinical, consultation_time=consultation_time, note=note
    )


def note_input(snapshot: NoteSnapshot | None) -> NoteInput | None:
    if snapshot is None:
        return None
    return NoteInput(
        note_id=snapshot.note_id,
        version=snapshot.version,
        sections=tuple(
            NoteSectionInput(
                key=section.key,
                content=section.content,
                cited=tuple(
                    FieldCitation(path=f.path, spans=list(f.spans), needs_review=f.needs_review)
                    for f in section.cited_facts
                ),
            )
            for section in snapshot.sections
        ),
    )


async def generate(
    resolved: ResolvedTemplate,
    *,
    clinical: ClinicalExtraction,
    consultation_time: datetime,
    note: NoteSnapshot | None,
    llm: LLMProvider | None,
    timeout_seconds: float | None = None,
    best_effort: bool = False,
    unavailable_code: str | None = None,
) -> MappingOutcome:
    """The document for `resolved` (no database access)."""
    builtin = resolved.builtin
    if builtin is not None:
        if builtin.needs == "extraction":
            return render_full_extraction(clinical)
        if note is None:
            raise TemplateInputMissingError(f"Template '{resolved.name}' needs a note.")
        return render_soap_json(note) if builtin.needs == "soap_note" else render_note_text(note)
    assert resolved.spec is not None and resolved.meta is not None
    return await map_template(
        resolved.spec,
        resolved.meta,
        MappingInput(clinical=clinical, consultation_time=consultation_time, note=note_input(note)),
        llm=llm,
        timeout_seconds=timeout_seconds,
        best_effort=best_effort,
        unavailable_code=unavailable_code,
    )
