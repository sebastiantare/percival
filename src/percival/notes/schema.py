"""Stored note shapes -- specs/note-generation: Section-level provenance, Note
editing with authorship tracking.

A note version's `sections` column holds a list of NoteSection dumps; this
is also what the API returns. Every section answers "where was this said":

- `cited_facts`: the extraction facts the section was written from (their
  paths in the extraction payload, e.g. "allergies[0].substance", with the
  transcript segment ids each fact cites and its review flag);
- `provenance_spans`: the union of those facts' spans, deduplicated, in
  citation order -- the segments to show for the section as a whole.

Provenance is inherited from the extraction (design.md D2/D3): a section's
spans are exactly the spans of the facts it cites, never anything the note
model asserts itself. A section written by the model without any valid
supporting fact is stored empty. A human edit keeps the section's
provenance (what the AI draft was built from) and changes its authorship;
a section a human adds has none.

Review flags: `needs_review_count` counts the cited facts the extraction
flagged needs_review; `review_reasons` says why the section as a whole
should be checked (see ReviewReason).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SectionAuthorship = Literal["ai", "human_edited", "human_added"]

# Why a section should be checked before signing:
#   fact_needs_review          -- a cited fact is flagged needs_review in the
#                                 extraction (uncertain, weak grounding, low
#                                 ASR or extraction confidence)
#   number_not_in_cited_facts  -- the text contains a number that none of the
#                                 cited facts contains (a dose, a value or a
#                                 duration the facts do not support)
#   citations_discarded        -- the model cited fact paths that do not exist
#                                 in the extraction for this section
ReviewReason = Literal["fact_needs_review", "number_not_in_cited_facts", "citations_discarded"]

# Why a citation (or a section's text) was not kept:
#   unknown_fact_path    -- a well-formed path that is not a fact of the
#                           extraction (stored, it carries no clinical value)
#   malformed_fact_path  -- not a path at all (not stored: it could be free text)
#   unsupported_content  -- the model wrote text for a section without citing
#                           any valid fact; the text was discarded
DiscardReason = Literal["unknown_fact_path", "malformed_fact_path", "unsupported_content"]


class _Stored(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CitedFact(_Stored):
    """One extraction fact a section draws on."""

    path: str = Field(
        description=(
            "Path of the fact in the extraction payload, e.g. "
            '"plan.prescribed_medications[0].dose".'
        )
    )
    spans: list[str] = Field(description="Transcript segment ids the fact cites.")
    needs_review: bool


class NoteSection(_Stored):
    key: str
    heading: str
    content: str
    authorship: SectionAuthorship
    provenance_spans: list[str] = Field(
        description=(
            "Transcript segment ids supporting the section: the union of its cited facts' spans."
        )
    )
    cited_facts: list[CitedFact]
    needs_review: bool
    needs_review_count: int = Field(
        description="Cited facts flagged needs_review by the extraction."
    )
    review_reasons: list[ReviewReason]


class DiscardedCitation(_Stored):
    """A citation (or a section's unsupported text) the stage removed:
    where and why, never the text itself."""

    section: str  # a section key, or "title"
    path: str | None = None
    reason: DiscardReason
