"""Model-facing extraction schema and prompt -- what the extractor model fills
(specs/clinical-extraction; design.md D3: extraction is forced through a
structured-output schema that requires citations).

Kept separate from the stored model (extraction/schema.py) on purpose:

- The model cites segments by their short reference number (the segment's
  `index`, shown as "[n]" in the prompt), never by ULID: 26-character ids
  are easy to garble and cost tokens. assembly.py maps numbers to ULIDs and
  drops citations that resolve to nothing.
- The model reports its own confidence and an `uncertain` marker per fact;
  Percival's flags (needs_review, weak_grounding, ...) are computed
  afterwards and never asked of the model.
- Anthropic structured outputs cap a request at 24 optional parameters and
  16 union-typed parameters in total, and recursive schemas are rejected.
  So every property here is required, nothing is nullable and there are no
  unions: "not stated" is an empty list (single-valued slots are lists of at
  most one entry), and there are no defaults (a default would make the
  property optional in the generated schema).
  tests/test_extraction_assembly.py checks the transformed schema stays
  within those limits.

Class docstrings and field descriptions are sent to the model as part of the
JSON schema, so they are written for the model -- with one trap: the
Anthropic SDK's transform_schema (2.12) drops a `description` that sits next
to a `$ref`, i.e. on any field whose type is another model (the field
becomes a bare reference to the class's definition). So a field typed as a
model carries no description here; what the model must know about it is in
that class's docstring (which survives, on the definition) and, for the key
rules, in the prompt. tests/test_extraction_assembly.py checks that every
instruction reaches the model in the request actually built.
"""

from pydantic import BaseModel, Field

from percival.llm.prompts import register_prompt

_CITES = (
    "Reference numbers of the transcript segments that state this fact (the [n] labels "
    "in the transcript). At least one."
)
_CONFIDENCE = (
    "Your probability, from 0 to 1, that this fact is stated in the transcript exactly as "
    "written here and placed in the right section."
)
_UNCERTAIN = (
    "True when the transcript is ambiguous about this fact: unclear or partial wording, a "
    "likely speech-recognition error, a hedged or contradictory statement."
)
_TEXT = (
    "The fact in Spanish, in the speakers' own words, lightly cleaned up (no fillers or "
    "repetitions). Never translated, never replaced by technical synonyms. Short: one fact."
)
_AT_MOST_ONE = "At most one entry; empty when not stated."


class DraftText(BaseModel):
    """One fact stated in the consultation."""

    text: str = Field(description=_TEXT)
    cites: list[int] = Field(description=_CITES)
    confidence: float = Field(description=_CONFIDENCE)
    uncertain: bool = Field(description=_UNCERTAIN)


class DraftStatement(BaseModel):
    """An explicit statement, given only when it was actually said."""

    cites: list[int] = Field(description=_CITES)
    confidence: float = Field(description=_CONFIDENCE)
    uncertain: bool = Field(description=_UNCERTAIN)


class DraftMeasurement(BaseModel):
    """One numeric vital sign that was measured and said aloud."""

    value: float = Field(
        description="The number as said, written in digits (spoken numbers converted to digits)."
    )
    unit: str = Field(
        description=(
            "The unit as said, as a standard symbol (bpm, rpm, °C, %, kg, cm, m, mg/dL). "
            "Empty string when no unit was said. Never convert between units."
        )
    )
    cites: list[int] = Field(description=_CITES)
    confidence: float = Field(description=_CONFIDENCE)
    uncertain: bool = Field(description=_UNCERTAIN)


class DraftBloodPressure(BaseModel):
    """One blood pressure reading in mmHg that was measured and said aloud."""

    systolic: float = Field(description="Systolic value in digits, e.g. 117 for '117/82'.")
    diastolic: float = Field(description="Diastolic value in digits, e.g. 82 for '117/82'.")
    cites: list[int] = Field(description=_CITES)
    confidence: float = Field(description=_CONFIDENCE)
    uncertain: bool = Field(description=_UNCERTAIN)


