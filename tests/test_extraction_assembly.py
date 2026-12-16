"""Model-facing schema and prompt (extraction/draft.py) and draft -> canonical
assembly (extraction/assembly.py): citations to ULIDs, grounding drops,
quality flags, medication normalization, summary numbers. Pure: no LLM, no
database. specs/clinical-extraction."""

import json
from typing import Any

import pytest
from anthropic import transform_schema

from percival.aimodels import resolve_llm
from percival.extraction.assembly import (
    DROP_EXTRA_VALUE,
    DROP_INVALID_CITATION,
    assemble_extraction,
)
from percival.extraction.draft import EXTRACT_PROMPT, ExtractionDraft
from percival.extraction.grounding import (
    DROP_NO_LEXICAL_SUPPORT,
    DROP_NO_VALID_CITATION,
    CitedSegment,
)
from percival.extraction.normalization import normalize_medication
from percival.extraction.schema import ClinicalExtraction, iter_facts
from percival.llm.anthropic_provider import AnthropicLLMProvider, build_request
from percival.llm.prompts import get_prompt, render_prompt
from percival.locale.packs import load_locale_pack
from tests.extraction_fakes import (
    allergy,
    blood_pressure,
    draft,
    fact,
    measurement,
    medication,
    statement,
    symptom,
)
from tests.llm_fakes import (
    SAMPLING_KEYS,
    FakeAnthropicClient,
    anthropic_message,
    beta_message,
)

ES_CL = load_locale_pack("es-CL").pack


def _segments(*texts: str, low: frozenset[int] = frozenset()) -> list[CitedSegment]:
    return [
        CitedSegment(id=f"01SEG{i:021d}", index=i, text=t, low_confidence=i in low)
        for i, t in enumerate(texts)
    ]


def _assemble(raw: dict[str, Any], segments: list[CitedSegment], threshold: float = 0.7) -> Any:
    return assemble_extraction(
        ExtractionDraft.model_validate(raw),
        segments,
        review_threshold=threshold,
        locale_pack=ES_CL,
    )


# --- model-facing schema -------------------------------------------------------


def _walk_schema(node: Any, visit: Any) -> None:
    if isinstance(node, dict):
        visit(node)
        for value in node.values():
            _walk_schema(value, visit)
    elif isinstance(node, list):
        for value in node:
            _walk_schema(value, visit)


def test_draft_schema_fits_anthropic_structured_output_limits() -> None:
    """Anthropic structured outputs: <= 24 optional and <= 16 union-typed
    parameters per request, additionalProperties false on every object, no
    recursion. This schema uses none of the budget."""
    schema = transform_schema(ExtractionDraft)
    optional: list[str] = []
    unions: list[str] = []
    objects: list[dict[str, Any]] = []

    def visit(node: dict[str, Any]) -> None:
        if node.get("type") == "object":
            objects.append(node)
            required = set(node.get("required", []))
            for name, prop in node.get("properties", {}).items():
                if name not in required:
                    optional.append(name)
                if "anyOf" in prop or isinstance(prop.get("type"), list):
                    unions.append(name)

    _walk_schema(schema, visit)
    assert optional == []
    assert unions == []
    assert objects and all(o["additionalProperties"] is False for o in objects)

    # No recursion: the $ref graph between definitions is acyclic.
    defs = schema["$defs"]

    def refs(node: Any) -> set[str]:
        found: set[str] = set()
        _walk_schema(
            node, lambda n: found.add(n["$ref"].rsplit("/", 1)[-1]) if "$ref" in n else None
        )
        return found

    def visit_def(name: str, trail: tuple[str, ...]) -> None:
        assert name not in trail, f"recursive schema: {' -> '.join((*trail, name))}"
        for child in refs(defs[name]):
            visit_def(child, (*trail, name))

    for name in defs:
        visit_def(name, ())


