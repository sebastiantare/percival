"""Model reply -> stored note sections -- specs/note-generation: Section-level
provenance; design.md D3 (provenance enforced in code, not by prompt).

Pure: no LLM, no database. For each section of the lens:

1. The cited fact paths are checked against the extraction. A path that
   names a fact keeps it; a path that names an item or a section (e.g.
   "allergies[0]") stands for every fact under it; "<fact>.value" is read
   as "<fact>". Anything else is discarded and recorded (DiscardedCitation)
   -- with the path when it is well-formed (only extraction field names and
   indices, so it carries no clinical text) and without it otherwise.
2. A section left without any valid fact is emitted empty: the model's text
   is discarded (reason unsupported_content), never stored unsupported.
3. Provenance: the section's spans are the union of its cited facts' spans.
4. Review: needs_review_count counts the cited facts the extraction flagged
   needs_review; the section is also flagged when its text has a number no
   cited fact contains, or when the model cited unknown paths for it.

The title must cite at least one valid fact too; otherwise it falls back to
the lens's default title (with the chief complaint when there is one).
Facts that no section cites are listed (uncited_facts) so a reviewer can
see what the note left out.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from typing import Any, get_args

from pydantic import BaseModel

from percival.extraction.schema import ClinicalExtraction, FactRef, iter_facts
from percival.notes.draft import ParsedNoteDraft, ParsedSection, fact_value_text
from percival.notes.lenses import Lens
from percival.notes.schema import (
    CitedFact,
    DiscardedCitation,
    DiscardReason,
    NoteSection,
    ReviewReason,
)
from percival.text.folding import fold
from percival.text.spanish_numbers import digit_numbers, numbers_in_text

TITLE_KEY = "title"
MAX_TITLE_LENGTH = 300
_NUMBER_TOLERANCE = 1e-6
_PATH = re.compile(r"^[a-z_]+(\[\d+\])*(\.[a-z_]+(\[\d+\])*)*$")
_PATH_NAME = re.compile(r"[a-z_]+")
# Numbers written with digits that do not follow a letter: "SpO2", "B12" and
# "T4" are names, not quantities; "500mg" is one.
_NOTE_NUMBER = re.compile(r"(?<![a-z0-9])\d+(?:[.,]\d+)*")


@dataclass(frozen=True)
class AssembledNote:
    title: str
    sections: list[NoteSection]
    discarded: list[DiscardedCitation] = field(default_factory=list)
    uncited_facts: list[str] = field(default_factory=list)

    @property
    def needs_review_count(self) -> int:
        """Distinct cited facts flagged needs_review, across sections."""
        return len(
            {
                fact.path
                for section in self.sections
                for fact in section.cited_facts
                if fact.needs_review
            }
        )


# --- fact paths ----------------------------------------------------------------------


def _model_classes(annotation: Any) -> list[type[BaseModel]]:
    """The Pydantic models inside a field annotation (list[X], X | None, ...)."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [model for arg in get_args(annotation) for model in _model_classes(arg)]


@cache
def extraction_field_names() -> frozenset[str]:
    """Every field name in the canonical extraction model, at any depth --
    the vocabulary a well-formed fact path is written in."""
    names: set[str] = set()
    seen: set[type[BaseModel]] = set()
    pending: list[type[BaseModel]] = [ClinicalExtraction]
    while pending:
        model = pending.pop()
        if model in seen:
            continue
        seen.add(model)
        for name, info in model.model_fields.items():
            names.add(name)
            pending.extend(_model_classes(info.annotation))
    return frozenset(names)


def is_well_formed_path(path: str) -> bool:
    if not _PATH.match(path):
        return False
    known = extraction_field_names()
    return all(name in known for name in _PATH_NAME.findall(path))


def _clean_path(raw: str) -> str:
    return raw.strip().strip("`'\"«»").strip()


def resolve_fact_paths(
    cited: Sequence[str], facts: Mapping[str, FactRef]
) -> tuple[list[FactRef], list[tuple[str | None, DiscardReason]]]:
    """(facts in citation order without duplicates, discarded (path, reason))."""
    found: dict[str, FactRef] = {}
    discarded: list[tuple[str | None, DiscardReason]] = []
    for raw in cited:
        path = _clean_path(raw)
        if path.endswith(".value") and path[: -len(".value")] in facts:
            path = path[: -len(".value")]
        if path in facts:
            found.setdefault(path, facts[path])
            continue
        nested = [
            ref
            for key, ref in facts.items()
            if path and (key.startswith(f"{path}.") or key.startswith(f"{path}["))
        ]
        if nested:
            for ref in nested:
                found.setdefault(ref.path, ref)
            continue
        if is_well_formed_path(path):
            discarded.append((path, "unknown_fact_path"))
        else:
            discarded.append((None, "malformed_fact_path"))
    return list(found.values()), discarded


