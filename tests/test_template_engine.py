"""The mapping engine (templates/engine.py) and the model-facing mapper
(templates/mapper.py) -- specs/output-templates: Template-mapped output
generation, Explicit unmapped-field reporting ("MUST NOT fabricate"),
Per-field provenance; design.md D8. Runs on the bundled synthetic
consultation (fakes/sample_session.py) with the fake LLM: no database."""

from datetime import UTC, datetime
from typing import Any

import pytest
from anthropic import transform_schema
from jsonschema import Draft202012Validator

from percival.extraction.schema import ClinicalExtraction, iter_facts
from percival.fakes.sample_session import sample_session
from percival.llm.base import LLMRefusalError
from percival.llm.fake_provider import FakeCall, FakeLLMProvider, FakeRefusal
from percival.llm.prompts import get_prompt
from percival.templates.engine import (
    MAX_FIELDS_PER_CALL,
    MappingInput,
    MappingOutcome,
    NoteInput,
    NoteSectionInput,
    TemplateMeta,
    TemplateUnfillableError,
    map_template,
)
from percival.templates.mapper import CORRECT_PROMPT, MAP_PROMPT, FieldAnswers
from percival.templates.schema import FieldCitation
from percival.templates.spec import parse_template_schema
from tests.templates_fakes import (
    CORRECT_PROMPT_NAME,
    MAP_PROMPT_NAME,
    answer,
    answers,
    onboarding_answers,
    onboarding_schema,
)

SAMPLE = sample_session()
FACTS = {ref.path: ref for ref in iter_facts(SAMPLE.extraction)}


def _meta(**overrides: Any) -> TemplateMeta:
    values: dict[str, Any] = {
        "name": "informe-consulta-ambulatoria",
        "version": 1,
        "locale": "es-CL",
        "description": "Informe de atención ambulatoria.",
    }
    values.update(overrides)
    return TemplateMeta(**values)


async def _map(
    schema: dict[str, Any],
    fake: FakeLLMProvider | None,
    *,
    clinical: ClinicalExtraction | None = None,
    note: NoteInput | None = None,
    best_effort: bool = False,
    **meta: Any,
) -> MappingOutcome:
    return await map_template(
        parse_template_schema(schema),
        _meta(**meta),
        MappingInput(
            clinical=clinical if clinical is not None else SAMPLE.extraction,
            consultation_time=SAMPLE.consultation_time,
            note=note,
        ),
        llm=fake,
        best_effort=best_effort,
    )


def _unmapped(outcome: MappingOutcome) -> dict[str, tuple[str, str | None]]:
    return {u.path: (u.reason, u.detail) for u in outcome.unmapped}


def _provenance(outcome: MappingOutcome) -> dict[str, Any]:
    return {p.path: p for p in outcome.provenance}


def _text(description: str = "d", **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **extra}


def _object(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
    }
    if required is not None:
        schema["required"] = required
    return schema


# --- the onboarding template end to end ---------------------------------------------------


async def test_onboarding_template_fills_the_client_format_and_reports_the_rest() -> None:
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, onboarding_answers())
    schema = onboarding_schema()

    outcome = await _map(schema, fake)

    document = outcome.document
    Draft202012Validator(schema).validate(document)  # conforms to the client's schema
    assert document["fecha_atencion"] == "02-03-2026"  # 14:30 UTC = 11:30 in Santiago
    assert document["motivo_consulta"] == "dolor de guata"
    assert document["alergias"] == ["penicilina"]
    assert document["examen_fisico"]["presion_arterial"] == "128/82 mmHg"
    assert document["examen_fisico"]["frecuencia_cardiaca"] == 76
    assert document["diagnostico"]["principal"] == "Gastritis aguda"
    assert document["indicaciones"] == [
        {
            "medicamento": "omeprazol",
            "dosis": "20 mg",
            "frecuencia": "una vez al día",
            "duracion": "por cuatro semanas",
        }
    ]
    assert document["examenes_solicitados"] == ["test de aire espirado para Helicobacter pylori"]
    assert document["proximo_control"] == "1_mes"
    # Never touched in the consultation: empty (null: nullable) and reported.
    assert document["antecedentes_familiares_diabetes"] is None
    # The only supporting fact is flagged needs_review: emptied, reported.
    assert document["diagnostico"]["otros"] == []
    assert _unmapped(outcome) == {
        "antecedentes_familiares_diabetes": ("not_mentioned", None),
        "diagnostico.otros": ("low_confidence", None),
    }
    # One mapper call for the six unbound fields, none for the bound ones.
    assert len(fake.calls) == 1 and outcome.model_status == "used"