async def test_extraction_request_through_the_anthropic_adapter() -> None:
    """No network: the real adapter with a stand-in client. The extractor
    role's request carries the schema as native structured output, no
    sampling parameters, and the reply parses into ExtractionDraft."""
    profile = resolve_llm("llm.extractor")
    reply = json.dumps(draft(chief_complaint=[fact("dolor de cabeza", 0)]))
    client = FakeAnthropicClient(
        anthropic_message(text=reply, model=profile.model),
        beta_items=(beta_message(text=reply, model=profile.model),),
    )
    provider = AnthropicLLMProvider(profile=profile, client=client)  # type: ignore[arg-type]

    result = await provider.complete_structured(
        prompt=EXTRACT_PROMPT,
        variables={"locale": "es-CL", "segments": "[0] me duele la cabeza"},
        schema=ExtractionDraft,
    )

    assert result.output.chief_complaint[0].text == "dolor de cabeza"
    create = client.beta_create if profile.refusal_fallback == "default" else client.create
    body = create.call_args.kwargs
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["output_config"]["format"]["schema"]["title"] == "ExtractionDraft"
    # Top level only: the schema itself has a vital sign called "temperature".
    assert not (set(body) & SAMPLING_KEYS) and "extra_body" not in body
    assert "[0] me duele la cabeza" in body["messages"][0]["content"]


def _descriptions(node: Any) -> list[str]:
    found: list[str] = []
    _walk_schema(
        node,
        lambda n: found.append(" ".join(n["description"].split()))
        if isinstance(n.get("description"), str)
        else None,
    )
    return found


def _sent_to_extractor() -> str:
    """Every piece of text the extractor model receives in a real request
    built by the Anthropic adapter: the schema's descriptions after the
    SDK's transform_schema, the system prompt and the user message --
    whitespace-normalized."""
    profile = resolve_llm("llm.extractor")
    rendered = render_prompt(EXTRACT_PROMPT, {"locale": "es-CL", "segments": "[0] hola"})
    body = build_request(profile, rendered, ExtractionDraft)
    schema = body["output_config"]["format"]["schema"]
    parts = [*_descriptions(schema), body["system"], body["messages"][0]["content"]]
    return " ".join(" ".join(parts).split())


def test_no_schema_description_is_dropped_by_the_sdk_transform() -> None:
    """transform_schema drops a description that sits next to a $ref (a
    field whose type is another model) -- found 2026-11-23: version 1 lost
    the guidance on diagnoses, vital signs, plan, and the names of
    symptoms, medications, allergies and family history. Every description
    pydantic emits must survive into what is sent."""
    raw = ExtractionDraft.model_json_schema()
    beside_ref: list[dict[str, Any]] = []
    _walk_schema(
        raw, lambda n: beside_ref.append(n) if "$ref" in n and "description" in n else None
    )
    assert beside_ref == []
    assert set(_descriptions(raw)) <= set(_descriptions(transform_schema(ExtractionDraft)))


@pytest.mark.parametrize(
    "instruction",
    [
        # Diagnosis qualifiers: on the definition and in the prompt.
        "including qualifiers such as 'sospecha de'",
        'including qualifiers such as "sospecha de"',
        # Vital signs: only measured and said aloud, never normal values.
        "Never fill in typical or normal values",
        "only vital signs measured during this consultation and said aloud",
        # Plan: today's indications only.
        "what the professional indicates today",
        "only what the professional indicates today",
        # Names of nested facts.
        "the medication name exactly as said (brand or generic)",
        "the symptom, e.g. 'dolor de guata', 'fiebre'",
        "what the patient is allergic to",
        "`condition`: the condition",
        # Field-level rules that already survived (lists keep descriptions).
        "Never translated, never replaced by technical synonyms",
        "never fill in a usual dose",
    ],
)
def test_key_instructions_reach_the_extractor(instruction: str) -> None:
    assert instruction in _sent_to_extractor()