# --- text checks -----------------------------------------------------------------------


def clean_content(text: str) -> str:
    """Trailing spaces removed, line endings unified, at most one blank line
    between paragraphs."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    joined = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", joined)


def numbers_written(text: str) -> list[float]:
    """Quantities written with digits in a note's text."""
    found: list[float] = []
    for match in _NOTE_NUMBER.findall(fold(text)):
        found.extend(digit_numbers(match))
    return found


def unsupported_numbers(text: str, refs: Sequence[FactRef]) -> list[float]:
    """Numbers in `text` that none of the cited facts contains (as digits or
    as Spanish number words: "cada ocho horas" supports "cada 8 horas")."""
    available = [
        number for ref in refs for number in numbers_in_text(fold(fact_value_text(ref.fact.value)))
    ]
    return [
        number
        for number in numbers_written(text)
        if not any(abs(number - a) < _NUMBER_TOLERANCE for a in available)
    ]


def _single_line(text: str) -> str:
    return " ".join(text.split())[:MAX_TITLE_LENGTH].rstrip(" .")


def fallback_title(lens: Lens, clinical: ClinicalExtraction) -> str:
    complaint = clinical.chief_complaint
    if complaint is not None and complaint.value.strip():
        value = _single_line(complaint.value)
        return _single_line(f"{lens.default_title} — {value[:1].upper()}{value[1:]}")
    return lens.default_title


# --- assembly ------------------------------------------------------------------------------


def _section(
    key: str,
    heading: str,
    parsed: ParsedSection,
    facts: Mapping[str, FactRef],
    discarded: list[DiscardedCitation],
) -> NoteSection:
    refs, rejected = resolve_fact_paths(parsed.facts, facts)
    discarded.extend(DiscardedCitation(section=key, path=p, reason=r) for p, r in rejected)
    content = clean_content(parsed.content)
    if not refs:
        if content:
            discarded.append(DiscardedCitation(section=key, reason="unsupported_content"))
        content = ""
    if not content:
        # Nothing is stated, so nothing is cited (and nothing to review).
        refs = []

    spans: list[str] = []
    for ref in refs:
        spans.extend(span for span in ref.spans if span not in spans)
    cited = [
        CitedFact(path=ref.path, spans=list(ref.spans), needs_review=ref.fact.needs_review)
        for ref in refs
    ]
    review_count = sum(1 for fact in cited if fact.needs_review)
    reasons: list[ReviewReason] = []
    if review_count:
        reasons.append("fact_needs_review")
    if content and unsupported_numbers(content, refs):
        reasons.append("number_not_in_cited_facts")
    if rejected and content:
        reasons.append("citations_discarded")
    return NoteSection(
        key=key,
        heading=heading,
        content=content,
        authorship="ai",
        provenance_spans=spans,
        cited_facts=cited,
        needs_review=bool(reasons),
        needs_review_count=review_count,
        review_reasons=reasons,
    )


def assemble_note(
    lens: Lens, draft: ParsedNoteDraft | None, clinical: ClinicalExtraction
) -> AssembledNote:
    """`draft` is None when there was nothing to send the model (an
    extraction without facts): every section comes out empty."""
    facts = {ref.path: ref for ref in iter_facts(clinical)}
    discarded: list[DiscardedCitation] = []
    sections = [
        _section(
            section.key,
            section.heading,
            draft.sections.get(section.key, ParsedSection("", []))
            if draft is not None
            else ParsedSection("", []),
            facts,
            discarded,
        )
        for section in lens.sections
    ]

    title = fallback_title(lens, clinical)
    if draft is not None:
        title_refs, title_rejected = resolve_fact_paths(draft.title_facts, facts)
        discarded.extend(
            DiscardedCitation(section=TITLE_KEY, path=p, reason=r) for p, r in title_rejected
        )
        proposed = _single_line(draft.title)
        if proposed and title_refs:
            title = proposed
        elif proposed:
            discarded.append(DiscardedCitation(section=TITLE_KEY, reason="unsupported_content"))

    cited_paths = {fact.path for section in sections for fact in section.cited_facts}
    uncited = [path for path in facts if path not in cited_paths]
    return AssembledNote(
        title=title, sections=sections, discarded=discarded, uncited_facts=uncited
    )
