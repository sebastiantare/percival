"""Canonical clinical model -- specs/clinical-extraction: Canonical clinical
data model, Provenance on every extracted fact; design.md D2 (the hub every
downstream artifact is generated from) and D3 (provenance as segment-ID
spans).

This is the *stored* shape (extractions.payload) and what the API returns.
The model never writes it directly: it fills the separate model-facing
schema in extraction/draft.py, which cites segments by short reference
numbers; extraction/assembly.py maps those to segment ULIDs, runs the
grounding validator (extraction/grounding.py) and sets the quality flags.

Every leaf fact is a Sourced[T]: the value, the transcript segment ULIDs it
was derived from (never empty -- a fact without a valid span is dropped, not
stored), the extraction model's own confidence (0-1) and quality flags.
Qualifiers that only make sense together with a fact (a symptom's
`negated`) share that fact's provenance. Annotations computed by Percival
rather than stated in the consultation (medication normalization, CIE-10
code candidates) are advisory and never replace the stated terms.

Every field is optional: absent information is an absent field (None) or an
empty list, and the stored payload omits None fields entirely.

Walk every fact with its path and spans through iter_facts().
"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# Flags a fact can carry. needs_review is the umbrella consumers route on;
# the others say why (several can apply at once):
#   uncertain                  -- the model marked the fact ambiguous
#   weak_grounding             -- only partial lexical support in the cited
#                                 segments, or a number not found as digits
#   low_asr_confidence         -- a cited segment is flagged low_confidence
#   low_extraction_confidence  -- the model's confidence is below
#                                 Settings.extraction_review_confidence_threshold
FactFlag = Literal[
    "needs_review",
    "uncertain",
    "weak_grounding",
    "low_asr_confidence",
    "low_extraction_confidence",
]


class _Canonical(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Sourced[T](_Canonical):
    """One extracted fact with its provenance."""

    value: T
    spans: list[str] = Field(min_length=1, description="Transcript segment ULIDs.")
    confidence: float = Field(ge=0.0, le=1.0)
    flags: list[FactFlag] = Field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        return "needs_review" in self.flags


class BloodPressure(_Canonical):
    systolic: int | float
    diastolic: int | float
    unit: Literal["mmHg"] = "mmHg"


class Measurement(_Canonical):
    """A single numeric vital sign with its unit (e.g. 63 bpm, 36.8 °C)."""

    value: int | float
    unit: str


class VitalSigns(_Canonical):
    # Lists, in the order stated: a consultation may take a reading twice.
    blood_pressure: list[Sourced[BloodPressure]] = Field(default_factory=list)
    heart_rate: list[Sourced[Measurement]] = Field(default_factory=list)
    respiratory_rate: list[Sourced[Measurement]] = Field(default_factory=list)
    temperature: list[Sourced[Measurement]] = Field(default_factory=list)
    oxygen_saturation: list[Sourced[Measurement]] = Field(default_factory=list)
    weight: list[Sourced[Measurement]] = Field(default_factory=list)
    height: list[Sourced[Measurement]] = Field(default_factory=list)
    blood_glucose: list[Sourced[Measurement]] = Field(default_factory=list)


class Symptom(_Canonical):
    name: Sourced[str]
    # True when the symptom was explicitly denied ("niega fiebre").
    negated: bool = False
    onset: Sourced[str] | None = None
    severity: Sourced[str] | None = None


class MedicationNormalization(_Canonical):
    """Advisory: the stated name matched the session's locale pack."""

    generic_name: str
    matched_term: str
    match_type: Literal["brand", "generic"]
    source: str  # e.g. "locale_pack:es-CL"


class Medication(_Canonical):
    name: Sourced[str]
    dose: Sourced[str] | None = None
    route: Sourced[str] | None = None
    frequency: Sourced[str] | None = None
    duration: Sourced[str] | None = None
    normalization: MedicationNormalization | None = None


class Allergy(_Canonical):
    substance: Sourced[str]
    reaction: Sourced[str] | None = None


class FamilyHistoryItem(_Canonical):
    condition: Sourced[str]
    relative: Sourced[str] | None = None


class CodeCandidate(_Canonical):
    """Advisory classification candidate (CIE-10 coding, task 3.7 -- not
    implemented yet; see extraction/coding.py)."""

    system: Literal["CIE-10"] = "CIE-10"
    code: str
    display: str
    confidence: float = Field(ge=0.0, le=1.0)


class Diagnosis(_Canonical):
    description: Sourced[str]
    code_candidates: list[CodeCandidate] = Field(default_factory=list)


class Plan(_Canonical):
    prescribed_medications: list[Medication] = Field(default_factory=list)
    tests_ordered: list[Sourced[str]] = Field(default_factory=list)
    non_pharmacological: list[Sourced[str]] = Field(default_factory=list)
    follow_up: list[Sourced[str]] = Field(default_factory=list)


class ClinicalExtraction(_Canonical):
    """The canonical structured representation of one consultation."""

    chief_complaint: Sourced[str] | None = None
    history_of_present_illness: list[Sourced[str]] = Field(default_factory=list)
    symptoms: list[Symptom] = Field(default_factory=list)
    vital_signs: VitalSigns = Field(default_factory=VitalSigns)
    current_medications: list[Medication] = Field(default_factory=list)
    allergies: list[Allergy] = Field(default_factory=list)
    no_known_allergies: Sourced[bool] | None = None
    personal_pathological_history: list[Sourced[str]] = Field(default_factory=list)
    family_history: list[FamilyHistoryItem] = Field(default_factory=list)
    physical_examination: list[Sourced[str]] = Field(default_factory=list)
    assessment: list[Diagnosis] = Field(default_factory=list)
    plan: Plan = Field(default_factory=Plan)
    patient_education: list[Sourced[str]] = Field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        """The JSON stored in extractions.payload (None fields omitted)."""
        return self.model_dump(mode="json", exclude_none=True)


@dataclass(frozen=True)
class FactRef:
    """One fact found by iter_facts: its path in the payload (e.g.
    "plan.prescribed_medications[0].dose") and the fact itself."""

    path: str
    fact: Sourced[Any]

    @property
    def spans(self) -> list[str]:
        return self.fact.spans


def _walk(value: object, path: str) -> Iterator[FactRef]:
    if isinstance(value, Sourced):
        yield FactRef(path=path, fact=value)
        return
    if isinstance(value, BaseModel):
        for name in type(value).model_fields:
            child = getattr(value, name)
            if child is None:
                continue
            yield from _walk(child, f"{path}.{name}" if path else name)
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk(item, f"{path}[{index}]")


def iter_facts(extraction: ClinicalExtraction) -> Iterator[FactRef]:
    """Every Sourced fact in payload order, at any depth, with its path.
    Annotations (normalization, code candidates) are not facts and are
    skipped."""
    yield from _walk(extraction, "")
