"""Built-in templates -- specs/output-templates: Built-in templates ("usable by
any tenant without registration: soap-json, note-text, full-extraction").

Deterministic projections, no model call:

- `soap-json`: the session's most recent SOAP note (lens "soap"), current
  version, as {title, note_status, subjetivo, objetivo, analisis, plan} --
  one string per lens section. Empty sections are listed in
  unmapped_fields (not_mentioned); each section's provenance is the note
  section's (its cited facts and their spans).
- `note-text`: the session's most recent note in any lens, current version,
  rendered as plain text exactly like GET /v1/notes/{id}?format=text
  (title, non-empty sections, the signature line and addenda when that
  version is the signed one), as {title, lens, note_status, text}.
- `full-extraction`: the session's latest completed extraction payload, the
  canonical clinical model itself (extraction/schema.py), with the
  provenance of every fact. Nothing is "unmapped" in a dump.

A session without the note a built-in needs is a 409 at the API (generate
the note first); the extraction is always the one the note was built from,
or the latest completed one for full-extraction.
"""

from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from typing import Any, Literal

from jsonschema import Draft202012Validator

from percival.extraction.schema import ClinicalExtraction, iter_facts
from percival.notes.lenses import get_lens
from percival.notes.render import AddendumView, NoteView, render_text
from percival.notes.schema import NoteSection
from percival.templates.engine import MappingOutcome, TemplateDocumentInvalidError
from percival.templates.schema import (
    FieldCitation,
    FieldProvenance,
    ReviewReason,
    UnmappedField,
)

BuiltinNeed = Literal["soap_note", "note", "extraction"]
SOAP_LENS = "soap"
BUILTIN_VERSION = 1
BUILTIN_LOCALE = "es-CL"


@dataclass(frozen=True)
class BuiltinTemplate:
    name: str
    description: str
    needs: BuiltinNeed
    version: int = BUILTIN_VERSION
    locale: str = BUILTIN_LOCALE

    @property
    def schema(self) -> dict[str, Any]:
        return builtin_schema(self.name)


@dataclass(frozen=True)
class NoteSnapshot:
    """One version of a stored note, as the built-ins read it."""

    note_id: str
    version: int
    lens: str
    title: str
    status: str
    sections: tuple[NoteSection, ...]
    signed_by: str | None = None
    signed_at: datetime | None = None
    addenda: tuple[AddendumView, ...] = field(default_factory=tuple)


BUILTINS: dict[str, BuiltinTemplate] = {
    t.name: t
    for t in (
        BuiltinTemplate(
            "soap-json",
            "Structured SOAP: the session's most recent SOAP note (current version), one string "
            "per section, with per-section provenance.",
            "soap_note",
        ),
        BuiltinTemplate(
            "note-text",
            "Plain-text note: the session's most recent note in any lens (current version), "
            "rendered as for pasting into an EHR.",
            "note",
        ),
        BuiltinTemplate(
            "full-extraction",
            "The canonical clinical model: the session's latest completed extraction, every "
            "fact with its transcript spans.",
            "extraction",
        ),
    )
}


def get_builtin(name: str) -> BuiltinTemplate | None:
    return BUILTINS.get(name)


@cache
def _soap_schema() -> dict[str, Any]:
    lens = get_lens(SOAP_LENS)
    properties: dict[str, Any] = {
        "title": {"type": "string", "description": "Título de la nota."},
        "note_status": {
            "type": "string",
            "enum": ["draft", "signed"],
            "description": "Estado de la nota: borrador (draft) o firmada (signed).",
        },
    }
    for section in lens.sections:
        properties[section.key] = {
            "type": "string",
            "description": f"{section.heading}: {section.instruction}",
        }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


@cache
def _note_text_schema() -> dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": ["title", "lens", "note_status", "text"],
        "properties": {
            "title": {"type": "string", "description": "Título de la nota."},
            "lens": {"type": "string", "description": "Formato (lens) de la nota."},
            "note_status": {
                "type": "string",
                "enum": ["draft", "signed"],
                "description": "Estado de la nota.",
            },
            "text": {
                "type": "string",
                "description": "La nota en texto plano, para pegar en una ficha clínica.",
            },
        },
    }


@cache
def _extraction_schema() -> dict[str, Any]:
    schema = ClinicalExtraction.model_json_schema(mode="serialization")
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **schema}