async def test_provenance_of_each_field_is_the_union_of_its_cited_facts_spans() -> None:
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, onboarding_answers())

    provenance = _provenance(await _map(onboarding_schema(), fake))

    allergies = provenance["alergias"]
    assert allergies.source == "binding" and allergies.binding == "allergies[].substance"
    assert [c.path for c in allergies.cited_facts] == ["allergies[0].substance"]
    assert allergies.spans == FACTS["allergies[0].substance"].spans
    anamnesis = provenance["anamnesis"]
    assert anamnesis.source == "model"
    # "symptoms[2]" (an item) stands for every fact under it.
    assert [c.path for c in anamnesis.cited_facts] == [
        "history_of_present_illness[0]",
        "symptoms[1].name",
        "symptoms[2].name",
        "symptoms[2].onset",
    ]
    expected: list[str] = []
    for citation in anamnesis.cited_facts:
        expected.extend(s for s in FACTS[citation.path].spans if s not in expected)
    assert anamnesis.spans == expected
    # Symptoms from the mumbled segment are flagged: the field is to review.
    assert anamnesis.needs_review and anamnesis.review_reasons == ["fact_needs_review"]
    assert provenance["fecha_atencion"].source == "session"
    assert provenance["fecha_atencion"].cited_facts == []
    assert provenance["indicaciones[0].dosis"].cited_facts[0].path == (
        "plan.prescribed_medications[0].dose"
    )
    assert "antecedentes_familiares_diabetes" not in provenance


# --- bound fields never call the model ---------------------------------------------------


async def test_fully_bound_template_makes_no_model_call() -> None:
    schema = onboarding_schema()
    for path in ("anamnesis", "antecedentes_familiares_diabetes", "proximo_control"):
        del schema["properties"][path]
        schema["required"].remove(path)
    del schema["properties"]["diagnostico"]
    schema["required"].remove("diagnostico")
    schema["properties"]["examen_fisico"]["properties"]["hallazgos"]["x-percival-source"] = (
        "physical_examination"
    )
    fake = FakeLLMProvider()  # nothing scripted: any call would raise

    outcome = await _map(schema, fake)

    assert fake.calls == []
    assert outcome.model_status == "not_needed" and outcome.llm_results == []
    assert outcome.document["examen_fisico"]["hallazgos"] == (
        "abdomen blando, con dolor a la palpación en el epigastrio; "
        "sin signos de irritación peritoneal"
    )


async def test_only_unbound_fields_reach_the_mapper_which_sees_facts_not_the_transcript() -> None:
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, onboarding_answers())

    await _map(onboarding_schema(), fake)

    (call,) = fake.calls_for(MAP_PROMPT_NAME)
    asked = [
        line[len("- campo: ") :] for line in call.user.splitlines() if line.startswith("- campo: ")
    ]
    assert asked == [
        "anamnesis",
        "antecedentes_familiares_diabetes",
        "proximo_control",
        "examen_fisico.hallazgos",
        "diagnostico.principal",
        "diagnostico.otros",
    ]
    assert "Antecedentes familiares de diabetes mellitus" in call.user  # the description
    assert "allergies[0].substance: penicilina" in call.user  # facts with their paths
    assert "symptoms[1].name: fiebre [NEGADO: el paciente lo niega]" in call.user
    # Never the raw transcript: a greeting carries no fact and never appears.
    assert "Buenos días" not in call.user + call.system
    assert "tome asiento" not in call.user


async def test_mapper_calls_are_grouped_by_section_with_a_cap() -> None:
    properties = {f"campo_{i:02d}": _text(f"Dato {i}.") for i in range(MAX_FIELDS_PER_CALL + 3)}
    seen: list[list[str]] = []

    def reply(call: FakeCall) -> dict[str, Any]:
        paths = [
            line[len("- campo: ") :]
            for line in call.user.splitlines()
            if line.startswith("- campo: ")
        ]
        seen.append(paths)
        return answers(*(answer(p, status="not_mentioned") for p in paths))

    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, reply)
    outcome = await _map(_object(properties), fake)

    assert [len(group) for group in seen] == [MAX_FIELDS_PER_CALL, 3]
    assert len(outcome.unmapped) == MAX_FIELDS_PER_CALL + 3


