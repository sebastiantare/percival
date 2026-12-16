"""Template schemas (templates/spec.py, canonical.py, formatting.py) --
specs/output-templates: Template registration ("validate the schema and
reject templates with fields lacking descriptions"). Pure: no database, no
model."""

import copy
from typing import Any

import pytest

from percival.templates.formatting import FormatRuleError, date_regex, format_date, parse_rule
from percival.templates.spec import NO_EMPTY, TemplateSchemaError, parse_template_schema
from tests.templates_fakes import onboarding_schema


def _schema(properties: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, **extra}


def _problems(schema: dict[str, Any]) -> list[dict[str, str]]:
    with pytest.raises(TemplateSchemaError) as raised:
        parse_template_schema(schema)
    return [p.model_dump() for p in raised.value.problems]


TEXT = {"type": "string", "description": "Un texto."}


# --- the onboarding example ---------------------------------------------------------------


def test_onboarding_template_parses_into_bound_and_mapper_fields() -> None:
    spec = parse_template_schema(onboarding_schema())

    assert spec.warnings == ()
    assert [s.path for s in spec.bound_slots] == [
        "fecha_atencion",
        "motivo_consulta",
        "alergias",
        "examen_fisico.presion_arterial",
        "examen_fisico.frecuencia_cardiaca",
        "indicaciones",
        "examenes_solicitados",
    ]
    assert [s.path for s in spec.model_slots] == [
        "anamnesis",
        "examen_fisico.hallazgos",
        "diagnostico.principal",
        "diagnostico.otros",
        "antecedentes_familiares_diabetes",
        "proximo_control",
    ]
    by_path = {s.path: s for s in spec.slots()}
    assert by_path["antecedentes_familiares_diabetes"].empty is None  # nullable
    assert by_path["anamnesis"].empty == ""
    assert by_path["alergias"].empty == []
    assert by_path["proximo_control"].nullable and by_path["proximo_control"].empty is None
    assert by_path["fecha_atencion"].format is not None
    assert by_path["fecha_atencion"].format.date == "DD-MM-YYYY"
    items = by_path["indicaciones"].items
    assert items is not None and [p.source for p in items.properties] == [
        "name",
        "dose",
        "frequency",
        "duration",
    ]
    # The schema the document is validated against keeps the tenant's
    # meaning (nullable stays nullable) without the x-percival keywords.
    assert by_path["proximo_control"].schema["type"] == ["string", "null"]
    assert "x-percival-source" not in str(spec.schema)


# --- descriptions -------------------------------------------------------------------------


def test_undescribed_leaf_field_is_rejected_naming_the_field() -> None:
    schema = onboarding_schema()
    del schema["properties"]["examen_fisico"]["properties"]["hallazgos"]["description"]

    problems = _problems(schema)

    assert [(p["path"], p["code"]) for p in problems] == [
        ("examen_fisico.hallazgos", "missing_description")
    ]
    assert "examen_fisico.hallazgos" in problems[0]["message"]


def test_undescribed_list_and_list_item_property_are_rejected() -> None:
    schema = onboarding_schema()
    del schema["properties"]["diagnostico"]["properties"]["otros"]["description"]
    del schema["properties"]["indicaciones"]["items"]["properties"]["dosis"]["description"]

    problems = _problems(schema)

    assert {(p["path"], p["code"]) for p in problems} == {
        ("diagnostico.otros", "missing_description"),
        ("indicaciones[].dosis", "missing_description"),
    }


def test_blank_description_counts_as_missing() -> None:
    problems = _problems(_schema({"motivo": {"type": "string", "description": "   "}}))
    assert [(p["path"], p["code"]) for p in problems] == [("motivo", "missing_description")]