class DraftVitalSigns(BaseModel):
    """The vital signs said aloud: those measured during the consultation and stated aloud,
    in the order said. Empty lists when not stated. Never fill in typical or normal values."""

    blood_pressure: list[DraftBloodPressure] = Field(description="Presión arterial.")
    heart_rate: list[DraftMeasurement] = Field(
        description="Frecuencia cardíaca / pulso, normally in bpm."
    )
    respiratory_rate: list[DraftMeasurement] = Field(
        description="Frecuencia respiratoria, normally in rpm."
    )
    temperature: list[DraftMeasurement] = Field(description="Temperatura, normally in °C.")
    oxygen_saturation: list[DraftMeasurement] = Field(description="Saturación de oxígeno, in %.")
    weight: list[DraftMeasurement] = Field(description="Peso, normally in kg.")
    height: list[DraftMeasurement] = Field(description="Talla / estatura, in cm or m as said.")
    blood_glucose: list[DraftMeasurement] = Field(
        description="Glicemia / hemoglucotest, normally in mg/dL."
    )


class DraftSymptom(BaseModel):
    """One symptom the patient reports or explicitly denies. `name`: the symptom, e.g.
    'dolor de guata', 'fiebre'."""

    name: DraftText
    negated: bool = Field(
        description="True when the patient explicitly denies the symptom ('niega fiebre')."
    )
    onset: list[DraftText] = Field(
        description="When it started or how long it has lasted. " + _AT_MOST_ONE
    )
    severity: list[DraftText] = Field(description="Intensity as stated. " + _AT_MOST_ONE)


class DraftMedication(BaseModel):
    """One medication. `name`: the medication name exactly as said (brand or generic). Leave
    dose, route, frequency or duration empty when not stated: never fill in a usual dose."""

    name: DraftText
    dose: list[DraftText] = Field(description="Dose as said, e.g. '50 mcg'. " + _AT_MOST_ONE)
    route: list[DraftText] = Field(description="Route as said, e.g. 'oral'. " + _AT_MOST_ONE)
    frequency: list[DraftText] = Field(
        description="Frequency as said, e.g. 'cada 8 horas'. " + _AT_MOST_ONE
    )
    duration: list[DraftText] = Field(
        description="Treatment duration as said, e.g. 'por 7 días'. " + _AT_MOST_ONE
    )


class DraftAllergy(BaseModel):
    """One stated allergy. `substance`: what the patient is allergic to."""

    substance: DraftText
    reaction: list[DraftText] = Field(description="The reaction, if stated. " + _AT_MOST_ONE)


class DraftFamilyHistoryItem(BaseModel):
    """One condition in a relative. `condition`: the condition."""

    condition: DraftText
    relative: list[DraftText] = Field(description="Which relative, e.g. 'madre'. " + _AT_MOST_ONE)


class DraftDiagnosis(BaseModel):
    """One diagnosis or clinical impression stated by the professional. `description`: as the
    professional stated it, including qualifiers such as 'sospecha de'."""

    description: DraftText


class DraftPlan(BaseModel):
    """The plan indicated today: what the professional indicates today. Empty lists when not
    stated."""

    prescribed_medications: list[DraftMedication] = Field(
        description="Medications prescribed, changed or continued today (indicaciones)."
    )
    tests_ordered: list[DraftText] = Field(
        description="Laboratory tests, imaging and procedures ordered (exámenes, imágenes)."
    )
    non_pharmacological: list[DraftText] = Field(
        description="Diet, rest, exercise and other non-drug recommendations (medidas generales)."
    )
    follow_up: list[DraftText] = Field(
        description="Control visits and referrals (control, interconsulta, derivación)."
    )