# --- no fabrication -----------------------------------------------------------------------


async def test_a_value_citing_only_invented_fact_paths_is_emptied() -> None:
    invented = answers(
        answer("diagnostico.principal", "Úlcera duodenal", "assessment[7].description"),
    )
    schema = _object(
        {"diagnostico": _object({"principal": _text("Diagnóstico principal.")}, ["principal"])},
        ["diagnostico"],
    )
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, invented).script(CORRECT_PROMPT_NAME, invented)

    outcome = await _map(schema, fake)

    assert outcome.document == {"diagnostico": {"principal": ""}}
    assert _unmapped(outcome) == {"diagnostico.principal": ("invalid", "no_valid_citation")}
    # One guided retry, telling the mapper what was wrong.
    (retry,) = fake.calls_for(CORRECT_PROMPT_NAME)
    assert "ninguna de las rutas citadas existe" in retry.user


async def test_unknown_citations_next_to_valid_ones_are_discarded_and_flagged() -> None:
    reply = answers(
        answer(
            "diagnostico",
            "Gastritis aguda",
            "assessment[0].description",
            "assessment[9].description",
            "esto no es una ruta",
        )
    )
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, reply)

    outcome = await _map(_object({"diagnostico": _text("Diagnóstico.")}), fake)

    assert outcome.document == {"diagnostico": "Gastritis aguda"}
    field = _provenance(outcome)["diagnostico"]
    assert [c.path for c in field.cited_facts] == ["assessment[0].description"]
    assert field.review_reasons == ["citations_discarded"]
    assert [(d.path, d.reason) for d in outcome.discarded] == [
        ("assessment[9].description", "unknown_fact_path"),
        (None, "malformed_fact_path"),  # free text is never stored
    ]


async def test_a_number_no_cited_fact_contains_is_flagged_for_review() -> None:
    reply = answers(answer("dosis", "omeprazol 40 mg", "plan.prescribed_medications[0]"))
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, reply)

    outcome = await _map(_object({"dosis": _text("Dosis indicada.")}), fake)

    assert _provenance(outcome)["dosis"].review_reasons == ["number_not_in_cited_facts"]


# --- validation gate ----------------------------------------------------------------------


async def test_a_value_failing_validation_twice_is_reported_invalid_never_returned() -> None:
    bad = answers(answer("proximo_control", "en un mes", "plan.follow_up[0]"))
    schema = onboarding_schema()
    fake = (
        FakeLLMProvider()
        .script(MAP_PROMPT_NAME, lambda call: _onboarding_with(bad))
        .script(CORRECT_PROMPT_NAME, bad)
    )

    outcome = await _map(schema, fake)

    Draft202012Validator(schema).validate(outcome.document)
    assert outcome.document["proximo_control"] is None
    assert _unmapped(outcome)["proximo_control"] == ("invalid", "schema:enum")
    (retry,) = fake.calls_for(CORRECT_PROMPT_NAME)
    asked = [line for line in retry.user.splitlines() if line.startswith("- campo: ")]
    assert asked == ["- campo: proximo_control", "- campo: proximo_control"]  # fields + errors
    assert "is not one of" in retry.user  # the validator's message, for that field only
    assert "- campo: anamnesis" not in retry.user


def _onboarding_with(*replacements: dict[str, Any]) -> dict[str, Any]:
    base = onboarding_answers()["fields"]
    replaced = {entry["field_path"]: entry for r in replacements for entry in r["fields"]}
    return {"fields": [replaced.get(entry["field_path"], entry) for entry in base]}


async def test_the_guided_retry_can_fix_a_field() -> None:
    schema = _object({"pulso": {"type": ["integer", "null"], "description": "Pulso en lpm."}})
    fake = (
        FakeLLMProvider()
        .script(MAP_PROMPT_NAME, answers(answer("pulso", "76 lpm", "vital_signs.heart_rate[0]")))
        .script(CORRECT_PROMPT_NAME, answers(answer("pulso", 76, "vital_signs.heart_rate[0]")))
    )

    outcome = await _map(schema, fake)

    assert outcome.document == {"pulso": 76} and outcome.unmapped == []
    assert len(outcome.llm_results) == 2