# --- unsupported constructs ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("schema", "path", "code", "named"),
    [
        (
            {
                "type": "object",
                "$defs": {
                    "node": {
                        "type": "object",
                        "properties": {"hijo": {"$ref": "#/$defs/node"}, "texto": TEXT},
                    }
                },
                "properties": {"arbol": {"$ref": "#/$defs/node"}},
            },
            "arbol.hijo",
            "recursion",
            "#/$defs/node",
        ),
        (
            _schema({"x": {"$ref": "https://example.com/schemas/x.json"}}),
            "x",
            "remote_ref",
            "remote $ref",
        ),
        (
            _schema({"x": {"anyOf": [TEXT, {"type": "integer"}], "description": "d"}}),
            "x",
            "unsupported_union",
            "anyOf",
        ),
        (
            _schema(
                {"x": {"oneOf": [TEXT, {"type": "integer"}, {"type": "null"}], "description": "d"}}
            ),
            "x",
            "unsupported_union",
            "oneOf",
        ),
        (
            _schema({"x": {"type": ["string", "integer"], "description": "d"}}),
            "x",
            "unsupported_union",
            "union",
        ),
        (
            _schema({"x": {"allOf": [TEXT], "description": "d"}}),
            "x",
            "unsupported_keyword",
            "allOf",
        ),
        (
            _schema({"x": {**TEXT, "if": {"minLength": 1}, "then": {}}}),
            "x",
            "unsupported_keyword",
            "'if'",
        ),
        (
            _schema(
                {
                    "x": {
                        "type": "object",
                        "patternProperties": {"^a": TEXT},
                        "properties": {"a": TEXT},
                    }
                }
            ),
            "x",
            "unsupported_keyword",
            "patternProperties",
        ),
        (
            _schema(
                {"x": {"type": "object", "additionalProperties": TEXT, "properties": {"a": TEXT}}}
            ),
            "x",
            "free_form_map",
            "additionalProperties",
        ),
        (
            # Draft-07 still allows tuple-style items (2020-12 calls them prefixItems).
            _schema(
                {"x": {"type": "array", "items": [TEXT, TEXT], "description": "d"}},
                **{"$schema": "http://json-schema.org/draft-07/schema#"},
            ),
            "x",
            "tuple_items",
            "tuple",
        ),
        (
            _schema(
                {"x": {"type": "array", "prefixItems": [TEXT], "items": TEXT, "description": "d"}}
            ),
            "x",
            "unsupported_keyword",
            "prefixItems",
        ),
        (
            _schema(
                {
                    "x": {
                        "type": "array",
                        "items": {"type": "array", "items": TEXT},
                        "description": "d",
                    }
                }
            ),
            "x",
            "nested_list",
            "lists of lists",
        ),
        (
            _schema(
                {
                    "x": {
                        "type": "array",
                        "description": "d",
                        "items": {
                            "type": "object",
                            "properties": {"y": {"type": "object", "properties": {"z": TEXT}}},
                        },
                    }
                }
            ),
            "x[].y",
            "nested_in_list",
            "inside list items",
        ),
        (
            _schema({"x": {"type": "string", "descripton": "typo"}}),
            "x",
            "unsupported_keyword",
            "descripton",
        ),
        (_schema({"x": {"type": "object"}}), "x", "object_without_properties", "properties"),
        (_schema({"x": {"type": "null", "description": "d"}}), "x", "null_only", "null"),
        (_schema({"x": {"description": "no type"}}), "x", "missing_type", "no type"),
        (
            _schema({"x": {"type": "string", "nullable": True, "description": "d"}}),
            "x",
            "unsupported_keyword",
            "nullable",
        ),
        ({"type": "array", "items": TEXT, "description": "d"}, "", "root_not_object", "root"),
    ],
)
def test_unsupported_constructs_are_rejected_naming_construct_and_field(
    schema: dict[str, Any], path: str, code: str, named: str
) -> None:
    problems = _problems(schema)
    assert any(p["path"] == path and p["code"] == code for p in problems), problems
    match = next(p for p in problems if p["code"] == code)
    assert named in match["message"]
    if path:
        assert f"'{path}'" in match["message"]


def test_an_invalid_json_schema_is_rejected_naming_the_field() -> None:
    problems = _problems(
        _schema(
            {
                "datos": {
                    "type": "object",
                    "properties": {"x": {"type": "strin", "description": "d"}},
                }
            }
        )
    )
    assert [(p["path"], p["code"]) for p in problems] == [("datos.x", "invalid_json_schema")]
    assert "'datos.x'" in problems[0]["message"]


def test_every_problem_is_reported_at_once() -> None:
    problems = _problems(
        _schema(
            {
                "a": {"type": "string"},
                "b": {"allOf": [TEXT]},
                "c": {"type": "integer"},
            }
        )
    )
    assert {p["path"] for p in problems} == {"a", "b", "c"}


def test_invalid_property_names_are_rejected() -> None:
    problems = _problems(_schema({"presión arterial": TEXT, "a.b": TEXT}))
    assert {(p["path"], p["code"]) for p in problems} == {
        ("presión arterial", "invalid_property_name"),
        ("a.b", "invalid_property_name"),
    }


# --- what is supported --------------------------------------------------------------------