def builtin_schema(name: str) -> dict[str, Any]:
    return {
        "soap-json": _soap_schema,
        "note-text": _note_text_schema,
        "full-extraction": _extraction_schema,
    }[name]()


def _validated(name: str, document: dict[str, Any]) -> dict[str, Any]:
    errors = list(Draft202012Validator(builtin_schema(name)).iter_errors(document))
    if errors:  # pragma: no cover -- the projections are built to their schemas
        raise TemplateDocumentInvalidError(
            f"Built-in template {name} produced a document that does not validate "
            f"({errors[0].validator})."
        )
    return document


def _review(needs_review: bool) -> list[ReviewReason]:
    return ["fact_needs_review"] if needs_review else []


def _section_provenance(section: NoteSection, path: str) -> FieldProvenance:
    review = _review(any(f.needs_review for f in section.cited_facts))
    return FieldProvenance(
        path=path,
        source="builtin",
        binding=f"note.{section.key}",
        cited_facts=[
            FieldCitation(path=f.path, spans=list(f.spans), needs_review=f.needs_review)
            for f in section.cited_facts
        ],
        spans=list(section.provenance_spans),
        needs_review=bool(review),
        review_reasons=review,
    )


def render_soap_json(note: NoteSnapshot) -> MappingOutcome:
    lens = get_lens(SOAP_LENS)
    by_key = {s.key: s for s in note.sections}
    document: dict[str, Any] = {"title": note.title, "note_status": note.status}
    unmapped: list[UnmappedField] = []
    provenance: list[FieldProvenance] = []
    for lens_section in lens.sections:
        section = by_key.get(lens_section.key)
        content = section.content.strip() if section is not None else ""
        document[lens_section.key] = content
        if section is None or not content:
            unmapped.append(
                UnmappedField(path=lens_section.key, reason="not_mentioned", source="builtin")
            )
        else:
            provenance.append(_section_provenance(section, lens_section.key))
    return MappingOutcome(
        document=_validated("soap-json", document),
        unmapped=unmapped,
        provenance=provenance,
        discarded=[],
        llm_results=[],
        model_status="not_needed",
        note_used=True,
        filled=len(provenance),
    )


def render_note_text(note: NoteSnapshot) -> MappingOutcome:
    view = NoteView(
        title=note.title,
        sections=list(note.sections),
        signed_by=note.signed_by,
        signed_at=note.signed_at,
        addenda=note.addenda,
    )
    spans: list[str] = []
    citations: dict[str, FieldCitation] = {}
    for section in note.sections:
        spans.extend(s for s in section.provenance_spans if s not in spans)
        for fact in section.cited_facts:
            citations.setdefault(
                fact.path,
                FieldCitation(
                    path=fact.path, spans=list(fact.spans), needs_review=fact.needs_review
                ),
            )
    review = _review(any(c.needs_review for c in citations.values()))
    document = {
        "title": note.title,
        "lens": note.lens,
        "note_status": note.status,
        "text": render_text(view),
    }
    return MappingOutcome(
        document=_validated("note-text", document),
        unmapped=[],
        provenance=[
            FieldProvenance(
                path="text",
                source="builtin",
                binding=f"note:{note.lens}",
                cited_facts=list(citations.values()),
                spans=spans,
                needs_review=bool(review),
                review_reasons=review,
            )
        ],
        discarded=[],
        llm_results=[],
        model_status="not_needed",
        note_used=True,
        filled=1,
    )


def render_full_extraction(clinical: ClinicalExtraction) -> MappingOutcome:
    provenance = [
        FieldProvenance(
            path=ref.path,
            source="builtin",
            binding=ref.path,
            cited_facts=[
                FieldCitation(
                    path=ref.path, spans=list(ref.spans), needs_review=ref.fact.needs_review
                )
            ],
            spans=list(ref.spans),
            needs_review=ref.fact.needs_review,
            review_reasons=_review(ref.fact.needs_review),
        )
        for ref in iter_facts(clinical)
    ]
    return MappingOutcome(
        document=_validated("full-extraction", clinical.to_payload()),
        unmapped=[],
        provenance=provenance,
        discarded=[],
        llm_results=[],
        model_status="not_needed",
        filled=len(provenance),
    )