async def test_unparseable_value_json_and_a_missing_answer_are_retried() -> None:
    schema = _object({"a": _text("Motivo."), "b": _text("Diagnóstico.")})
    first = {
        "fields": [
            {
                "field_path": "a",
                "status": "filled",
                "value_json": "dolor de guata",
                "cited_fact_paths": ["chief_complaint"],
            },
        ]
    }
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, first).script(CORRECT_PROMPT_NAME, first)

    outcome = await _map(schema, fake)

    assert _unmapped(outcome) == {
        "a": ("invalid", "unparseable_value"),
        "b": ("invalid", "missing_answer"),
    }
    assert outcome.document == {"a": "", "b": ""}


async def test_a_date_format_rule_is_enforced_on_mapper_values() -> None:
    schema = _object(
        {
            "fecha_control": _text(
                "Fecha del próximo control.", **{"x-percival-format": {"date": "DD-MM-YYYY"}}
            )
        }
    )
    reply = answers(answer("fecha_control", "2026-04-02", "plan.follow_up[0]"))
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, reply).script(CORRECT_PROMPT_NAME, reply)

    outcome = await _map(schema, fake)

    assert _unmapped(outcome) == {"fecha_control": ("invalid", "format:date")}
    assert "formato: fecha con el formato DD-MM-YYYY" in fake.calls[0].user


async def test_mapper_says_not_mentioned_or_ambiguous() -> None:
    schema = _object({"a": _text("A."), "b": {"type": ["string", "null"], "description": "B."}})
    fake = FakeLLMProvider().script(
        MAP_PROMPT_NAME,
        answers(answer("a", status="ambiguous"), answer("b", status="not_mentioned")),
    )

    outcome = await _map(schema, fake)

    assert outcome.document == {"a": "", "b": None}
    assert _unmapped(outcome) == {"a": ("ambiguous", None), "b": ("not_mentioned", None)}


# --- low confidence -----------------------------------------------------------------------


async def test_low_confidence_values_are_dropped_unless_the_template_accepts_them() -> None:
    schema = _object(
        {"otros": {"type": "array", "items": {"type": "string"}, "description": "Otros dx."}}
    )
    reply = answers(answer("otros", ["Sospecha de Helicobacter"], "assessment[1].description"))

    dropped = await _map(schema, FakeLLMProvider().script(MAP_PROMPT_NAME, reply))
    accepted = await _map(
        schema, FakeLLMProvider().script(MAP_PROMPT_NAME, reply), accept_low_confidence=True
    )

    assert dropped.document == {"otros": []}
    assert _unmapped(dropped) == {"otros": ("low_confidence", None)}
    assert accepted.document == {"otros": ["Sospecha de Helicobacter"]}
    assert accepted.unmapped == []
    assert _provenance(accepted)["otros"].review_reasons == ["fact_needs_review"]


async def test_bound_low_confidence_facts_are_left_out_unless_accepted() -> None:
    schema = _object({"sintomas": _text("Síntomas.", **{"x-percival-source": "symptoms[].name"})})

    strict = await _map(schema, None)
    lenient = await _map(schema, None, accept_low_confidence=True)

    # fiebre and náuseas come from the mumbled segment (needs_review).
    assert strict.document == {"sintomas": "dolor de guata"}
    assert lenient.document == {"sintomas": "dolor de guata; niega fiebre; náuseas"}
    assert _provenance(lenient)["sintomas"].needs_review


async def test_a_bound_field_whose_every_fact_is_low_confidence_is_reported() -> None:
    schema = _object({"nauseas": _text("Náuseas.", **{"x-percival-source": "symptoms[2]"})})
    outcome = await _map(schema, None)
    assert outcome.document == {"nauseas": ""}
    assert _unmapped(outcome) == {"nauseas": ("low_confidence", None)}


# --- deterministic bindings ---------------------------------------------------------------


