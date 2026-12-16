"""Stored output shapes -- specs/output-templates: Explicit unmapped-field
reporting, Per-field provenance.

A template output row (templates/models.py::TemplateOutput) stores the
document itself plus three lists in these shapes, which are also what the
API returns:

- `unmapped_fields`: every field left empty, with why (UnmappedReason).
  Paths and codes only -- never a value.
- `field_provenance`: for every filled field, the extraction facts it was
  built from (their paths, the transcript segment ids each fact cites, and
  the fact's review flag), the union of those spans, and review flags of
  its own. Provenance is inherited from the extraction (design.md D2/D3):
  a field's spans are exactly the spans of the facts it cites, never
  anything the mapper model asserts by itself.
- `discarded_citations`: citations the mapper made that do not name an
  extraction fact (kept with the path only when the path is well-formed,
  so no free text is ever stored).

Field paths use the template's own property names: "a.b" for nested
objects, "list[2].x" for an item of a list. The canonical fact paths in
`cited_facts` are those of the extraction payload, e.g.
"plan.prescribed_medications[0].dose".
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Why a field was left empty:
#   not_mentioned     -- the consultation does not provide the information
#                        (nothing matched the field's binding, or the mapper
#                        said so)
#   ambiguous         -- the consultation touches it but does not settle the
#                        value (the mapper said so, or a bound number/flag
#                        matched several different facts, or a unit differs
#                        from the one the field asks for)
#   low_confidence    -- every fact supporting the value is flagged
#                        needs_review in the extraction, and the template
#                        does not accept such values (accept_low_confidence)
#   invalid           -- (additive) the value could not be used even after
#                        the one guided retry: it failed the field's JSON
#                        Schema or a formatting rule, was not valid JSON, cited
#                        no existing fact, or the mapper did not answer for the
#                        field; `detail` says which
#   model_unavailable -- dry-run only: the field needs the mapper model and no
#                        model could be called (no credentials, provider error);
#                        never stored
UnmappedReason = Literal[
    "not_mentioned", "ambiguous", "low_confidence", "invalid", "model_unavailable"
]

# Where a filled field's value came from:
#   binding  -- copied from the extraction through the field's
#               x-percival-source (no model call)
#   session  -- the session record (x-percival-source "session.date")
#   note     -- copied from a section of the session's note
#               (x-percival-source "note.<section>")
#   model    -- the mapper model (llm.templates), checked against the cited facts
#   builtin  -- a built-in template's deterministic projection
FieldSource = Literal["binding", "session", "note", "model", "builtin"]

# Why a filled field should be checked by a professional:
#   fact_needs_review          -- a cited fact is flagged needs_review
#   number_not_in_cited_facts  -- the value contains a number none of the
#                                 cited facts contains
#   citations_discarded        -- the mapper also cited paths that are not facts
ReviewReason = Literal["fact_needs_review", "number_not_in_cited_facts", "citations_discarded"]

DiscardReason = Literal["unknown_fact_path", "malformed_fact_path"]


class _Stored(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UnmappedField(_Stored):
    """A field the output leaves empty (null or the empty value of its type,
    or absent when the schema makes it optional and gives it no empty value)."""

    path: str = Field(description='Template field path, e.g. "diagnostico.principal".')
    reason: UnmappedReason
    source: FieldSource = Field(description="Who decided the field stays empty.")
    detail: str | None = Field(
        default=None,
        description=(
            "A code refining the reason (e.g. 'schema:enum', 'format:date', "
            "'no_valid_citation', 'no_note'); never a value."
        ),
    )


class FieldCitation(_Stored):
    """One extraction fact a field was built from."""

    path: str = Field(
        description='Fact path in the extraction payload, e.g. "allergies[0].substance".'
    )
    spans: list[str] = Field(description="Transcript segment ids the fact cites.")
    needs_review: bool


class FieldProvenance(_Stored):
    path: str = Field(description="Template field path.")
    source: FieldSource
    binding: str | None = Field(
        default=None, description="The field's x-percival-source, when it has one."
    )
    cited_facts: list[FieldCitation]
    spans: list[str] = Field(
        description=(
            "Transcript segment ids supporting the field: the union of its cited facts' spans."
        )
    )
    needs_review: bool
    review_reasons: list[ReviewReason]


class OutputDiscardedCitation(_Stored):
    """A citation the mapper made that names no extraction fact: where, and
    the path when it is well-formed (never free text)."""

    field: str
    path: str | None = None
    reason: DiscardReason


class TemplateProblem(_Stored):
    """A registration error or warning, naming the field and the construct."""

    path: str = Field(description='Template field path ("" for the schema root).')
    code: str
    message: str
