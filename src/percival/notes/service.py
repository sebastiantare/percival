"""Note persistence -- the only writer for Note, NoteVersion and NoteAddendum
rows (like extraction/service.py for extractions), and the read side the API
uses. specs/note-generation: Note editing with authorship tracking, Sign-off
state machine.

State machine: a note is created as `draft` (version 1, the AI draft).
While it is a draft, each section edit or addition inserts the next
immutable version (authorship `human_edited` / `human_added`) -- prior
versions stay readable. Signing moves it to `signed` once, recording the
signer reference, the time and the version signed; from then on the note
and its versions are frozen (edits and a second signature raise
NoteSignedError, 409, and the rejection is audit-logged) and corrections
are addenda linked to the note. The database enforces the same with
triggers (migration c4f7a2e9d1b5).

Every write locks the note row first, so an edit and a signature racing
each other serialize: the loser sees the winner's result (a signed note, or
a newer version when it passed expected_version).

Identity (decision B7): the professional reference on an edit, signature or
addendum is supplied by the client under the tenant's API key; the backend
has no per-professional authentication. The API key id is recorded as the
audit actor next to it.

Functions here flush but never commit: the caller (stage or API handler)
owns the transaction. Audit details carry ids, keys, counts and the
professional reference -- never note text.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.audit import record_event
from percival.db.repository import TenantScopedRepository
from percival.errors import ConflictError, NotFoundError, ValidationFailedError
from percival.extraction.models import Extraction
from percival.llm.base import LLMResult
from percival.notes.assembly import AssembledNote
from percival.notes.lenses import Lens
from percival.notes.models import (
    STATUS_DRAFT,
    STATUS_SIGNED,
    ChangeKind,
    Note,
    NoteAddendum,
    NoteTrigger,
    NoteVersion,
)
from percival.notes.schema import NoteSection, SectionAuthorship


class NoteSignedError(ConflictError):
    """The note is signed: it can no longer change (add an addendum instead)."""

    code = "note_signed"


class NoteNotSignedError(ConflictError):
    code = "note_not_signed"


class NoteVersionConflictError(ConflictError):
    """The caller acted on a version that is no longer the current one."""

    code = "note_version_conflict"


@dataclass(frozen=True)
class SectionChange:
    note: Note
    version: NoteVersion
    # False when the submitted text and heading equal the current ones: no
    # version is written for a no-op.
    changed: bool
    change_kind: ChangeKind | None


# --- reads ---------------------------------------------------------------------------


async def get_note(db: AsyncSession, *, tenant_id: str, note_id: str) -> Note | None:
    repo = await TenantScopedRepository.create(db, tenant_id, Note)
    return await repo.get(note_id)


async def get_note_by_job(
    db: AsyncSession, *, tenant_id: str, session_id: str, job_id: str
) -> Note | None:
    repo = await TenantScopedRepository.create(db, tenant_id, Note)
    rows = await repo.list(where=(Note.session_id == session_id) & (Note.job_id == job_id), limit=1)
    return rows[0] if rows else None


async def list_session_notes(db: AsyncSession, *, tenant_id: str, session_id: str) -> list[Note]:
    """Every note of the session, oldest first."""
    repo = await TenantScopedRepository.create(db, tenant_id, Note)
    return await repo.list(
        where=Note.session_id == session_id, order_by=Note.created_at.asc()
    )


async def get_note_version(
    db: AsyncSession, *, tenant_id: str, note_id: str, version: int
) -> NoteVersion | None:
    repo = await TenantScopedRepository.create(db, tenant_id, NoteVersion)
    rows = await repo.list(
        where=(NoteVersion.note_id == note_id) & (NoteVersion.version == version), limit=1
    )
    return rows[0] if rows else None


async def list_note_versions(
    db: AsyncSession, *, tenant_id: str, note_id: str
) -> list[NoteVersion]:
    """Every version of the note, oldest first."""
    repo = await TenantScopedRepository.create(db, tenant_id, NoteVersion)
    return await repo.list(
        where=NoteVersion.note_id == note_id, order_by=NoteVersion.version.asc()
    )


async def list_addenda(db: AsyncSession, *, tenant_id: str, note_id: str) -> list[NoteAddendum]:
    repo = await TenantScopedRepository.create(db, tenant_id, NoteAddendum)
    return await repo.list(
        where=NoteAddendum.note_id == note_id, order_by=NoteAddendum.sequence.asc()
    )


def load_sections(version: NoteVersion) -> list[NoteSection]:
    return [NoteSection.model_validate(raw) for raw in version.sections]


# --- generation ----------------------------------------------------------------------


async def create_generated_note(
    db: AsyncSession,
    *,
    tenant_id: str,
    session_id: str,
    extraction: Extraction,
    lens: Lens,
    trigger: NoteTrigger,
    job_id: str | None,
    assembled: AssembledNote,
    llm_result: LLMResult[Any] | None,
) -> tuple[Note, NoteVersion]:
    """A new draft note and its version 1. `llm_result` is None when no
    model was called (an extraction without facts)."""
    note_repo = await TenantScopedRepository.create(db, tenant_id, Note)
    note = Note(
        tenant_id=tenant_id,
        session_id=session_id,
        extraction_id=extraction.id,
        extraction_version=extraction.version,
        lens=lens.key,
        lens_version=lens.version,
        status=STATUS_DRAFT,
        title=assembled.title,
        current_version=1,
        needs_review_count=assembled.needs_review_count,
        trigger=trigger,
        job_id=job_id,
    )
    note_repo.add(note)
    await db.flush()

    version_repo = await TenantScopedRepository.create(db, tenant_id, NoteVersion)
    version = NoteVersion(
        tenant_id=tenant_id,
        note_id=note.id,
        version=1,
        sections=[section.model_dump(mode="json") for section in assembled.sections],
        author_type="ai",
        author_ref=None,
        change_kind="generated",
        section_key=None,
        discarded_citations=[d.model_dump(mode="json") for d in assembled.discarded],
        uncited_facts=list(assembled.uncited_facts),
        needs_review_count=assembled.needs_review_count,
    )
    if llm_result is not None:
        usage = llm_result.usage
        version.provider = llm_result.provider
        version.model = llm_result.model
        version.requested_model = llm_result.requested_model
        version.profile_key = llm_result.profile_key
        version.prompt_name = llm_result.prompt_name
        version.prompt_version = llm_result.prompt_version
        version.input_tokens = usage.input_tokens
        version.output_tokens = usage.output_tokens
        version.cache_read_input_tokens = usage.cache_read_input_tokens
        version.cache_creation_input_tokens = usage.cache_creation_input_tokens
        version.cost_usd = llm_result.cost_usd
        version.latency_seconds = llm_result.latency_seconds
        version.llm_attempts = llm_result.attempts
    version_repo.add(version)
    await db.flush()
    return note, version


# --- edits, sign-off, addenda --------------------------------------------------------


async def _lock_note(db: AsyncSession, *, tenant_id: str, note_id: str) -> Note:
    """The note, row-locked for the rest of the transaction (NotFoundError
    when it does not exist for this tenant)."""
    await TenantScopedRepository.create(db, tenant_id, Note)  # sets the RLS GUC
    note = await db.scalar(
        select(Note)
        .where(Note.id == note_id, Note.tenant_id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if note is None:
        raise NotFoundError("Note not found.")
    return note


async def _reject_signed(
    db: AsyncSession,
    note: Note,
    *,
    attempted: str,
    professional_ref: str,
    actor_id: str | None,
    section_key: str | None = None,
) -> NoteSignedError:
    """Audits the refused change and returns the error to raise. The caller
    commits before raising so the audit record survives the 409."""
    details: dict[str, object] = {
        "note_id": note.id,
        "attempted": attempted,
        "reason": "note_signed",
        "professional_ref": professional_ref,
        "signed_version": note.signed_version,
    }
    if section_key is not None:
        details["section_key"] = section_key
    await record_event(
        db,
        tenant_id=note.tenant_id,
        action="note.edit_rejected",
        actor_id=actor_id,
        resource_type="note",
        resource_id=note.id,
        details=details,
    )
    return NoteSignedError(
        "The note is signed and can no longer change; add an addendum instead.",
        details={"note_id": note.id, "status": note.status},
    )


def _check_expected_version(note: Note, expected_version: int | None) -> None:
    if expected_version is not None and expected_version != note.current_version:
        raise NoteVersionConflictError(
            f"The note is at version {note.current_version}, not {expected_version}.",
            details={"current_version": note.current_version},
        )


async def edit_section(
    db: AsyncSession,
    *,
    tenant_id: str,
    note_id: str,
    key: str,
    content: str,
    heading: str | None,
    professional_ref: str,
    actor_id: str | None,
    expected_version: int | None = None,
) -> SectionChange:
    """Replaces a section's text (and optionally its heading), or adds a
    section the lens did not produce. Writes the next version.

    Raises NoteSignedError after auditing the attempt -- the caller must
    commit before letting it propagate -- and NoteVersionConflictError,
    ValidationFailedError (a new section without a heading), NotFoundError.
    """
    note = await _lock_note(db, tenant_id=tenant_id, note_id=note_id)
    current_version = await get_note_version(
        db, tenant_id=tenant_id, note_id=note_id, version=note.current_version
    )
    sections = load_sections(current_version) if current_version is not None else []
    existing = next((i for i, s in enumerate(sections) if s.key == key), None)
    if note.is_signed:
        raise await _reject_signed(
            db,
            note,
            attempted="section_edit" if existing is not None else "section_add",
            professional_ref=professional_ref,
            actor_id=actor_id,
            section_key=key,
        )
    _check_expected_version(note, expected_version)
    if current_version is None:  # pragma: no cover -- every note has its current version
        raise NotFoundError("Note version not found.")

    change_kind: ChangeKind
    if existing is None:
        if not heading:
            raise ValidationFailedError(
                f"Section {key!r} does not exist in this note; a heading is required to add it.",
                details={"section_key": key},
            )
        sections.append(
            NoteSection(
                key=key,
                heading=heading,
                content=content,
                authorship="human_added",
                provenance_spans=[],
                cited_facts=[],
                needs_review=False,
                needs_review_count=0,
                review_reasons=[],
            )
        )
        change_kind = "section_added"
    else:
        old = sections[existing]
        new_heading = heading or old.heading
        if old.content == content and old.heading == new_heading:
            return SectionChange(
                note=note, version=current_version, changed=False, change_kind=None
            )
        authorship: SectionAuthorship = (
            "human_added" if old.authorship == "human_added" else "human_edited"
        )
        sections[existing] = old.model_copy(
            update={"content": content, "heading": new_heading, "authorship": authorship}
        )
        change_kind = "section_edited"

    next_version = note.current_version + 1
    repo = await TenantScopedRepository.create(db, tenant_id, NoteVersion)
    version = NoteVersion(
        tenant_id=tenant_id,
        note_id=note.id,
        version=next_version,
        sections=[section.model_dump(mode="json") for section in sections],
        author_type="professional",
        author_ref=professional_ref,
        change_kind=change_kind,
        section_key=key,
        # What the AI draft left out or had removed stays visible on every
        # later version.
        discarded_citations=list(current_version.discarded_citations),
        uncited_facts=list(current_version.uncited_facts),
        needs_review_count=current_version.needs_review_count,
    )
    repo.add(version)
    note.current_version = next_version
    await db.flush()
    await record_event(
        db,
        tenant_id=tenant_id,
        action="note.section_added" if change_kind == "section_added" else "note.section_edited",
        actor_id=actor_id,
        resource_type="note",
        resource_id=note.id,
        details={
            "note_id": note.id,
            "session_id": note.session_id,
            "version": next_version,
            "section_key": key,
            "professional_ref": professional_ref,
        },
    )
    return SectionChange(note=note, version=version, changed=True, change_kind=change_kind)


async def sign_note(
    db: AsyncSession,
    *,
    tenant_id: str,
    note_id: str,
    professional_ref: str,
    actor_id: str | None,
    expected_version: int | None = None,
) -> Note:
    """draft -> signed. Raises NoteSignedError (already signed; audited --
    commit before propagating), NoteVersionConflictError, NotFoundError."""
    note = await _lock_note(db, tenant_id=tenant_id, note_id=note_id)
    if note.is_signed:
        raise await _reject_signed(
            db, note, attempted="sign", professional_ref=professional_ref, actor_id=actor_id
        )
    _check_expected_version(note, expected_version)
    note.status = STATUS_SIGNED
    note.signed_by = professional_ref
    note.signed_at = datetime.now(UTC)
    note.signed_version = note.current_version
    await db.flush()
    await record_event(
        db,
        tenant_id=tenant_id,
        action="note.signed",
        actor_id=actor_id,
        resource_type="note",
        resource_id=note.id,
        details={
            "note_id": note.id,
            "session_id": note.session_id,
            "version": note.signed_version,
            "lens": note.lens,
            "professional_ref": professional_ref,
            "signed_at": note.signed_at.isoformat(),
        },
    )
    return note


async def add_addendum(
    db: AsyncSession,
    *,
    tenant_id: str,
    note_id: str,
    content: str,
    professional_ref: str,
    actor_id: str | None,
) -> tuple[Note, NoteAddendum]:
    """A correction to a signed note, linked to it. Raises
    NoteNotSignedError for a draft (edit it instead) and NotFoundError."""
    note = await _lock_note(db, tenant_id=tenant_id, note_id=note_id)
    if not note.is_signed:
        raise NoteNotSignedError(
            "Addenda are for signed notes; edit the draft's sections instead.",
            details={"note_id": note.id, "status": note.status},
        )
    current = await db.scalar(
        select(func.max(NoteAddendum.sequence)).where(
            NoteAddendum.note_id == note.id, NoteAddendum.tenant_id == tenant_id
        )
    )
    repo = await TenantScopedRepository.create(db, tenant_id, NoteAddendum)
    addendum = NoteAddendum(
        tenant_id=tenant_id,
        note_id=note.id,
        sequence=int(current or 0) + 1,
        content=content,
        author_ref=professional_ref,
    )
    repo.add(addendum)
    await db.flush()
    await record_event(
        db,
        tenant_id=tenant_id,
        action="note.addendum_added",
        actor_id=actor_id,
        resource_type="note",
        resource_id=note.id,
        details={
            "note_id": note.id,
            "session_id": note.session_id,
            "addendum_id": addendum.id,
            "sequence": addendum.sequence,
            "professional_ref": professional_ref,
        },
    )
    return note, addendum
