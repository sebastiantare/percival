"""Note export -- specs/note-generation: Note export (plain text and Markdown
suitable for pasting into any EHR).

Pure functions over a NoteView. Both renderings contain only clinical
content a clinician would paste: the title, each non-empty section under its
heading, the signature line once signed, and the addenda. Provenance, review
flags, ids and JSON never appear in them -- those are in the structured JSON.
Sections with no content are left out (the JSON keeps them, empty).

Times are shown in UTC with the zone named, since the API does not know the
reader's time zone.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from percival.notes.schema import NoteSection


@dataclass(frozen=True)
class AddendumView:
    sequence: int
    content: str
    author_ref: str
    created_at: datetime


@dataclass(frozen=True)
class NoteView:
    title: str
    sections: Sequence[NoteSection]
    signed_by: str | None = None
    signed_at: datetime | None = None
    addenda: Sequence[AddendumView] = field(default_factory=tuple)


def _when(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _paragraphs(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    return "\n".join(lines).strip()


def render_text(view: NoteView) -> str:
    """Plain text: title, then HEADING / content blocks separated by a blank
    line, the signature line and the addenda."""
    blocks = [" ".join(view.title.split())]
    for section in view.sections:
        content = _paragraphs(section.content)
        if content:
            blocks.append(f"{section.heading.upper()}\n{content}")
    if view.signed_by and view.signed_at:
        blocks.append(f"Firmado por {view.signed_by} el {_when(view.signed_at)}.")
    for addendum in view.addenda:
        blocks.append(
            f"ADENDA {addendum.sequence} ({_when(addendum.created_at)}, {addendum.author_ref})\n"
            f"{_paragraphs(addendum.content)}"
        )
    return "\n\n".join(blocks) + "\n"


def render_markdown(view: NoteView) -> str:
    blocks = [f"# {' '.join(view.title.split())}"]
    for section in view.sections:
        content = _paragraphs(section.content)
        if content:
            blocks.append(f"## {section.heading}\n\n{content}")
    if view.signed_by and view.signed_at:
        blocks.append(f"---\n\n*Firmado por {view.signed_by} el {_when(view.signed_at)}.*")
    for addendum in view.addenda:
        blocks.append(
            f"## Adenda {addendum.sequence}\n\n"
            f"*{_when(addendum.created_at)}, {addendum.author_ref}*\n\n"
            f"{_paragraphs(addendum.content)}"
        )
    return "\n\n".join(blocks) + "\n"
