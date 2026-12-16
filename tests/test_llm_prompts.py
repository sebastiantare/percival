"""Prompt registry (percival.llm.prompts): registration and versioning,
rendering (missing / unexpected variables fail loudly), value formatting and
the guided-retry wording."""

from datetime import date

import pytest
from pydantic import BaseModel

from percival.llm.prompts import (
    SMOKE_PROMPT,
    PromptError,
    PromptRef,
    get_prompt,
    latest_prompt,
    prompt_versions,
    register_prompt,
    render_guided_retry,
    render_prompt,
)


def test_register_and_render() -> None:
    ref = register_prompt(
        "tests.prompts.basic",
        1,
        system="You are a ${role}.",
        user="Summarize: ${text}",
        description="for tests",
    )

    rendered = render_prompt(ref, {"role": "scribe", "text": "dolor de cabeza"})

    assert ref == PromptRef("tests.prompts.basic", 1)
    assert str(ref) == "tests.prompts.basic@v1"
    assert rendered.ref == ref
    assert rendered.system == "You are a scribe."
    assert rendered.user == "Summarize: dolor de cabeza"
    assert get_prompt(ref).variables == {"role", "text"}
    assert get_prompt(ref).description == "for tests"


def test_versions_coexist_and_latest_is_the_highest() -> None:
    v1 = register_prompt("tests.prompts.versioned", 1, system="", user="v1 ${x}")
    v3 = register_prompt("tests.prompts.versioned", 3, system="", user="v3 ${x} ${y}")
    v2 = register_prompt("tests.prompts.versioned", 2, system="", user="v2 ${x}")

    assert prompt_versions("tests.prompts.versioned") == [v1, v2, v3]
    assert latest_prompt("tests.prompts.versioned") == v3
    # Old versions stay renderable, with their own variables.
    assert render_prompt(v1, {"x": "a"}).user == "v1 a"
    assert render_prompt(v3, {"x": "a", "y": "b"}).user == "v3 a b"


def test_registered_versions_are_immutable() -> None:
    ref = register_prompt("tests.prompts.immutable", 1, system="s", user="u ${x}")

    # Same text again (e.g. a module imported twice) is fine...
    assert register_prompt("tests.prompts.immutable", 1, system="s", user="u ${x}") == ref
    # ...different text under the same version is not.
    with pytest.raises(PromptError, match="immutable"):
        register_prompt("tests.prompts.immutable", 1, system="s", user="changed ${x}")


def test_missing_variable_fails_loudly() -> None:
    ref = register_prompt("tests.prompts.missing", 1, system="${a}", user="${b} ${c}")

    with pytest.raises(PromptError) as excinfo:
        render_prompt(ref, {"a": "1"})

    assert "missing variable(s): b, c" in excinfo.value.message


def test_unexpected_variable_fails_loudly() -> None:
    ref = register_prompt("tests.prompts.unexpected", 1, system="", user="${text}")

    with pytest.raises(PromptError, match="unexpected variable\\(s\\): txet"):
        render_prompt(ref, {"text": "x", "txet": "typo"})


def test_malformed_templates_and_names_are_rejected_at_registration() -> None:
    with pytest.raises(PromptError, match="malformed placeholder"):
        register_prompt("tests.prompts.malformed", 1, system="", user="costs $ 5")
    with pytest.raises(PromptError, match="dotted lowercase"):
        register_prompt("Tests Prompts", 1, system="", user="x")
    with pytest.raises(PromptError, match="version must be 1 or higher"):
        register_prompt("tests.prompts.version", 0, system="", user="x")
    with pytest.raises(PromptError, match="user template is empty"):
        register_prompt("tests.prompts.empty", 1, system="s", user="  ")


def test_dollar_escape_and_json_braces_need_no_special_care() -> None:
    ref = register_prompt(
        "tests.prompts.literal", 1, system="", user='Price $$5. Shape: {"a": ${n}}'
    )

    assert render_prompt(ref, {"n": 3}).user == 'Price $5. Shape: {"a": 3}'


def test_non_string_values_render_as_deterministic_json() -> None:
    class Segment(BaseModel):
        id: str
        text: str

    ref = register_prompt("tests.prompts.json", 1, system="", user="${data}")

    rendered = render_prompt(
        ref, {"data": {"b": [Segment(id="s1", text="Hola")], "a": date(2026, 11, 23)}}
    )

    assert rendered.user == (
        "{\n"
        '  "a": "2026-11-23",\n'
        '  "b": [\n'
        "    {\n"
        '      "id": "s1",\n'
        '      "text": "Hola"\n'
        "    }\n"
        "  ]\n"
        "}"
    )


def test_unknown_ref_lists_registered_versions() -> None:
    register_prompt("tests.prompts.known", 1, system="", user="x")

    with pytest.raises(PromptError, match=r"registered versions of 'tests.prompts.known': .*@v1"):
        get_prompt(PromptRef("tests.prompts.known", 9))
    with pytest.raises(PromptError, match="No prompt named"):
        latest_prompt("tests.prompts.never")


def test_smoke_prompt_is_registered() -> None:
    rendered = render_prompt(SMOKE_PROMPT, {"word": "percival"})

    assert PromptRef("percival.smoke", 1) == SMOKE_PROMPT
    assert "[percival]" in rendered.user


def test_guided_retry_appends_errors_and_the_previous_answer() -> None:
    ref = register_prompt("tests.prompts.retry", 1, system="sys", user="Do ${task}.")
    rendered = render_prompt(ref, {"task": "it"})

    retry = render_guided_retry(
        rendered, errors=["score: Field required"], previous_answer='{"label": "x"}'
    )

    assert retry.ref == ref
    assert retry.system == "sys"
    assert retry.user.startswith("Do it.")
    assert "- score: Field required" in retry.user
    assert '{"label": "x"}' in retry.user

    without_previous = render_guided_retry(rendered, errors=["(root): bad"], previous_answer=None)
    assert "Previous answer" not in without_previous.user
