"""Draft -> canonical model -- specs/clinical-extraction: Provenance on every
extracted fact, Grounding (no invention), Extraction quality flags.

Takes what the extractor model returned (extraction/draft.py) and the
transcript's segments, and builds the stored ClinicalExtraction:

- reference numbers -> segment ULIDs; every fact is run through the
  grounding validator (extraction/grounding.py). Facts without a valid
  citation or without any lexical support are dropped and recorded (path +
  reason, never the value). An item whose main fact is dropped (a
  medication without its name, an allergy without its substance) is
  removed with all its sub-facts.
- quality flags per fact: needs_review whenever any of uncertain (the
  model said so), weak_grounding, low_asr_confidence (a cited segment is
  low_confidence) or low_extraction_confidence (model confidence below the
  configured threshold) applies.
- medication names annotated from the session's locale pack, then the
  CIE-10 seam (extraction/coding.py, not implemented yet).
- summary numbers: fact count, needs-review count, overall confidence.

Dropped-fact paths use the canonical field names with the model's own list
positions (so "allergies[2].substance" is the model's third allergy).
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from percival.extraction.coding import attach_code_candidates
from percival.extraction.draft import (
    DraftAllergy,
    DraftBloodPressure,
    DraftDiagnosis,
    DraftFamilyHistoryItem,
    DraftMeasurement,
    DraftMedication,
    DraftStatement,
    DraftSymptom,
    DraftText,
    ExtractionDraft,
)
from percival.extraction.grounding import (
    DROP_NO_LEXICAL_SUPPORT,
    DROP_NO_VALID_CITATION,
    CitedSegment,
    Grounding,
    Support,
    ground_numbers,
    ground_statement,
    ground_text,
)
from percival.extraction.normalization import normalize_medication
from percival.extraction.schema import (
    Allergy,
    BloodPressure,
    ClinicalExtraction,
    Diagnosis,
    FactFlag,
    FamilyHistoryItem,
    Measurement,
    Medication,
    Plan,
    Sourced,
    Symptom,
    VitalSigns,
    iter_facts,
)
from percival.locale.packs import LocalePack
from percival.text.folding import fold

DROP_EMPTY_VALUE = "empty_value"
DROP_EXTRA_VALUE = "extra_value"  # a second entry in an at-most-one slot
DROP_INVALID_CITATION = "invalid_citation"  # one citation removed; the fact was kept
# Drops that mean "the model claimed something the transcript does not
# support" -- these lower the overall confidence.
GROUNDING_DROP_REASONS = frozenset({DROP_NO_VALID_CITATION, DROP_NO_LEXICAL_SUPPORT})

VitalName = Literal[
    "heart_rate",
    "respiratory_rate",
    "temperature",
    "oxygen_saturation",
    "weight",
    "height",
    "blood_glucose",
]

# Unit the model wrote (folded) -> canonical symbol.
_UNIT_SYMBOLS = {
    "bpm": "bpm",
    "lpm": "bpm",
    "lat/min": "bpm",
    "latidos por minuto": "bpm",
    "latidos/min": "bpm",
    "rpm": "rpm",
    "resp/min": "rpm",
    "respiraciones por minuto": "rpm",
    "°c": "°C",
    "oc": "°C",
    "c": "°C",
    "grados": "°C",
    "grados celsius": "°C",
    "%": "%",
    "por ciento": "%",
    "kg": "kg",
    "kilos": "kg",
    "kilogramos": "kg",
    "cm": "cm",
    "centimetros": "cm",
    "m": "m",
    "mt": "m",
    "metros": "m",
    "mg/dl": "mg/dL",
    "mg/dl.": "mg/dL",
}
# Used when the model gave no unit: the only unit in clinical use in Chile
# for that sign. Height has none (cm and m are both common): see _unit().
_DEFAULT_UNITS: dict[VitalName, str] = {
    "heart_rate": "bpm",
    "respiratory_rate": "rpm",
    "temperature": "°C",
    "oxygen_saturation": "%",
    "weight": "kg",
    "blood_glucose": "mg/dL",
}
_NO_KNOWN_ALLERGIES_CUES = ("alergia",)
_CONTRADICTION_FLAGS: tuple[FactFlag, ...] = ("needs_review", "uncertain")


@dataclass(frozen=True)
class DroppedFact:
    path: str
    reason: str

    def to_json(self) -> dict[str, str]:
        return {"path": self.path, "reason": self.reason}


@dataclass(frozen=True)
class AssembledExtraction:
    extraction: ClinicalExtraction
    dropped: list[DroppedFact]
    fact_count: int
    needs_review_count: int
    # Mean fact confidence scaled by the share of facts that survived
    # grounding; None when the model extracted nothing at all.
    overall_confidence: float | None


def _clamp(confidence: float) -> float:
    if math.isnan(confidence):
        return 0.0
    return min(1.0, max(0.0, confidence))


def _number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else value


def _unit(vital: VitalName, stated: str, value: float) -> str:
    folded = fold(stated).strip()
    if folded:
        return _UNIT_SYMBOLS.get(folded, stated.strip())
    if vital == "height":
        # Spoken heights are either "1,70" (metres) or "170" (centimetres).
        return "m" if value < 3 else "cm"
    return _DEFAULT_UNITS[vital]


@dataclass
class _Assembler:
    segments: Mapping[int, CitedSegment]
    review_threshold: float
    locale_pack: LocalePack | None
    dropped: list[DroppedFact] = field(default_factory=list)

    # --- recording -------------------------------------------------------

    def _drop(self, path: str, reason: str) -> None:
        self.dropped.append(DroppedFact(path=path, reason=reason))

    def _sourced[T](
        self, value: T, grounding: Grounding, confidence: float, uncertain: bool, path: str
    ) -> Sourced[T] | None:
        for _ in grounding.invalid_citations:
            self._drop(path, DROP_INVALID_CITATION)
        if grounding.drop_reason is not None:
            self._drop(path, grounding.drop_reason)
            return None
        conf = _clamp(confidence)
        reasons: list[FactFlag] = []
        if uncertain:
            reasons.append("uncertain")
        if grounding.support is Support.WEAK:
            reasons.append("weak_grounding")
        if grounding.low_asr_confidence:
            reasons.append("low_asr_confidence")
        if conf < self.review_threshold:
            reasons.append("low_extraction_confidence")
        flags: list[FactFlag] = ["needs_review", *reasons] if reasons else []
        return Sourced[T](value=value, spans=grounding.spans, confidence=conf, flags=flags)

    # --- leaves ----------------------------------------------------------

    def text(self, draft: DraftText, path: str) -> Sourced[str] | None:
        value = " ".join(draft.text.split())
        if not value:
            self._drop(path, DROP_EMPTY_VALUE)
            return None
        grounding = ground_text(value, draft.cites, self.segments)
        return self._sourced(value, grounding, draft.confidence, draft.uncertain, path)

    def optional_text(self, drafts: Sequence[DraftText], path: str) -> Sourced[str] | None:
        """An at-most-one slot: the first entry; any further entry is
        recorded as dropped rather than guessed between."""
        if not drafts:
            return None
        for position in range(1, len(drafts)):
            self._drop(f"{path}[{position}]", DROP_EXTRA_VALUE)
        return self.text(drafts[0], path)

    def texts(self, drafts: Sequence[DraftText], path: str) -> list[Sourced[str]]:
        out = []
        for position, draft in enumerate(drafts):
            fact = self.text(draft, f"{path}[{position}]")
            if fact is not None:
                out.append(fact)
        return out

    def measurements(
        self, vital: VitalName, drafts: Sequence[DraftMeasurement], path: str
    ) -> list[Sourced[Measurement]]:
        out = []
        for position, draft in enumerate(drafts):
            value = Measurement(
                value=_number(draft.value), unit=_unit(vital, draft.unit, draft.value)
            )
            grounding = ground_numbers([draft.value], draft.cites, self.segments)
            fact = self._sourced(
                value, grounding, draft.confidence, draft.uncertain, f"{path}[{position}]"
            )
            if fact is not None:
                out.append(fact)
        return out

    def blood_pressures(
        self, drafts: Sequence[DraftBloodPressure], path: str
    ) -> list[Sourced[BloodPressure]]:
        out = []
        for position, draft in enumerate(drafts):
            value = BloodPressure(
                systolic=_number(draft.systolic), diastolic=_number(draft.diastolic)
            )
            grounding = ground_numbers(
                [draft.systolic, draft.diastolic], draft.cites, self.segments
            )
            fact = self._sourced(
                value, grounding, draft.confidence, draft.uncertain, f"{path}[{position}]"
            )
            if fact is not None:
                out.append(fact)
        return out

    def statement(
        self, drafts: Sequence[DraftStatement], path: str, cue_words: Sequence[str]
    ) -> Sourced[bool] | None:
        if not drafts:
            return None
        for position in range(1, len(drafts)):
            self._drop(f"{path}[{position}]", DROP_EXTRA_VALUE)
        draft = drafts[0]
        grounding = ground_statement(draft.cites, self.segments, cue_words=cue_words)
        return self._sourced(True, grounding, draft.confidence, draft.uncertain, path)

    # --- items -----------------------------------------------------------

    def symptom(self, draft: DraftSymptom, path: str) -> Symptom | None:
        name = self.text(draft.name, f"{path}.name")
        if name is None:
            return None
        return Symptom(
            name=name,
            negated=draft.negated,
            onset=self.optional_text(draft.onset, f"{path}.onset"),
            severity=self.optional_text(draft.severity, f"{path}.severity"),
        )

    def medication(self, draft: DraftMedication, path: str) -> Medication | None:
        name = self.text(draft.name, f"{path}.name")
        if name is None:
            return None
        normalization = (
            normalize_medication(name.value, self.locale_pack)
            if self.locale_pack is not None
            else None
        )
        return Medication(
            name=name,
            dose=self.optional_text(draft.dose, f"{path}.dose"),
            route=self.optional_text(draft.route, f"{path}.route"),
            frequency=self.optional_text(draft.frequency, f"{path}.frequency"),
            duration=self.optional_text(draft.duration, f"{path}.duration"),
            normalization=normalization,
        )

    def allergy(self, draft: DraftAllergy, path: str) -> Allergy | None:
        substance = self.text(draft.substance, f"{path}.substance")
        if substance is None:
            return None
        return Allergy(
            substance=substance, reaction=self.optional_text(draft.reaction, f"{path}.reaction")
        )

    def family_item(self, draft: DraftFamilyHistoryItem, path: str) -> FamilyHistoryItem | None:
        condition = self.text(draft.condition, f"{path}.condition")
        if condition is None:
            return None
        return FamilyHistoryItem(
            condition=condition, relative=self.optional_text(draft.relative, f"{path}.relative")
        )

    def diagnosis(self, draft: DraftDiagnosis, path: str) -> Diagnosis | None:
        description = self.text(draft.description, f"{path}.description")
        return Diagnosis(description=description) if description is not None else None

    # --- whole extraction ------------------------------------------------

    def build(self, draft: ExtractionDraft) -> ClinicalExtraction:
        vitals = draft.vital_signs
        symptoms = [
            s
            for i, d in enumerate(draft.symptoms)
            if (s := self.symptom(d, f"symptoms[{i}]")) is not None
        ]
        current_meds = [
            m
            for i, d in enumerate(draft.current_medications)
            if (m := self.medication(d, f"current_medications[{i}]")) is not None
        ]
        allergies = [
            a
            for i, d in enumerate(draft.allergies)
            if (a := self.allergy(d, f"allergies[{i}]")) is not None
        ]
        no_known_allergies = self.statement(
            draft.no_known_allergies, "no_known_allergies", _NO_KNOWN_ALLERGIES_CUES
        )
        if no_known_allergies is not None and allergies:
            # Contradicts the allergies listed: keep both, ask a human.
            extra = [f for f in _CONTRADICTION_FLAGS if f not in no_known_allergies.flags]
            no_known_allergies = no_known_allergies.model_copy(
                update={"flags": [*extra, *no_known_allergies.flags]}
            )
        family = [
            f
            for i, d in enumerate(draft.family_history)
            if (f := self.family_item(d, f"family_history[{i}]")) is not None
        ]
        assessment = [
            dx
            for i, d in enumerate(draft.assessment)
            if (dx := self.diagnosis(d, f"assessment[{i}]")) is not None
        ]
        prescribed = [
            m
            for i, d in enumerate(draft.plan.prescribed_medications)
            if (m := self.medication(d, f"plan.prescribed_medications[{i}]")) is not None
        ]
        return ClinicalExtraction(
            chief_complaint=self.optional_text(draft.chief_complaint, "chief_complaint"),
            history_of_present_illness=self.texts(
                draft.history_of_present_illness, "history_of_present_illness"
            ),
            symptoms=symptoms,
            vital_signs=VitalSigns(
                blood_pressure=self.blood_pressures(
                    vitals.blood_pressure, "vital_signs.blood_pressure"
                ),
                heart_rate=self.measurements(
                    "heart_rate", vitals.heart_rate, "vital_signs.heart_rate"
                ),
                respiratory_rate=self.measurements(
                    "respiratory_rate", vitals.respiratory_rate, "vital_signs.respiratory_rate"
                ),
                temperature=self.measurements(
                    "temperature", vitals.temperature, "vital_signs.temperature"
                ),
                oxygen_saturation=self.measurements(
                    "oxygen_saturation", vitals.oxygen_saturation, "vital_signs.oxygen_saturation"
                ),
                weight=self.measurements("weight", vitals.weight, "vital_signs.weight"),
                height=self.measurements("height", vitals.height, "vital_signs.height"),
                blood_glucose=self.measurements(
                    "blood_glucose", vitals.blood_glucose, "vital_signs.blood_glucose"
                ),
            ),
            current_medications=current_meds,
            allergies=allergies,
            no_known_allergies=no_known_allergies,
            personal_pathological_history=self.texts(
                draft.personal_pathological_history, "personal_pathological_history"
            ),
            family_history=family,
            physical_examination=self.texts(draft.physical_examination, "physical_examination"),
            assessment=assessment,
            plan=Plan(
                prescribed_medications=prescribed,
                tests_ordered=self.texts(draft.plan.tests_ordered, "plan.tests_ordered"),
                non_pharmacological=self.texts(
                    draft.plan.non_pharmacological, "plan.non_pharmacological"
                ),
                follow_up=self.texts(draft.plan.follow_up, "plan.follow_up"),
            ),
            patient_education=self.texts(draft.patient_education, "patient_education"),
        )


def summarize(
    extraction: ClinicalExtraction, dropped: Sequence[DroppedFact]
) -> tuple[int, int, float | None]:
    """(fact count, needs-review count, overall confidence)."""
    facts = [ref.fact for ref in iter_facts(extraction)]
    grounding_drops = sum(1 for d in dropped if d.reason in GROUNDING_DROP_REASONS)
    if not facts:
        return 0, 0, (0.0 if grounding_drops else None)
    mean_confidence = sum(f.confidence for f in facts) / len(facts)
    survival = len(facts) / (len(facts) + grounding_drops)
    review = sum(1 for f in facts if f.needs_review)
    return len(facts), review, round(mean_confidence * survival, 4)


def assemble_extraction(
    draft: ExtractionDraft,
    segments: Sequence[CitedSegment],
    *,
    review_threshold: float,
    locale_pack: LocalePack | None = None,
) -> AssembledExtraction:
    assembler = _Assembler(
        segments={s.index: s for s in segments},
        review_threshold=review_threshold,
        locale_pack=locale_pack,
    )
    extraction = attach_code_candidates(assembler.build(draft))
    fact_count, review_count, overall = summarize(extraction, assembler.dropped)
    return AssembledExtraction(
        extraction=extraction,
        dropped=list(assembler.dropped),
        fact_count=fact_count,
        needs_review_count=review_count,
        overall_confidence=overall,
    )


def empty_extraction() -> AssembledExtraction:
    """For a transcript with no segments: nothing to extract, no model call."""
    return AssembledExtraction(
        extraction=ClinicalExtraction(),
        dropped=[],
        fact_count=0,
        needs_review_count=0,
        overall_confidence=None,
    )