def test_extract_prompt_is_registered_and_renders() -> None:
    template = get_prompt(EXTRACT_PROMPT)
    assert (EXTRACT_PROMPT.name, EXTRACT_PROMPT.version) == ("clinical.extract", 2)
    assert template.variables == {"locale", "segments"}
    rendered = render_prompt(EXTRACT_PROMPT, {"locale": "es-CL", "segments": "[0] hola"})
    assert "es-CL" in rendered.system
    assert "[0] hola" in rendered.user
    system = rendered.system.lower()
    for instruction in (
        "never infer",
        "cite every fact",
        "ignore small talk",
        "regardless of when it was said",
        "uncertain",
        "personal_pathological_history",
        "sospecha de",
        "never typical or normal values",
        "indicates today",
    ):
        assert instruction in system


# --- spec scenarios at the assembly level ------------------------------------


def test_structured_vitals() -> None:
    segments = _segments("tu presión es 117/82 y frecuencia cardíaca de 63 latidos por minuto")
    result = _assemble(
        draft(
            vital_signs={
                "blood_pressure": [blood_pressure(117, 82, 0)],
                "heart_rate": [measurement(63, "latidos por minuto", 0)],
            }
        ),
        segments,
    )
    vitals = result.extraction.vital_signs
    assert vitals.blood_pressure[0].value.model_dump() == {
        "systolic": 117,
        "diastolic": 82,
        "unit": "mmHg",
    }
    assert vitals.heart_rate[0].value.model_dump() == {"value": 63, "unit": "bpm"}
    assert vitals.heart_rate[0].spans == [segments[0].id]
    assert vitals.heart_rate[0].flags == []
    payload = result.extraction.to_payload()["vital_signs"]
    assert payload["blood_pressure"][0]["value"] == {
        "systolic": 117,
        "diastolic": 82,
        "unit": "mmHg",
    }
    assert payload["heart_rate"][0]["value"] == {"value": 63, "unit": "bpm"}


@pytest.mark.parametrize(
    ("vital", "value", "unit", "expected"),
    [
        ("heart_rate", 63, "", "bpm"),
        ("temperature", 36.8, "grados", "°C"),
        ("oxygen_saturation", 98, "", "%"),
        ("height", 1.7, "", "m"),
        ("height", 170, "", "cm"),
        ("weight", 70, "kilos", "kg"),
    ],
)
def test_vital_units(vital: str, value: float, unit: str, expected: str) -> None:
    segments = _segments(f"el valor es {value}")
    result = _assemble(draft(vital_signs={vital: [measurement(value, unit, 0)]}), segments)
    assert getattr(result.extraction.vital_signs, vital)[0].value.unit == expected


def test_unstated_dose_stays_absent() -> None:
    segments = _segments("tomo levotiroxina pero no me acuerdo de la dosis")
    result = _assemble(draft(current_medications=[medication(fact("levotiroxina", 0))]), segments)
    med = result.extraction.current_medications[0]
    assert med.name.value == "levotiroxina"
    assert med.dose is None
    stored = result.extraction.to_payload()["current_medications"][0]
    assert "dose" not in stored
    assert "frequency" not in stored


# --- flags --------------------------------------------------------------------


def test_clean_fact_has_no_flags() -> None:
    segments = _segments("soy alérgica a la penicilina")
    result = _assemble(draft(allergies=[allergy(fact("penicilina", 0))]), segments)
    assert result.extraction.allergies[0].substance.flags == []
    assert result.needs_review_count == 0


def test_low_confidence_segment_flags_needs_review() -> None:
    segments = _segments("tomo losartán", low=frozenset({0}))
    result = _assemble(draft(current_medications=[medication(fact("losartán", 0))]), segments)
    assert result.extraction.current_medications[0].name.flags == [
        "needs_review",
        "low_asr_confidence",
    ]


def test_low_extraction_confidence_flags_needs_review() -> None:
    segments = _segments("tomo losartán")
    result = _assemble(
        draft(current_medications=[medication(fact("losartán", 0, confidence=0.4))]),
        segments,
        threshold=0.7,
    )
    assert result.extraction.current_medications[0].name.flags == [
        "needs_review",
        "low_extraction_confidence",
    ]