def test_nullable_spellings_and_local_refs_are_supported() -> None:
    spec = parse_template_schema(
        {
            "type": "object",
            "$defs": {"texto": {"type": "string", "description": "Un texto."}},
            "properties": {
                "a": {"anyOf": [{"$ref": "#/$defs/texto"}, {"type": "null"}]},
                "b": {
                    "oneOf": [{"type": "null"}, {"type": "integer"}],
                    "description": "Un número.",
                },
                "c": {"type": ["boolean", "null"], "description": "Sí o no."},
                "d": {"$ref": "#/$defs/texto"},
                "e": {"enum": ["x", "y"], "description": "Una opción."},
            },
            "x-tool-generated": {"ignored": True},
        }
    )
    by_path = {s.path: s for s in spec.slots()}
    assert by_path["a"].nullable and by_path["a"].kind == "string"
    assert by_path["a"].description == "Un texto."
    assert by_path["b"].nullable and by_path["b"].kind == "integer"
    assert by_path["c"].nullable and by_path["c"].kind == "boolean"
    assert by_path["d"].description == "Un texto." and not by_path["d"].nullable
    assert by_path["e"].kind == "string" and by_path["e"].enum == ("x", "y")
    assert spec.validator().is_valid({"a": None, "b": None, "c": None, "d": "t", "e": "x"})


def test_nullable_enum_admits_null_only_when_the_schema_does() -> None:
    spec = parse_template_schema(
        _schema(
            {
                "with_null": {"type": ["string", "null"], "enum": ["a", None], "description": "d"},
                "without": {"type": ["string", "null"], "enum": ["a"], "description": "d"},
                "anyof": {
                    "anyOf": [{"type": "string", "enum": ["a"]}, {"type": "null"}],
                    "description": "d",
                },
            }
        )
    )
    by_path = {s.path: s for s in spec.slots()}
    assert by_path["with_null"].empty is None
    assert by_path["without"].empty is NO_EMPTY  # null fails its enum
    assert by_path["anyof"].empty is None  # the null branch admits null


# --- warnings: no valid empty value -------------------------------------------------------


def test_required_field_without_a_valid_empty_value_is_a_warning() -> None:
    spec = parse_template_schema(
        _schema(
            {
                "control": {"type": "string", "enum": ["1_mes", "3_meses"], "description": "d"},
                "pulso": {"type": "integer", "description": "d"},
                "codigo": {"type": "string", "minLength": 3, "description": "d"},
                "opcional": {"type": "integer", "description": "d"},
                "nulo": {"type": ["integer", "null"], "description": "d"},
                "texto": TEXT,
            },
            required=["control", "pulso", "codigo", "nulo", "texto"],
        )
    )
    assert [(w.path, w.code) for w in spec.warnings] == [
        ("control", "no_empty_value"),
        ("pulso", "no_empty_value"),
        ("codigo", "no_empty_value"),
    ]
    assert "control" in spec.warnings[0].message
    by_path = {s.path: s for s in spec.slots()}
    assert by_path["opcional"].empty is NO_EMPTY and not by_path["opcional"].required


# --- bindings -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "named"),
    [
        ({"type": "string", "x-percival-source": "allergiez[].substance"}, "allergiez"),
        ({"type": "string", "x-percival-source": "allergies[].sustancia"}, "sustancia"),
        ({"type": "string", "x-percival-source": "chief_complaint[0]"}, "not a list"),
        (
            {"type": "integer", "x-percival-source": "vital_signs.blood_pressure[0]"},
            "blood_pressure",
        ),
        ({"type": "integer", "x-percival-source": "session.date"}, "text fields only"),
        ({"type": "boolean", "x-percival-source": "chief_complaint"}, "text value"),
        ({"type": "string", "enum": ["a"], "x-percival-source": "chief_complaint"}, "enum"),
        ({"type": "string", "x-percival-source": "note.Subjetivo"}, "note section key"),
        ({"type": "string", "x-percival-source": "vital_signs.heart_rate[0].systolic"}, "systolic"),
    ],
)
def test_bad_sources_are_rejected_naming_the_field(field: dict[str, Any], named: str) -> None:
    problems = _problems(_schema({"campo": {**field, "description": "d"}}))
    assert [(p["path"], p["code"]) for p in problems] == [("campo", "invalid_source")]
    assert named in problems[0]["message"]


