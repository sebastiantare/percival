"""Lens registry (notes/lenses.py + lenses.toml), the model-facing note schema
built from each lens and the note prompt (notes/draft.py). Pure: no LLM, no
database. specs/note-generation: SOAP note generation, Specialty and format
lenses."""

import json
from typing import Any

import pytest
from anthropic import transform_schema

from percival.aimodels import resolve_llm
from percival.llm.anthropic_provider import AnthropicLLMProvider
from percival.llm.prompts import get_prompt, render_prompt
from percival.notes.draft import NOTE_PROMPT, build_draft_schema, render_lens_sections
from percival.notes.lenses import (
    LensConfigError,
    UnknownLensError,
    default_lens_key,
    get_lens,
    list_lenses,
    parse_lenses,
)
from tests.llm_fakes import SAMPLING_KEYS, FakeAnthropicClient, anthropic_message, beta_message
from tests.notes_fakes import note_draft, section

LENS_KEYS = [lens.key for lens in list_lenses()]


def test_registry_ships_soap_as_default_and_three_specialty_lenses() -> None:
    assert default_lens_key() == "soap"
    assert LENS_KEYS == ["soap", "gastroenterology", "surgical_postop", "emergency"]
    soap = get_lens("soap")
    assert [(s.key, s.heading) for s in soap.sections] == [
        ("subjetivo", "Subjetivo"),
        ("objetivo", "Objetivo"),
        ("analisis", "Análisis"),
        ("plan", "Plan"),
    ]
    for lens in list_lenses():
        assert lens.version >= 1 and lens.name and lens.instruction and lens.default_title
        assert all(s.instruction for s in lens.sections)


def test_specialty_lenses_have_their_own_layout() -> None:
    soap_keys = {s.key for s in get_lens("soap").sections}
    for key in ("gastroenterology", "surgical_postop", "emergency"):
        lens = get_lens(key)
        assert {s.key for s in lens.sections} != soap_keys
    assert "examen" in {s.key for s in get_lens("surgical_postop").sections}
    gastro = " ".join(s.instruction for s in get_lens("gastroenterology").sections)
    assert "abdominal" in gastro and "endoscopía" in gastro


def test_unknown_lens_names_the_available_ones() -> None:
    with pytest.raises(UnknownLensError) as raised:
        get_lens("cardiology")
    assert raised.value.status_code == 422
    assert raised.value.details is not None
    assert raised.value.details["available"] == LENS_KEYS


_VALID = """
default_lens = "a"
[lenses.a]
version = 1
name = "A"
description = "d"
default_title = "T"
instruction = "i"
[[lenses.a.sections]]
key = "uno"
heading = "Uno"
instruction = "x"
"""


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("not toml [", "not valid TOML"),
        ('default_lens = "a"', "defines no"),
        (_VALID.replace('default_lens = "a"', 'default_lens = "b"'), "default_lens"),
        (_VALID.replace('key = "uno"', 'key = "Uno Dos"'), "snake_case"),
        (_VALID.replace('key = "uno"', 'key = "copy"'), "reserved"),
        (_VALID + '[[lenses.a.sections]]\nkey = "uno"\nheading = "U"\ninstruction = "y"\n',
         "duplicate section keys"),
        (_VALID.replace("version = 1", "version = 0"), "version"),
    ],
)
def test_malformed_lens_files_are_rejected(text: str, message: str) -> None:
    with pytest.raises(LensConfigError, match=message):
        parse_lenses(text)


def test_a_valid_lens_file_parses() -> None:
    registry = parse_lenses(_VALID)
    assert registry.default_lens == "a"
    assert registry.lenses["a"].sections[0].key == "uno"


# --- model-facing schema -------------------------------------------------------


def _walk_schema(node: Any, visit: Any) -> None:
    if isinstance(node, dict):
        visit(node)
        for value in node.values():
            _walk_schema(value, visit)
    elif isinstance(node, list):
        for value in node:
            _walk_schema(value, visit)


@pytest.mark.parametrize("lens_key", LENS_KEYS)
def test_note_schema_fits_anthropic_structured_output_limits(lens_key: str) -> None:
    """Anthropic structured outputs: <= 24 optional and <= 16 union-typed
    parameters per request, additionalProperties false on every object, no
    recursion. Like the extraction schema, the note schema uses none of the
    budget -- for every lens, since each lens is its own schema."""
    lens = get_lens(lens_key)
    schema = transform_schema(build_draft_schema(lens))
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

    # Every lens section is a required property: the model cannot skip one
    # or invent one.
    sections_def = schema["$defs"][f"NoteSections_{lens.key}"]
    assert sections_def["required"] == [s.key for s in lens.sections]
    assert set(schema["required"]) == {"title", "title_facts", "sections"}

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