class ExtractionDraft(BaseModel):
    """The structured clinical record of the consultation. Every section is optional in
    practice: give an empty list when the consultation says nothing about it."""

    chief_complaint: list[DraftText] = Field(
        description="Main reason for the visit (motivo de consulta). " + _AT_MOST_ONE
    )
    history_of_present_illness: list[DraftText] = Field(
        description=(
            "Statements about the current problem (anamnesis próxima): onset, course, "
            "triggers, what was tried."
        )
    )
    symptoms: list[DraftSymptom] = Field(description="Individual symptoms, reported or denied.")
    # No description on vital_signs or plan: it would be dropped next to the
    # $ref (module docstring); their docstrings and the prompt carry it.
    vital_signs: DraftVitalSigns
    current_medications: list[DraftMedication] = Field(
        description="Medications the patient already takes before this visit."
    )
    allergies: list[DraftAllergy] = Field(description="Stated allergies.")
    no_known_allergies: list[DraftStatement] = Field(
        description=(
            "One entry only when the patient explicitly says they have no allergies. "
            + _AT_MOST_ONE
        )
    )
    personal_pathological_history: list[DraftText] = Field(
        description=(
            "Past or chronic conditions, surgeries and hospitalizations "
            "(antecedentes mórbidos y quirúrgicos), whenever in the consultation they come up."
        )
    )
    family_history: list[DraftFamilyHistoryItem] = Field(
        description="Conditions of relatives (antecedentes familiares)."
    )
    physical_examination: list[DraftText] = Field(
        description="Findings the professional states while examining (examen físico)."
    )
    assessment: list[DraftDiagnosis] = Field(
        description="Diagnoses or impressions the professional states (diagnóstico, hipótesis)."
    )
    plan: DraftPlan
    patient_education: list[DraftText] = Field(
        description=(
            "Explanations, advice and warning signs given to the patient (educación, "
            "signos de alarma)."
        )
    )


# Version 2 (2026-11-23): rule 8 restates the guidance that version 1 put in
# descriptions of model-typed fields, which the Anthropic SDK dropped from
# the schema (module docstring); those descriptions now live in the class
# docstrings as well.
EXTRACT_PROMPT = register_prompt(
    "clinical.extract",
    2,
    system="""\
You extract a structured clinical record from the transcript of one medical consultation. \
The consultation is in Spanish (locale ${locale}). The speakers are usually a health \
professional and a patient, sometimes a companion. The transcript comes from automatic \
speech recognition: speaker labels may be missing and some words may be misrecognized.

The transcript is given as numbered segments, one per line: "[n] text". The number in \
brackets is the segment's reference number; cite facts with these numbers.

Rules:
1. Extract only what is explicitly stated. Never infer, estimate, calculate or complete a \
value that was not said: no usual doses, no diagnoses the professional did not state, no \
normal vital signs that were not measured aloud. Writing spoken numbers as digits is \
expected; converting between units is not. Leave a field empty when the information is \
absent.
2. Cite every fact: `cites` lists the reference numbers of the segments where the fact is \
stated -- not segments that merely touch on the topic. Every fact needs at least one \
citation.
3. Write values in Spanish in the speakers' own words, lightly cleaned up (drop fillers and \
repetitions). Do not translate and do not swap the speakers' words for technical synonyms: \
if the patient says "me duele la cabeza", write "dolor de cabeza", not "cefalea". Keep each \
entry short: one fact per entry.
4. When something is ambiguous (unclear or partial wording, a likely recognition error, a \
hedged or contradictory statement), leave it out or include it with `uncertain` set to true \
and a lower `confidence`. Never guess. A medication whose dose, route or frequency is not \
stated is given with those fields empty.
5. Ignore small talk and off-topic conversation (greetings, weather, family events, \
scheduling, payment) unless it carries clinical information.
6. Place each fact in the section it belongs to by meaning, regardless of when it was said: \
a pre-existing condition the patient mentions during the physical examination belongs in \
personal_pathological_history; a medication the patient already takes belongs in \
current_medications, one the professional prescribes or changes today in \
plan.prescribed_medications.
7. `confidence` is your probability that the fact is stated exactly as written and placed \
in the right section; use it honestly, lower values are useful.
8. Section by section:
   - assessment: each diagnosis or clinical impression as the professional stated it, \
including qualifiers such as "sospecha de"; never drop a qualifier that makes it tentative.
   - vital_signs: only vital signs measured during this consultation and said aloud, in the \
order said; never typical or normal values.
   - plan: only what the professional indicates today (prescriptions, tests ordered, \
non-drug measures, follow-up).
   - symptoms: `name` is the symptom as said; `negated` is true when the patient \
explicitly denies it.
   - medications: `name` is the medication name exactly as said (brand or generic).
""",
    user="Transcript segments:\n${segments}\n\nExtract the clinical record of this consultation.",
    description=(
        "Clinical extraction (llm.extractor): transcript segments -> ExtractionDraft "
        "(extraction/draft.py)."
    ),
)