def test_model_uncertain_and_weak_grounding_flags() -> None:
    segments = _segments("me duele la guata, abajo a la derecha")
    result = _assemble(
        draft(
            symptoms=[symptom(fact("dolor abdominal en fosa iliaca derecha", 0, uncertain=True))]
        ),
        segments,
    )
    assert result.extraction.symptoms[0].name.flags == [
        "needs_review",
        "uncertain",
        "weak_grounding",
    ]


def test_vital_not_found_in_cited_segment_is_kept_for_review() -> None:
    segments = _segments("la presión está bien")
    result = _assemble(
        draft(vital_signs={"blood_pressure": [blood_pressure(120, 80, 0)]}), segments
    )
    bp = result.extraction.vital_signs.blood_pressure[0]
    assert bp.flags == ["needs_review", "weak_grounding"]


def test_confidence_is_clamped() -> None:
    segments = _segments("tos seca", "fiebre")
    result = _assemble(
        draft(
            symptoms=[
                symptom(fact("tos seca", 0, confidence=1.7)),
                symptom(fact("fiebre", 1, confidence=-0.2)),
            ]
        ),
        segments,
    )
    assert [s.name.confidence for s in result.extraction.symptoms] == [1.0, 0.0]


# --- drops --------------------------------------------------------------------


def test_fabricated_citation_is_dropped_and_recorded_without_value() -> None:
    segments = _segments("buenos días", "soy alérgica a la penicilina")
    result = _assemble(
        draft(allergies=[allergy(fact("penicilina", 1)), allergy(fact("sulfas", 57))]),
        segments,
    )
    assert [a.substance.value for a in result.extraction.allergies] == ["penicilina"]
    records = [d.to_json() for d in result.dropped]
    assert {"path": "allergies[1].substance", "reason": DROP_INVALID_CITATION} in records
    assert {"path": "allergies[1].substance", "reason": DROP_NO_VALID_CITATION} in records
    assert "sulfas" not in str(records)


def test_unsupported_fact_is_dropped() -> None:
    segments = _segments("¿cómo estuvo el cumpleaños?", "bien, gracias")
    result = _assemble(
        draft(personal_pathological_history=[fact("diabetes mellitus tipo 2", 0)]), segments
    )
    assert result.extraction.personal_pathological_history == []
    assert [d.to_json() for d in result.dropped] == [
        {"path": "personal_pathological_history[0]", "reason": DROP_NO_LEXICAL_SUPPORT}
    ]
    assert result.overall_confidence == 0.0


def test_medication_without_a_supported_name_is_removed_entirely() -> None:
    segments = _segments("hablemos del clima", "50 mg cada noche")
    result = _assemble(
        draft(current_medications=[medication(fact("atorvastatina", 0), dose=fact("50 mg", 1))]),
        segments,
    )
    assert result.extraction.current_medications == []
    assert [d.path for d in result.dropped] == ["current_medications[0].name"]


def test_second_entry_in_single_slot_is_dropped() -> None:
    segments = _segments("vengo por dolor de cabeza", "y también por la tos")
    result = _assemble(
        draft(chief_complaint=[fact("dolor de cabeza", 0), fact("tos", 1)]), segments
    )
    assert result.extraction.chief_complaint is not None
    assert result.extraction.chief_complaint.value == "dolor de cabeza"
    assert [d.to_json() for d in result.dropped] == [
        {"path": "chief_complaint[1]", "reason": DROP_EXTRA_VALUE}
    ]


def test_empty_text_is_dropped() -> None:
    segments = _segments("algo")
    result = _assemble(draft(patient_education=[fact("   ", 0)]), segments)
    assert result.extraction.patient_education == []
    assert result.dropped[0].reason == "empty_value"


# --- allergies statement ---------------------------------------------------------


def test_no_known_allergies_statement() -> None:
    segments = _segments("no, no tengo ninguna alergia")
    result = _assemble(draft(no_known_allergies=[statement(0)]), segments)
    fact_ = result.extraction.no_known_allergies
    assert fact_ is not None and fact_.value is True and fact_.flags == []