async def test_bindings_render_lists_negations_numbers_and_units() -> None:
    schema = _object(
        {
            "sintomas": {
                "type": "array",
                "description": "Síntomas.",
                "x-percival-source": "symptoms",
                "items": {"type": "string"},
            },
            "negados": {
                "type": "array",
                "description": "Síntomas, con negación.",
                "x-percival-source": "symptoms[]",
                "items": _object(
                    {
                        "sintoma": _text("Nombre.", **{"x-percival-source": "name"}),
                        "negado": {
                            "type": "boolean",
                            "description": "Negado.",
                            "x-percival-source": "negated",
                        },
                    }
                ),
            },
            "pas": {
                "type": "integer",
                "description": "PAS.",
                "x-percival-source": "vital_signs.blood_pressure[0].systolic",
            },
            "pulso_mmhg": {
                "type": ["number", "null"],
                "description": "Pulso.",
                "x-percival-source": "vital_signs.heart_rate[0]",
                "x-percival-format": {"unit": "mmHg"},
            },
            "temperatura": {
                "type": ["number", "null"],
                "description": "Temperatura.",
                "x-percival-source": "vital_signs.temperature[0]",
            },
            "medicamentos": _text(
                "Medicamentos habituales.",
                **{
                    "x-percival-source": "current_medications",
                    "x-percival-format": {"join": " | "},
                },
            ),
        }
    )

    outcome = await _map(schema, None, accept_low_confidence=True)

    document = outcome.document
    assert document["sintomas"] == [
        "dolor de guata, hace cuatro días",
        "niega fiebre",
        "náuseas, en las mañanas",
    ]
    assert document["negados"] == [
        {"sintoma": "dolor de guata", "negado": False},
        {"sintoma": "niega fiebre", "negado": True},
        {"sintoma": "náuseas", "negado": False},
    ]
    assert document["pas"] == 128
    assert document["pulso_mmhg"] is None  # 76 bpm is not converted
    assert document["temperatura"] is None
    assert document["medicamentos"] == "losartán, 50 mg, una vez al día"
    assert _unmapped(outcome)["pulso_mmhg"] == ("ambiguous", "unit_mismatch")
    assert _unmapped(outcome)["temperatura"] == ("not_mentioned", None)


async def test_bound_list_items_report_their_empty_properties() -> None:
    schema = _object(
        {
            "habituales": {
                "type": "array",
                "description": "Medicamentos habituales.",
                "x-percival-source": "current_medications",
                "items": _object(
                    {
                        "nombre": _text("Nombre.", **{"x-percival-source": "name"}),
                        "via": {
                            "type": ["string", "null"],
                            "description": "Vía.",
                            "x-percival-source": "route",
                        },
                    },
                    ["nombre", "via"],
                ),
            }
        }
    )

    outcome = await _map(schema, None)

    assert outcome.document == {"habituales": [{"nombre": "losartán", "via": None}]}
    assert _unmapped(outcome) == {"habituales[0].via": ("not_mentioned", None)}


async def test_note_sections_can_be_bound_for_narrative_fields() -> None:
    note = NoteInput(
        note_id="n1",
        version=2,
        sections=(
            NoteSectionInput(
                key="plan",
                content="Omeprazol 20 mg en ayunas por cuatro semanas.",
                cited=(
                    FieldCitation(
                        path="plan.prescribed_medications[0].name",
                        spans=list(FACTS["plan.prescribed_medications[0].name"].spans),
                        needs_review=False,
                    ),
                ),
            ),
        ),
    )
    schema = _object(
        {
            "plan": _text("Plan.", **{"x-percival-source": "note.plan"}),
            "evolucion": _text("Evolución.", **{"x-percival-source": "note.evolucion"}),
        }
    )

    with_note = await _map(schema, None, note=note)
    without = await _map(schema, None)

    assert with_note.document["plan"] == "Omeprazol 20 mg en ayunas por cuatro semanas."
    assert with_note.note_used
    assert _provenance(with_note)["plan"].source == "note"
    assert _unmapped(with_note)["evolucion"] == ("not_mentioned", "no_note_section")
    assert _unmapped(without)["plan"] == ("not_mentioned", "no_note")


# --- empty values and unfillable fields ---------------------------------------------------


async def test_a_required_field_with_no_valid_empty_value_fails_the_generation() -> None:
    schema = _object(
        {
            "temperatura": {
                "type": "number",
                "description": "Temperatura.",
                "x-percival-source": "vital_signs.temperature[0]",
            }
        },
        ["temperatura"],
    )
    with pytest.raises(TemplateUnfillableError) as raised:
        await _map(schema, None)
    assert raised.value.paths == ["temperatura"]
    assert raised.value.code == "template_required_field_unfilled"


