"""Model-facing note schema and prompt -- specs/note-generation: SOAP note
generation, Section-level provenance; design.md D2 (notes are generated from
the structured extraction, never from the raw transcript) and D3
(provenance enforced by schema).

What the note model sees: the extraction's facts, one per line as
"path: value" (render_facts). It never sees the transcript. What it
returns: a title, and for every section of the lens the text plus the paths
of the facts that text states (`facts`). notes/assembly.py checks those
paths against the extraction and derives each section's provenance from
the cited facts' spans; the model's own claims about provenance are never
stored.

One schema per lens, built from the lens data (build_draft_schema): every
lens section is a required property, so the model cannot skip a section or
invent one. Like extraction/draft.py, the schema stays clear of Anthropic's
structured-output limits (at most 24 optional and 16 union-typed parameters
per request, no recursion): every property is required, nothing is
nullable, there are no unions and no defaults -- an empty string or an
empty list means "nothing to say". tests/test_note_lenses.py checks the
transformed schema of every lens.

Docstrings and field descriptions are sent to the model, so they are
written for it, in Spanish like the note itself. One caveat, checked in
tests/test_note_lenses.py: the Anthropic SDK's transform_schema (2.12)
drops a `description` that sits next to a `$ref`, i.e. on any field whose
type is another model -- here, each section property. So each section's
instruction is also given in the user message (render_lens_sections) and
does not depend on the schema reaching the model intact.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from typing import Any

from pydantic import BaseModel, Field, create_model

from percival.extraction.schema import BloodPressure, ClinicalExtraction, FactRef, Measurement
from percival.llm.prompts import register_prompt
from percival.notes.lenses import Lens


class DraftSection(BaseModel):
    """Una sección de la nota."""

    content: str = Field(
        description=(
            "Texto de la sección en español clínico, en prosa breve, sin Markdown, sin viñetas "
            "y sin repetir el encabezado. Contiene solo lo que expresan los hechos citados en "
            "`facts`. Cadena vacía cuando ningún hecho de la lista corresponde a esta sección."
        )
    )
    facts: list[str] = Field(
        description=(
            "Rutas de todos los hechos que este texto expresa, copiadas exactamente de la "
            "lista (por ejemplo «allergies[0].substance»). Lista vacía cuando `content` está "
            "vacío."
        )
    )


@cache
def _draft_schema(lens: Lens) -> type[BaseModel]:
    section_fields: dict[str, Any] = {
        section.key: (
            DraftSection,
            Field(description=f"{section.heading}: {section.instruction}"),
        )
        for section in lens.sections
    }
    sections_model: type[BaseModel] = create_model(
        f"NoteSections_{lens.key}",
        __doc__=f"Las secciones de la nota, todas obligatorias. {lens.instruction}",
        **section_fields,
    )
    draft_fields: dict[str, Any] = {
        "title": (
            str,
            Field(
                description=(
                    "Título breve de la nota (hasta 10 palabras) con el motivo de consulta o el "
                    "diagnóstico principal, basado en hechos de la lista. Sin punto final."
                )
            ),
        ),
        "title_facts": (
            list[str],
            Field(description="Rutas de los hechos en que se basa el título."),
        ),
        "sections": (sections_model, Field(description="Una entrada por sección del formato.")),
    }
    model: type[BaseModel] = create_model(
        f"NoteDraft_{lens.key}",
        __doc__=(
            "La nota clínica de una consulta, redactada solo a partir de los hechos clínicos "
            "listados."
        ),
        **draft_fields,
    )
    return model


def build_draft_schema(lens: Lens) -> type[BaseModel]:
    """The structured-output schema for one lens (built once per lens)."""
    return _draft_schema(lens)


@dataclass(frozen=True)
class ParsedSection:
    content: str
    facts: list[str]


@dataclass(frozen=True)
class ParsedNoteDraft:
    """A validated model reply, as plain data (the schema class is dynamic)."""

    title: str
    title_facts: list[str]
    sections: dict[str, ParsedSection]


def parse_draft(output: BaseModel, lens: Lens) -> ParsedNoteDraft:
    data = output.model_dump()
    raw_sections: Mapping[str, Any] = data.get("sections") or {}
    sections = {}
    for section in lens.sections:
        raw = raw_sections.get(section.key) or {}
        sections[section.key] = ParsedSection(
            content=str(raw.get("content") or ""), facts=[str(p) for p in raw.get("facts") or []]
        )
    return ParsedNoteDraft(
        title=str(data.get("title") or ""),
        title_facts=[str(p) for p in data.get("title_facts") or []],
        sections=sections,
    )


# --- what the model is shown -------------------------------------------------------


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else format(value, "g")


def fact_value_text(value: object) -> str:
    """A fact's value as one line of text (also what the number check in
    notes/assembly.py compares the note's numbers against)."""
    if isinstance(value, bool):
        return "sí" if value else "no"
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, BloodPressure):
        return f"{_number(value.systolic)}/{_number(value.diastolic)} {value.unit}"
    if isinstance(value, Measurement):
        return f"{_number(value.value)} {value.unit}".strip()
    if isinstance(value, int | float):
        return _number(value)
    if isinstance(value, BaseModel):
        return json.dumps(value.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    return str(value)


NEGATED_MARK = "[NEGADO: el paciente lo niega]"


def negated_paths(clinical: ClinicalExtraction) -> frozenset[str]:
    """Symptom facts whose symptom was explicitly denied. The negation is a
    qualifier on the symptom, not a fact of its own, so the rendering has to
    carry it -- a denied symptom shown without it would read as present."""
    return frozenset(
        f"symptoms[{i}].name" for i, symptom in enumerate(clinical.symptoms) if symptom.negated
    )


def render_facts(refs: Iterable[FactRef], *, negated: frozenset[str] = frozenset()) -> str:
    lines = []
    for ref in refs:
        line = f"{ref.path}: {fact_value_text(ref.fact.value)}"
        if ref.path in negated:
            line += f" {NEGATED_MARK}"
        lines.append(line)
    return "\n".join(lines)


def render_lens_sections(lens: Lens) -> str:
    return "\n".join(
        f"- {section.key} ({section.heading}): {section.instruction}" for section in lens.sections
    )


NOTE_PROMPT = register_prompt(
    "clinical.note",
    1,
    system="""\
Eres un asistente de documentación clínica. Redactas la nota clínica de una consulta \
médica en español (locale ${locale}), en el formato que se indica, para que el \
profesional la revise y la firme.

No recibes la transcripción de la consulta: recibes los hechos clínicos ya extraídos \
de ella, uno por línea, con la forma «ruta: valor». La ruta (por ejemplo \
plan.prescribed_medications[0].dose) identifica el hecho; cítala tal como aparece.

Reglas:
1. Escribe solo lo que los hechos de la lista sostienen. No agregues diagnósticos, \
dosis, valores, hallazgos, antecedentes ni recomendaciones que no estén en un hecho. \
No completes con valores normales o habituales ni con datos que "suelen" acompañar a \
otro. Si un dato no está en la lista, no lo menciones ni lo supongas.
2. En cada sección, `facts` enumera las rutas de todos los hechos que el texto de esa \
sección expresa, copiadas exactamente. Cada afirmación del texto debe provenir de un \
hecho citado en esa misma sección.
3. Si ningún hecho corresponde a una sección, deja `content` vacío ("") y `facts` \
vacío. Una sección vacía es correcta; una sección con contenido no sustentado no lo es.
4. Respeta las negaciones: un hecho marcado [NEGADO] se redacta como negado \
("niega fiebre"), nunca como presente.
5. Redacta en lenguaje clínico conciso y en tercera persona, como lo haría un médico \
en Chile. Puedes ordenar y unir los hechos en frases y usar terminología médica \
estándar cuando equivale exactamente a lo dicho, pero no cambies el sentido, la \
cantidad, la dosis, la vía, la frecuencia, la duración ni la lateralidad. Escribe los \
números en cifras.
6. Ubica cada hecho en la sección que le corresponde según las instrucciones de cada \
sección. No repitas el mismo hecho en varias secciones salvo que la sección lo pida.
7. El título resume en pocas palabras el motivo de consulta o el diagnóstico \
principal, a partir de hechos de la lista; cita esos hechos en `title_facts`.
8. Texto plano: sin Markdown, sin viñetas con símbolos y sin encabezados dentro del \
contenido (el sistema agrega el encabezado de cada sección).
""",
    user="""\
Formato: ${lens_name}
${lens_instruction}

Secciones (clave (encabezado): qué incluir):
${sections}

Hechos clínicos extraídos de la consulta:
${facts}

Redacta la nota.""",
    description=(
        "Clinical note (llm.notes): extraction facts + lens -> NoteDraft_<lens> "
        "(notes/draft.py)."
    ),
)
