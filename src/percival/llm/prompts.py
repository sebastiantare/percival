"""Prompt registry -- docs/plans/2026-11-22-v1-plan.md WP1; execution plan D1
"Prompt registry".

Every prompt the pipeline sends is a versioned template registered here (or
in a module that calls register_prompt at import time); call sites hold only
the PromptRef that register_prompt returns and pass named variables. No
prompt text lives at a call site, and every generated artifact records the
prompt's name and version (LLMResult.prompt).

Templates use string.Template syntax: `$name` or `${name}` is a variable,
`$$` is a literal dollar sign. JSON braces need no escaping. Rendering fails
loudly (PromptError) on a missing variable and on an unexpected one -- an
extra variable is almost always a typo for a missing one.

A registered (name, version) is immutable: registering it again with
different text is an error. Change a prompt by registering version + 1;
older versions stay resolvable so stored artifacts can name what produced
them.

This module also holds the two pieces of adapter-side wording (the guided
retry after a schema-validation failure, and the instruction to submit
through a tool) so that no prompt text lives in the adapters either.
"""

import json
import re
import string
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import status
from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from percival.errors import PercivalError

_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")


class PromptError(PercivalError):
    """A prompt is unknown, malformed, or was rendered with the wrong
    variables -- a programming error, never the provider's fault."""

    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    code = "prompt_invalid"


@dataclass(frozen=True, order=True)
class PromptRef:
    """Identifies one registered prompt version, e.g. ("percival.smoke", 1)."""

    name: str
    version: int

    def __str__(self) -> str:
        return f"{self.name}@v{self.version}"


@dataclass(frozen=True)
class PromptTemplate:
    ref: PromptRef
    system: str
    user: str
    description: str = ""

    @property
    def variables(self) -> frozenset[str]:
        return frozenset(
            string.Template(self.system).get_identifiers()
            + string.Template(self.user).get_identifiers()
        )


@dataclass(frozen=True)
class RenderedPrompt:
    """A prompt with its variables filled in, ready for an adapter."""

    ref: PromptRef
    system: str
    user: str


_REGISTRY: dict[PromptRef, PromptTemplate] = {}


def register_prompt(
    name: str, version: int, *, system: str, user: str, description: str = ""
) -> PromptRef:
    """Registers one prompt version and returns its ref (keep it as a module
    constant and pass it to LLMProvider.complete_structured)."""
    if not _NAME_PATTERN.match(name):
        raise PromptError(
            f"Prompt name {name!r} must be dotted lowercase words, e.g. 'clinical.extract'."
        )
    if version < 1:
        raise PromptError(f"Prompt {name!r}: version must be 1 or higher, got {version}.")
    for part, text in (("system", system), ("user", user)):
        if not string.Template(text).is_valid():
            raise PromptError(
                f"Prompt {name!r} v{version}: the {part} template has a malformed placeholder "
                "(variables are $name or ${name}; write $$ for a literal dollar sign)."
            )
    if not user.strip():
        raise PromptError(f"Prompt {name!r} v{version}: the user template is empty.")

    template = PromptTemplate(
        ref=PromptRef(name, version), system=system, user=user, description=description
    )
    existing = _REGISTRY.get(template.ref)
    if existing is not None and (existing.system, existing.user) != (system, user):
        raise PromptError(
            f"Prompt {template.ref} is already registered with different text; registered "
            "versions are immutable -- register a new version instead."
        )
    _REGISTRY[template.ref] = template
    return template.ref


def get_prompt(ref: PromptRef) -> PromptTemplate:
    try:
        return _REGISTRY[ref]
    except KeyError:
        known = ", ".join(str(r) for r in prompt_versions(ref.name)) or "none"
        raise PromptError(
            f"Prompt {ref} is not registered (registered versions of {ref.name!r}: {known})."
        ) from None


def prompt_versions(name: str) -> list[PromptRef]:
    """Every registered version of `name`, oldest first."""
    return sorted(ref for ref in _REGISTRY if ref.name == name)


def latest_prompt(name: str) -> PromptRef:
    versions = prompt_versions(name)
    if not versions:
        raise PromptError(f"No prompt named {name!r} is registered.")
    return versions[-1]


def format_variable(value: Any) -> str:
    """Strings go in as they are; anything else (numbers, lists, dicts,
    Pydantic models, dates) as deterministic JSON, so the same input always
    renders the same bytes (prompt caching depends on it)."""
    if isinstance(value, str):
        return value
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(
        to_jsonable_python(value, fallback=str), ensure_ascii=False, indent=2, sort_keys=True
    )


def render_prompt(ref: PromptRef, variables: Mapping[str, Any]) -> RenderedPrompt:
    template = get_prompt(ref)
    expected = template.variables
    missing = sorted(expected - set(variables))
    unexpected = sorted(set(variables) - expected)
    if missing or unexpected:
        problems = []
        if missing:
            problems.append(f"missing variable(s): {', '.join(missing)}")
        if unexpected:
            problems.append(f"unexpected variable(s): {', '.join(unexpected)}")
        raise PromptError(f"Prompt {ref} cannot be rendered: {'; '.join(problems)}.")
    values = {key: format_variable(variables[key]) for key in expected}
    return RenderedPrompt(
        ref=ref,
        system=string.Template(template.system).substitute(values),
        user=string.Template(template.user).substitute(values),
    )


# --- adapter-side wording --------------------------------------------------

_GUIDED_RETRY = string.Template(
    "\n\n---\n"
    "Your previous answer to the request above did not pass validation against "
    "the required output schema.\n"
    "${previous}"
    "Validation errors:\n${errors}\n\n"
    "Answer the original request again and return output that satisfies the "
    "schema exactly."
)
_GUIDED_RETRY_PREVIOUS = string.Template("Previous answer:\n${answer}\n\n")

_TOOL_SUBMISSION = string.Template(
    "Submit your final answer by calling the `${tool}` tool exactly once, with "
    "the complete result as its input. Do not give the answer as plain text."
)


def render_guided_retry(
    rendered: RenderedPrompt, *, errors: list[str], previous_answer: str | None
) -> RenderedPrompt:
    """The one retry after a schema-validation failure: the original request
    with the previous answer and the validation errors appended."""
    previous = (
        _GUIDED_RETRY_PREVIOUS.substitute(answer=previous_answer) if previous_answer else ""
    )
    suffix = _GUIDED_RETRY.substitute(
        previous=previous, errors="\n".join(f"- {e}" for e in errors) or "- (none reported)"
    )
    return RenderedPrompt(ref=rendered.ref, system=rendered.system, user=rendered.user + suffix)


def tool_submission_instruction(tool_name: str) -> str:
    """Appended to the system prompt in the tool-based structured-output
    modes (a tool_choice of auto does not guarantee a call by itself)."""
    return _TOOL_SUBMISSION.substitute(tool=tool_name)


# --- built-in prompts ------------------------------------------------------


class SmokeReply(BaseModel):
    # Output schema of SMOKE_PROMPT. A schema's docstring and field
    # descriptions are sent to the model as part of the JSON schema, so they
    # are written for the model.
    """Result of the connectivity check."""

    ok: bool
    echo: str


SMOKE_PROMPT = register_prompt(
    "percival.smoke",
    1,
    system=(
        "You are a connectivity check for an API integration. Reply only in the "
        "required output format."
    ),
    user="Set ok to true and set echo to the word in the brackets, unchanged: [${word}]",
    description="Tiny structured call: scripts/smoke_models.py and the LLM tests.",
)