async def test_an_optional_field_with_no_empty_value_is_omitted() -> None:
    schema = _object(
        {
            "temperatura": {
                "type": "number",
                "description": "Temperatura.",
                "x-percival-source": "vital_signs.temperature[0]",
            }
        }
    )
    outcome = await _map(schema, None)
    assert outcome.document == {}
    assert _unmapped(outcome) == {"temperatura": ("not_mentioned", None)}


async def test_an_extraction_without_facts_needs_no_model_call() -> None:
    fake = FakeLLMProvider()
    outcome = await _map(onboarding_schema(), fake, clinical=ClinicalExtraction())
    assert fake.calls == [] and outcome.model_status == "skipped_no_facts"
    assert _unmapped(outcome)["anamnesis"] == ("not_mentioned", "no_facts")


# --- model unavailable / failing ----------------------------------------------------------


async def test_best_effort_without_a_model_reports_the_mapper_fields() -> None:
    outcome = await map_template(
        parse_template_schema(onboarding_schema()),
        _meta(),
        MappingInput(clinical=SAMPLE.extraction, consultation_time=datetime.now(UTC)),
        llm=None,
        best_effort=True,
        unavailable_code="llm_credentials",
    )
    assert outcome.model_status == "unavailable" and outcome.model_error_code == "llm_credentials"
    assert _unmapped(outcome)["anamnesis"] == ("model_unavailable", "llm_credentials")
    assert outcome.document["alergias"] == ["penicilina"]  # bound fields still filled


async def test_a_refusal_fails_the_generation_unless_best_effort() -> None:
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, FakeRefusal("cyber"))
    with pytest.raises(LLMRefusalError):
        await _map(onboarding_schema(), fake)

    outcome = await _map(onboarding_schema(), fake, best_effort=True)
    assert outcome.model_status == "unavailable" and outcome.model_error_code == "llm_refusal"
    assert outcome.llm_results == []


# --- the fixed answer schema and the prompts ----------------------------------------------


def _walk(node: Any, visit: Any) -> None:
    if isinstance(node, dict):
        visit(node)
        for value in node.values():
            _walk(value, visit)
    elif isinstance(node, list):
        for value in node:
            _walk(value, visit)


def test_answer_schema_has_no_optional_or_union_parameters() -> None:
    """Anthropic structured outputs: <= 24 optional and <= 16 union-typed
    parameters per request, additionalProperties false everywhere, no
    recursion. The tenant's schema is never the output format; this fixed
    schema uses none of that budget, whatever the template."""
    schema = transform_schema(FieldAnswers)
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
                if "anyOf" in prop or "oneOf" in prop or isinstance(prop.get("type"), list):
                    unions.append(name)

    _walk(schema, visit)
    assert optional == [] and unions == []
    assert objects and all(o["additionalProperties"] is False for o in objects)
    item = schema["$defs"]["FieldAnswer"]
    assert item["required"] == ["field_path", "status", "value_json", "cited_fact_paths"]
    assert item["properties"]["status"]["enum"] == ["filled", "not_mentioned", "ambiguous"]
    refs: list[str] = []
    _walk(schema["$defs"], lambda n: refs.append(n["$ref"]) if "$ref" in n else None)
    assert refs == []  # FieldAnswer refers to nothing: no recursion


def test_every_answer_schema_description_survives_the_sdk_transform() -> None:
    def descriptions(node: Any) -> set[str]:
        found: set[str] = set()
        _walk(
            node,
            lambda n: (
                found.add(n["description"]) if isinstance(n.get("description"), str) else None
            ),
        )
        return found

    assert descriptions(FieldAnswers.model_json_schema()) <= descriptions(
        transform_schema(FieldAnswers)
    )


def test_mapper_prompts_are_registered_and_versioned() -> None:
    assert (MAP_PROMPT.name, MAP_PROMPT.version) == (MAP_PROMPT_NAME, 1)
    assert (CORRECT_PROMPT.name, CORRECT_PROMPT.version) == (CORRECT_PROMPT_NAME, 1)
    assert get_prompt(MAP_PROMPT).variables == {
        "locale",
        "template_name",
        "template_description",
        "fields",
        "facts",
    }
    assert get_prompt(CORRECT_PROMPT).variables == {
        "locale",
        "template_name",
        "template_description",
        "fields",
        "facts",
        "corrections",
    }
    system = get_prompt(MAP_PROMPT).system
    assert "No inventes" in system and "not_mentioned" in system and "[NEGADO]" in system