def test_no_known_allergies_contradicting_listed_allergy_is_flagged() -> None:
    segments = _segments("no tengo alergias", "ah, bueno, a la penicilina sí")
    result = _assemble(
        draft(no_known_allergies=[statement(0)], allergies=[allergy(fact("penicilina", 1))]),
        segments,
    )
    fact_ = result.extraction.no_known_allergies
    assert fact_ is not None
    assert fact_.flags[:2] == ["needs_review", "uncertain"]


# --- normalization ----------------------------------------------------------------


def test_brand_name_is_annotated_with_generic() -> None:
    norm = normalize_medication("LOSÉC 20 mg", ES_CL)
    assert norm is not None
    assert (norm.generic_name, norm.matched_term, norm.match_type, norm.source) == (
        "omeprazol",
        "Losec",
        "brand",
        "locale_pack:es-CL",
    )


def test_multiword_brand_and_generic_matches() -> None:
    brand = normalize_medication("aspirina cardio 100", ES_CL)
    assert brand is not None and brand.generic_name == "acido acetilsalicilico"
    generic = normalize_medication("metformina 850", ES_CL)
    assert generic is not None and (generic.generic_name, generic.match_type) == (
        "metformina",
        "generic",
    )
    assert normalize_medication("medicamento inventado", ES_CL) is None
    # Whole words only: "Yal" is a brand, "Yale" is not.
    assert normalize_medication("Yale", ES_CL) is None


def test_assembly_attaches_normalization_without_replacing_the_name() -> None:
    segments = _segments("le voy a dar Glafornil de 850")
    result = _assemble(
        draft(plan={"prescribed_medications": [medication(fact("Glafornil", 0))]}), segments
    )
    med = result.extraction.plan.prescribed_medications[0]
    assert med.name.value == "Glafornil"
    assert med.normalization is not None and med.normalization.generic_name == "metformina"


def test_cie10_seam_leaves_code_candidates_empty() -> None:
    segments = _segments("esto es un reflujo gastroesofágico")
    result = _assemble(
        draft(assessment=[{"description": fact("reflujo gastroesofágico", 0)}]), segments
    )
    assert result.extraction.assessment[0].code_candidates == []


# --- summary and walking ------------------------------------------------------------


def test_summary_counts_and_overall_confidence() -> None:
    segments = _segments("tos seca hace tres días", "fiebre", "cumpleaños de la nieta")
    result = _assemble(
        draft(
            symptoms=[
                symptom(fact("tos seca", 0, confidence=0.9), onset=fact("hace 3 días", 0)),
                symptom(fact("fiebre", 1, confidence=0.5)),
            ],
            personal_pathological_history=[fact("asma bronquial", 2)],  # dropped
        ),
        segments,
    )
    assert result.fact_count == 3
    assert result.needs_review_count == 1  # fiebre: low extraction confidence
    # mean(0.9, 0.9, 0.5) scaled by 3 kept of 4 claimed
    assert result.overall_confidence == pytest.approx((2.3 / 3) * 0.75, abs=1e-4)


def test_iter_facts_walks_every_fact_with_paths() -> None:
    segments = _segments("tomo losartán 50 mg en la mañana", "presión 130/85")
    result = _assemble(
        draft(
            current_medications=[
                medication(
                    fact("losartán", 0), dose=fact("50 mg", 0), frequency=fact("en la mañana", 0)
                )
            ],
            vital_signs={"blood_pressure": [blood_pressure(130, 85, 1)]},
        ),
        segments,
    )
    paths = {ref.path: ref.spans for ref in iter_facts(result.extraction)}
    assert paths == {
        "vital_signs.blood_pressure[0]": [segments[1].id],
        "current_medications[0].name": [segments[0].id],
        "current_medications[0].dose": [segments[0].id],
        "current_medications[0].frequency": [segments[0].id],
    }


def test_empty_extraction_round_trips() -> None:
    empty = ClinicalExtraction()
    assert list(iter_facts(empty)) == []
    assert ClinicalExtraction.model_validate(empty.to_payload()) == empty