def _variables(lens_key: str = "soap", facts: str = "chief_complaint: dolor") -> dict[str, str]:
    lens = get_lens(lens_key)
    return {
        "locale": "es-CL",
        "lens_name": lens.name,
        "lens_instruction": lens.instruction,
        "sections": render_lens_sections(lens),
        "facts": facts,
    }


@pytest.mark.parametrize("lens_key", LENS_KEYS)
def test_section_instructions_reach_the_model_through_the_prompt(lens_key: str) -> None:
    """The SDK's transform_schema drops a description next to a $ref -- the
    section properties lose theirs -- so the prompt itself must carry every
    section's key, heading and instruction."""
    lens = get_lens(lens_key)
    transformed = transform_schema(build_draft_schema(lens))
    first = lens.sections[0].key
    assert "description" not in transformed["$defs"][f"NoteSections_{lens.key}"]["properties"][
        first
    ]

    rendered = render_prompt(NOTE_PROMPT, _variables(lens_key))
    for lens_section in lens.sections:
        assert f"- {lens_section.key} ({lens_section.heading}): " in rendered.user
        assert lens_section.instruction in rendered.user
    assert lens.instruction in rendered.user


def _all_descriptions(node: Any) -> set[str]:
    found: set[str] = set()
    _walk_schema(
        node,
        lambda n: found.add(n["description"]) if isinstance(n.get("description"), str) else None,
    )
    return found


@pytest.mark.parametrize("lens_key", LENS_KEYS)
def test_every_note_description_the_transform_drops_is_restated(lens_key: str) -> None:
    """WP4a audit of the note schema for the same SDK trap as the
    extraction schema: exactly the section descriptions and the `sections`
    field's are dropped, and each is restated where it survives -- section
    instructions in the prompt (test above), "one entry per section" in the
    NoteSections docstring."""
    lens = get_lens(lens_key)
    schema = build_draft_schema(lens)
    dropped = _all_descriptions(schema.model_json_schema()) - _all_descriptions(
        transform_schema(schema)
    )
    assert dropped == {"Una entrada por sección del formato."} | {
        f"{s.heading}: {s.instruction}" for s in lens.sections
    }
    sections_def = transform_schema(schema)["$defs"][f"NoteSections_{lens.key}"]
    assert "todas obligatorias" in sections_def["description"]


def test_note_prompt_is_registered_and_written_for_spanish_documentation() -> None:
    template = get_prompt(NOTE_PROMPT)
    assert (NOTE_PROMPT.name, NOTE_PROMPT.version) == ("clinical.note", 1)
    assert template.variables == {"locale", "lens_name", "lens_instruction", "sections", "facts"}
    rendered = render_prompt(NOTE_PROMPT, _variables())
    system = rendered.system
    assert "es-CL" in system
    for instruction in (
        "Escribe solo lo que los hechos de la lista sostienen",
        "No recibes la transcripción",
        "deja `content` vacío",
        "[NEGADO]",
        "copiadas exactamente",
        "Escribe los números en cifras",
    ):
        assert instruction in system, instruction
    assert "chief_complaint: dolor" in rendered.user
    assert "Nota SOAP" in rendered.user


async def test_note_request_through_the_anthropic_adapter() -> None:
    """No network: the real adapter with a stand-in client. The notes role's
    request carries the lens schema as native structured output, no
    sampling parameters, and the reply parses into the lens's schema."""
    profile = resolve_llm("llm.notes")
    reply = json.dumps(
        note_draft(
            title="Cefalea",
            title_facts=["chief_complaint"],
            subjetivo=section("Dolor de cabeza.", "chief_complaint"),
        )
    )
    client = FakeAnthropicClient(
        anthropic_message(text=reply, model=profile.model),
        beta_items=(beta_message(text=reply, model=profile.model),),
    )
    provider = AnthropicLLMProvider(profile=profile, client=client)  # type: ignore[arg-type]
    schema = build_draft_schema(get_lens("soap"))

    result = await provider.complete_structured(
        prompt=NOTE_PROMPT, variables=_variables(), schema=schema
    )

    dumped = result.output.model_dump()
    assert dumped["sections"]["subjetivo"]["facts"] == ["chief_complaint"]
    create = client.beta_create if profile.refusal_fallback == "default" else client.create
    body = create.call_args.kwargs
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["output_config"]["format"]["schema"]["title"] == "NoteDraft_soap"
    assert not (set(body) & SAMPLING_KEYS) and "extra_body" not in body
    assert "chief_complaint: dolor" in body["messages"][0]["content"]