def test_supported_sources_resolve() -> None:
    spec = parse_template_schema(
        _schema(
            {
                "pas": {
                    "type": "number",
                    "x-percival-source": "vital_signs.blood_pressure[0].systolic",
                    "description": "d",
                },
                "fc": {
                    "type": "integer",
                    "x-percival-source": "vital_signs.heart_rate[0]",
                    "description": "d",
                },
                "sin_alergias": {
                    "type": "boolean",
                    "x-percival-source": "no_known_allergies",
                    "description": "d",
                },
                "sintomas": {
                    "type": "array",
                    "items": {"type": "string"},
                    "x-percival-source": "symptoms",
                    "description": "d",
                },
                "subjetivo": {
                    "type": "string",
                    "x-percival-source": "note.subjetivo",
                    "description": "d",
                },
                "examenes": {
                    "type": "array",
                    "description": "d",
                    "x-percival-source": "plan.tests_ordered",
                    "items": {
                        "type": "object",
                        "properties": {
                            "nombre": {
                                "type": "string",
                                "x-percival-source": "value",
                                "description": "d",
                            }
                        },
                    },
                },
                "sintomas_negados": {
                    "type": "array",
                    "description": "d",
                    "x-percival-source": "symptoms[]",
                    "items": {
                        "type": "object",
                        "properties": {
                            "nombre": {
                                "type": "string",
                                "x-percival-source": "name",
                                "description": "d",
                            },
                            "negado": {
                                "type": "boolean",
                                "x-percival-source": "negated",
                                "description": "d",
                            },
                        },
                    },
                },
            }
        )
    )
    assert len(spec.bound_slots) == 7 and spec.uses_note


def test_bound_list_needs_every_item_field_bound() -> None:
    schema = onboarding_schema()
    del schema["properties"]["indicaciones"]["items"]["properties"]["dosis"]["x-percival-source"]
    problems = _problems(schema)
    assert [(p["path"], p["code"]) for p in problems] == [
        ("indicaciones[].dosis", "unbound_in_bound_list")
    ]


def test_source_inside_an_unbound_list_is_rejected() -> None:
    schema = onboarding_schema()
    del schema["properties"]["indicaciones"]["x-percival-source"]
    problems = _problems(schema)
    assert {p["path"] for p in problems} == {
        "indicaciones[].medicamento",
        "indicaciones[].dosis",
        "indicaciones[].frecuencia",
        "indicaciones[].duracion",
    }
    assert all(p["code"] == "invalid_source" for p in problems)


def test_source_on_an_object_is_rejected() -> None:
    schema = copy.deepcopy(onboarding_schema())
    schema["properties"]["examen_fisico"]["x-percival-source"] = "vital_signs"
    problems = _problems(schema)
    assert [(p["path"], p["code"]) for p in problems] == [("examen_fisico", "invalid_source")]


# --- formatting rules ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "named"),
    [
        ({"fecha": "DD-MM-YYYY"}, "fecha"),
        ({"date": "DD de MMMM"}, "may only use"),
        ({"date": "--"}, "has no YYYY"),
        ({"timezone": "America/Santiago"}, "only applies with 'date'"),
        ({"date": "DD-MM-YYYY", "timezone": "Mars/Olympus"}, "unknown time zone"),
        ({"unit": ""}, "non-empty"),
        ("DD-MM-YYYY", "must be an object"),
    ],
)
def test_bad_formatting_rules(raw: Any, named: str) -> None:
    with pytest.raises(FormatRuleError) as raised:
        parse_rule(raw)
    assert named in str(raised.value)


def test_format_rule_on_the_wrong_kind_of_field_is_rejected() -> None:
    problems = _problems(
        _schema(
            {
                "edad": {
                    "type": "integer",
                    "description": "d",
                    "x-percival-format": {"date": "DD-MM-YYYY"},
                }
            }
        )
    )
    assert [(p["path"], p["code"]) for p in problems] == [("edad", "invalid_format_rule")]


def test_dates_render_in_the_clinic_zone_and_patterns_check_values() -> None:
    from datetime import UTC, datetime

    late = datetime(2026, 3, 3, 1, 30, tzinfo=UTC)  # 22:30 on 2 March in Santiago
    assert format_date(late, parse_rule({"date": "DD-MM-YYYY"}), locale="es-CL") == "02-03-2026"
    assert format_date(late, None, locale="en-US") == "2026-03-03"
    assert (
        format_date(late, parse_rule({"date": "YYYY/MM/DD", "timezone": "UTC"}), locale="es-CL")
        == "2026/03/03"
    )
    regex = date_regex("DD-MM-YYYY")
    assert regex.match("02-03-2026") and not regex.match("2026-03-02")
    assert not regex.match("32-13-2026")
