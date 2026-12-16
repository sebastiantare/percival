"""Scripted answers for the fake LLM (llm/fake_provider.py) to the pipeline's
prompts -- SCRIPTED CONTENT, NOT MODEL OUTPUT.

When a role points at a catalog profile of provider "fake" (e.g.
PERCIVAL_MODEL_ROLES={"llm.extractor": "fake/scripted", "llm.notes":
"fake/scripted"}), llm/registry.py builds a FakeLLMProvider with these
scripts, so the extraction and note stages run end to end with no API key:

- clinical.extract: the synthetic consultation's extraction
  (fakes/consultation.py), each fact citing the segments of the transcript
  it is shown that contain the fact's quote. Run on any other transcript,
  almost nothing is found and the grounding check drops the rest.
- transcript.review: no passage to confirm, whatever the transcript.
- clinical.note: a mechanical note built from the fact lines the note stage
  renders ("path: value"): each fact goes to the lens section that takes
  its kind of fact, written as "Label: value; value." and citing exactly
  the facts it states. Works for every built-in lens and any extraction.
- templates.map_fields / templates.correct_fields: a keyword table from a
  field's description to fact paths ("alergia" -> allergies, "familiar" ->
  family_history, ...); a description naming a specific condition only
  takes facts that mention it, so "antecedentes familiares de diabetes" is
  not_mentioned on the synthetic consultation. Text (the facts' own words
  as one short sentence per item), lists of text, numbers and enums (by word
  overlap); anything else not_mentioned. A stand-in for plumbing, not a
  mapper.

Both read the rendered prompt variables (the "[n] text" segment lines of
extraction/jobs.py::render_segments, the "path: value" fact lines of
notes/draft.py::render_facts); if those formats change, these scripts
change with them (tests/test_fake_providers.py covers both).
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from percival.extraction.draft import EXTRACT_PROMPT
from percival.extraction.transcript_review import REVIEW_PROMPT
from percival.fakes.consultation import build_extraction_draft
from percival.llm.fake_provider import FakeCall, FakeOutput, ScriptEntry
from percival.notes.draft import NEGATED_MARK, NOTE_PROMPT
from percival.templates.mapper import CORRECT_PROMPT as TEMPLATE_CORRECT_PROMPT
from percival.templates.mapper import FIELD_LINE as TEMPLATE_FIELD_LINE
from percival.templates.mapper import MAP_PROMPT as TEMPLATE_MAP_PROMPT
from percival.text.folding import fold
from percival.text.spanish_numbers import numbers_in_text

_SEGMENT_LINE = re.compile(r"^\[(\d+)\]\s?(.*)$")
_ITEM = re.compile(r"^(.*?\[\d+\])")
_INDEX = re.compile(r"\[\d+\]")

# --- extraction ------------------------------------------------------------------


def _segments(rendered: str) -> list[tuple[int, str]]:
    found = []
    for line in rendered.splitlines():
        match = _SEGMENT_LINE.match(line.strip())
        if match:
            found.append((int(match.group(1)), fold(match.group(2))))
    return found


def scripted_extraction(call: FakeCall) -> FakeOutput:
    segments = _segments(str(call.variables.get("segments", "")))

    def cite(quote: str) -> list[int]:
        needle = fold(quote)
        return [number for number, text in segments if needle in text]

    return build_extraction_draft(cite)


def scripted_transcript_review(call: FakeCall) -> FakeOutput:
    """Answers transcript.review: the scripted consultation reads coherently,
    so there is nothing to confirm."""
    return {"issues": []}


# --- notes -------------------------------------------------------------------------

# Where a fact goes, by the start of its path. Kinds, not sections: each
# lens section below takes one or more kinds.
_KIND_BY_PREFIX: tuple[tuple[str, str], ...] = (
    ("chief_complaint", "motivo"),
    ("history_of_present_illness", "enfermedad_actual"),
    ("symptoms", "enfermedad_actual"),
    ("personal_pathological_history", "antecedentes"),
    ("family_history", "antecedentes"),
    ("current_medications", "antecedentes"),
    ("allergies", "antecedentes"),
    ("no_known_allergies", "antecedentes"),
    ("vital_signs", "examen"),
    ("physical_examination", "examen"),
    ("assessment", "diagnostico"),
    ("plan", "plan"),
    ("patient_education", "plan"),
)

# The kinds each section of the built-in lenses (notes/lenses.toml) takes.
# A fact goes to the section with the fewest kinds that takes it (so in the
# gastroenterology lens antecedentes win over anamnesis); sections not
# listed here stay empty and their facts show up as uncited.
_SECTION_KINDS: dict[str, frozenset[str]] = {
    "subjetivo": frozenset({"motivo", "enfermedad_actual", "antecedentes"}),
    "objetivo": frozenset({"examen"}),
    "analisis": frozenset({"diagnostico"}),
    "plan": frozenset({"plan"}),
    "motivo_consulta": frozenset({"motivo"}),
    "anamnesis": frozenset({"enfermedad_actual", "antecedentes"}),
    "antecedentes": frozenset({"antecedentes"}),
    "examen_fisico": frozenset({"examen"}),
    "impresion_diagnostica": frozenset({"diagnostico"}),
    "cirugia_antecedentes": frozenset({"antecedentes"}),
    "evolucion": frozenset({"motivo", "enfermedad_actual"}),
    "examen": frozenset({"examen"}),
    "evaluacion": frozenset({"diagnostico"}),
    "hipotesis": frozenset({"diagnostico"}),
    "manejo": frozenset({"plan"}),
}

_LABELS: dict[str, str] = {
    "chief_complaint": "Motivo de consulta",
    "history_of_present_illness": "Historia",
    "symptoms": "Síntomas",
    "personal_pathological_history": "Antecedentes mórbidos",
    "family_history": "Antecedentes familiares",
    "current_medications": "Medicamentos habituales",
    "allergies": "Alergias",
    "no_known_allergies": "Alergias",
    "vital_signs": "Signos vitales",
    "physical_examination": "Examen físico",
    "assessment": "Diagnóstico",
    "plan.prescribed_medications": "Indicaciones",
    "plan.tests_ordered": "Exámenes",
    "plan.non_pharmacological": "Medidas generales",
    "plan.follow_up": "Control",
    "patient_education": "Educación",
}


def _parse_facts(rendered: str) -> list[tuple[str, str]]:
    facts = []
    for line in rendered.splitlines():
        path, separator, value = line.partition(": ")
        if not separator:
            continue
        value = value.strip()
        if value.endswith(NEGATED_MARK):
            value = f"niega {value.removesuffix(NEGATED_MARK).strip()}"
        if path.strip() == "no_known_allergies":
            value = "sin alergias conocidas"
        facts.append((path.strip(), value))
    return facts


def _kind(path: str) -> str | None:
    top = path.split(".", 1)[0].split("[", 1)[0]
    return next((kind for prefix, kind in _KIND_BY_PREFIX if top == prefix), None)


def _label_key(path: str) -> str:
    bare = _INDEX.sub("", path)
    parts = bare.split(".")
    return ".".join(parts[:2]) if parts[0] == "plan" else parts[0]


def _item_key(path: str) -> str:
    match = _ITEM.match(path)
    return match.group(1) if match else path


def _section_keys(schema: type[BaseModel]) -> list[str]:
    field = schema.model_fields.get("sections")
    annotation = field.annotation if field is not None else None
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return list(annotation.model_fields)
    return []


def _section_for(kind: str, keys: Sequence[str]) -> str | None:
    candidates = [key for key in keys if kind in _SECTION_KINDS.get(key, frozenset())]
    if not candidates:
        return None
    return min(candidates, key=lambda key: len(_SECTION_KINDS[key]))


def _content(facts: Sequence[tuple[str, str]]) -> str:
    items: dict[str, list[str]] = {}
    labels: dict[str, list[str]] = {}
    for path, value in facts:
        item = _item_key(path)
        if item not in items:
            items[item] = []
            labels.setdefault(_label_key(path), []).append(item)
        items[item].append(value)
    sentences = []
    for label_key, item_keys in labels.items():
        label = _LABELS.get(label_key, label_key)
        rendered = "; ".join(", ".join(items[item]) for item in item_keys)
        sentences.append(f"{label}: {rendered}.")
    return " ".join(sentences)


def scripted_note(call: FakeCall) -> FakeOutput:
    keys = _section_keys(call.schema)
    facts = _parse_facts(str(call.variables.get("facts", "")))
    placed: dict[str, list[tuple[str, str]]] = {key: [] for key in keys}
    for path, value in facts:
        kind = _kind(path)
        section = _section_for(kind, keys) if kind is not None else None
        if section is not None:
            placed[section].append((path, value))

    title_fact = next(
        ((p, v) for p, v in facts if p.startswith("assessment[")),
        next(((p, v) for p, v in facts if p == "chief_complaint"), None),
    )
    return {
        "title": title_fact[1][:1].upper() + title_fact[1][1:] if title_fact else "",
        "title_facts": [title_fact[0]] if title_fact else [],
        "sections": {
            key: {
                "content": _content(placed[key]),
                "facts": [path for path, _ in placed[key]],
            }
            for key in keys
        },
    }


# --- template outputs -------------------------------------------------------------------

# A keyword table, not understanding: which fact paths a field's description
# points at. Checked in order; the first rule whose keyword appears in the
# folded description wins.
_TEMPLATE_TOPICS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("familiar",), ("family_history",)),
    (("alergi",), ("allergies", "no_known_allergies")),
    (("habitual", "cronic", "uso actual"), ("current_medications",)),
    (("presion",), ("vital_signs.blood_pressure",)),
    (("frecuencia cardiaca", "pulso"), ("vital_signs.heart_rate",)),
    (("temperatura",), ("vital_signs.temperature",)),
    (("saturacion",), ("vital_signs.oxygen_saturation",)),
    (("examen fisico", "hallazgo", "exploracion"), ("physical_examination",)),
    (("diagnostic", "hipotesis", "impresion"), ("assessment",)),
    (("medicamento", "farmaco", "receta", "prescri"), ("plan.prescribed_medications",)),
    (("examen", "laboratorio", "imagen"), ("plan.tests_ordered",)),
    (("control", "seguimiento"), ("plan.follow_up",)),
    (("anamnesis", "evolucion", "cuadro", "enfermedad actual"), (
        "history_of_present_illness",
        "symptoms",
    )),
    (("sintoma",), ("symptoms",)),
    (("motivo",), ("chief_complaint",)),
    (("antecedente", "morbid"), ("personal_pathological_history",)),
    (("educacion", "alarma", "advertencia"), ("patient_education",)),
    (("indicacion", "medida", "recomendacion"), ("plan.non_pharmacological",)),
)
# A description naming one of these asks for exactly that: facts that do not
# mention it do not fill the field ("antecedentes familiares de diabetes").
_SPECIFIC_TERMS = (
    "diabetes",
    "hipertension",
    "asma",
    "cancer",
    "epilepsia",
    "tabaco",
    "alcohol",
    "embarazo",
    "cirugia",
)


def _template_fields(rendered: str) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for line in rendered.splitlines():
        if line.startswith(TEMPLATE_FIELD_LINE):
            fields.append({"path": line[len(TEMPLATE_FIELD_LINE) :].strip(), "schema": {}})
        elif fields and line.strip().startswith("qué debe contener:"):
            fields[-1]["description"] = line.split(":", 1)[1].strip()
        elif fields and line.strip().startswith("tipo (JSON Schema):"):
            fields[-1]["schema"] = json.loads(line.split(":", 1)[1].strip())
    return fields


def _topic_prefixes(description: str) -> tuple[str, ...]:
    folded = fold(description)
    for keywords, prefixes in _TEMPLATE_TOPICS:
        if any(keyword in folded for keyword in keywords):
            return prefixes
    return ()


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(f"{prefix}.") or path.startswith(f"{prefix}[")


def _enum_choice(options: Sequence[Any], texts: Sequence[str]) -> Any:
    words = set()
    for text in texts:
        words.update(fold(text).replace(",", " ").split())
        words.update(str(int(n)) for n in numbers_in_text(fold(text)))
    best = [
        option
        for option in options
        if isinstance(option, str)
        and all(token in words for token in fold(option).replace("-", "_").split("_") if token)
    ]
    return best[0] if len(best) == 1 else None


# Qualifiers that read as part of the phrase they follow ("náuseas en las
# mañanas", "omeprazol 20 mg una vez al día") rather than as a list item.
_RUN_ON_QUALIFIERS = frozenset({"onset", "dose", "route", "frequency", "duration"})


def _item_phrase(values: Sequence[tuple[str, str]]) -> str:
    phrase = ""
    for path, value in values:
        if not phrase:
            phrase = value
        elif path.rsplit(".", 1)[-1] in _RUN_ON_QUALIFIERS:
            phrase = f"{phrase} {value}"
        else:
            phrase = f"{phrase}, {value}"
    return phrase


def _prose(found: Sequence[tuple[str, str]]) -> str:
    """A text field filled from several facts, as brief prose: one sentence
    per extraction item (a symptom with its onset, a medication with its
    dose), leaving out an item whose every value an earlier sentence already
    states. Only the facts' own words, rearranged -- nothing is added. One
    item comes back as its phrase, unchanged."""
    items: dict[str, list[tuple[str, str]]] = {}
    for path, value in found:
        items.setdefault(_item_key(path), []).append((path, value))
    phrases: list[str] = []
    said = ""
    for values in items.values():
        if said and all(fold(value) in said for _, value in values):
            continue
        phrase = _item_phrase(values)
        said = f"{said} {fold(phrase)}"
        phrases.append(phrase)
    if len(phrases) == 1:
        return phrases[0]
    sentences = [p[:1].upper() + p[1:] for p in phrases]
    return " ".join(s if s.endswith(".") else f"{s}." for s in sentences)


def _template_answer(field: dict[str, Any], facts: Sequence[tuple[str, str]]) -> dict[str, Any]:
    empty = {"field_path": field["path"], "value_json": "", "cited_fact_paths": []}
    description = str(field.get("description", ""))
    schema = field.get("schema") or {}
    prefixes = _topic_prefixes(description)
    found = [(p, v) for p, v in facts if any(_under(p, prefix) for prefix in prefixes)]
    folded = fold(description)
    specific = [term for term in _SPECIFIC_TERMS if term in folded]
    if specific:
        found = [(p, v) for p, v in found if any(term in fold(v) for term in specific)]
    if any(word in folded for word in ("otros", "secundari", "distint")):
        found = found[1:]
    elif "principal" in folded:
        found = found[:1]
    if not found:
        return {**empty, "status": "not_mentioned"}
    paths = [p for p, _ in found]
    texts = [v for _, v in found]
    kind = schema.get("type")
    kind = next((t for t in kind if t != "null"), None) if isinstance(kind, list) else kind
    value: Any
    if "enum" in schema:
        value = _enum_choice([o for o in schema["enum"] if o is not None], texts)
        if value is None:
            return {**empty, "status": "ambiguous"}
    elif kind == "array" and (schema.get("items") or {}).get("type") == "string":
        value = texts
    elif kind == "string":
        value = _prose(found)
    elif kind in ("integer", "number"):
        numbers = [n for text in texts for n in numbers_in_text(fold(text))]
        if not numbers:
            return {**empty, "status": "not_mentioned"}
        value = int(numbers[0]) if kind == "integer" else numbers[0]
    else:
        return {**empty, "status": "not_mentioned"}
    return {
        "field_path": field["path"],
        "status": "filled",
        "value_json": json.dumps(value, ensure_ascii=False),
        "cited_fact_paths": paths,
    }


def scripted_template_mapping(call: FakeCall) -> FakeOutput:
    """Answers templates.map_fields / templates.correct_fields from the field
    descriptions and the "path: value" fact lines, by keywords."""
    facts = _parse_facts(str(call.variables.get("facts", "")))
    fields = _template_fields(str(call.variables.get("fields", "")))
    return {"fields": [_template_answer(field, facts) for field in fields]}


def scripted_consultation_scripts() -> Mapping[str, ScriptEntry | Sequence[ScriptEntry]]:
    """The scripts llm/registry.py gives a FakeLLMProvider built from a
    catalog profile."""
    scripts: dict[str, Any] = {
        EXTRACT_PROMPT.name: scripted_extraction,
        REVIEW_PROMPT.name: scripted_transcript_review,
        NOTE_PROMPT.name: scripted_note,
        TEMPLATE_MAP_PROMPT.name: scripted_template_mapping,
        TEMPLATE_CORRECT_PROMPT.name: scripted_template_mapping,
    }
    return scripts
