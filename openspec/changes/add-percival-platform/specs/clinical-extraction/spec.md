# clinical-extraction

Extracting a canonical structured clinical representation from the transcript. This intermediate model — not prose — is what feeds notes, pre-diagnosis, and client templates.

## ADDED Requirements

### Requirement: Canonical clinical data model
The system SHALL extract from each session a canonical structured representation with at minimum these sections: chief complaint, history of present illness, symptoms, vital signs (as typed numeric values with units), current medications (name, dose, route, frequency), allergies, personal pathological history, family history, physical examination findings, assessment, plan (medications prescribed, tests ordered, non-pharmacological recommendations, follow-up), and patient education. All fields are optional; absent information yields absent fields.

#### Scenario: Structured vitals
- **WHEN** the transcript contains "tu presión es 117/82 y frecuencia cardíaca de 63 latidos por minuto"
- **THEN** the extraction contains blood pressure `{systolic: 117, diastolic: 82, unit: "mmHg"}` and heart rate `{value: 63, unit: "bpm"}`

#### Scenario: Out-of-order information lands correctly
- **WHEN** a patient mentions a pre-existing condition (e.g. colitis) in the middle of the physical examination
- **THEN** the extraction places it under personal pathological history regardless of when it was said

### Requirement: Provenance on every extracted fact
Every extracted field SHALL carry one or more provenance spans referencing the transcript segment IDs it was derived from. Fields without at least one provenance span MUST NOT be emitted.

#### Scenario: Traceable allergy
- **WHEN** the extraction reports "allergy: penicillin"
- **THEN** it references the exact transcript segment(s) where the allergy was stated, and the API can return those segments

### Requirement: Grounding (no invention)
The extraction SHALL contain only facts supported by the transcript. The system MUST NOT infer or fabricate clinical values (vitals, dosages, diagnoses, history) that were not stated. When information is ambiguous, the field SHALL be omitted or flagged `uncertain` rather than guessed.

#### Scenario: Unstated dose omitted
- **WHEN** a patient says they take levothyroxine but cannot recall the dose
- **THEN** the extraction lists the medication with dose absent, never with an invented dose

### Requirement: Clinical coding
The system SHALL annotate extracted diagnoses/assessments with CIE-10 (ICD-10) candidate codes with confidence scores, and medication names with a normalized identifier where a match exists in the locale pack. Coding SHALL be advisory annotation, never a replacement of the professional's stated terms.

#### Scenario: Diagnosis coded
- **WHEN** the assessment includes "reflujo gastroesofágico"
- **THEN** the extraction annotates it with the corresponding CIE-10 candidate code (K21) and a confidence score

### Requirement: Extraction quality flags
The system SHALL flag extracted fields derived from `low_confidence` transcript segments and expose an overall extraction confidence so consumers can route sessions to more careful human review. Because an ASR model may supply no confidence at all, the system SHALL also flag a field `needs_review` when the field's own extraction confidence is below a configurable threshold or when the grounding check finds only weak support for its value in the cited segments.

#### Scenario: Low-confidence propagation
- **WHEN** a medication name is extracted from a segment flagged `low_confidence`
- **THEN** the extracted field carries a `needs_review` flag

#### Scenario: Review flag without ASR confidence
- **WHEN** the transcript's segments carry no confidence and a field is extracted with low extraction confidence
- **THEN** the extracted field carries a `needs_review` flag

### Requirement: Transcript review warnings
Alongside each extraction the system SHALL review the transcript for passages that are probably wrong or inconsistent — an answer that does not fit the question it follows, words that make no sense in context, statements that contradict each other, a value that cannot be right — whether or not any extracted field cites them, and SHALL return them with the extraction version as warnings: the transcript segments involved, the kind of problem, a one-sentence message for the professional and a confidence between 0 and 1. Warnings below a configurable confidence threshold SHALL NOT be reported (they are counted). A warning never changes the transcript, the extracted fields or their flags, and never states what was actually said: it asks the professional to confirm. The review is best effort: when it cannot be made, the extraction SHALL still complete and say that the review is unavailable. The review's model, prompt version and usage SHALL be recorded and its cost included in the session's usage.

#### Scenario: An answer that does not fit its question
- **WHEN** the professional confirms the patient's age and the transcribed answer is "Sí, 24 horas"
- **THEN** the extraction version carries a warning citing both segments, with a message asking to confirm the answer and the system's confidence, even though no extracted field cites those segments

#### Scenario: Warning below the confidence threshold
- **WHEN** the review reports a passage with a confidence below the configured threshold
- **THEN** the warning is not listed and the count of suppressed warnings increases by one

#### Scenario: The review cannot be made
- **WHEN** the model that reviews the transcript refuses, fails or times out
- **THEN** the extraction version is stored as completed with its fields intact, and its transcript review reports a failed status with an error code

### Requirement: Regenerable extraction
Extraction SHALL be re-runnable against the same transcript (e.g. after segment reclassification or model upgrade), producing a new immutable extraction version; prior versions remain retrievable.

#### Scenario: Re-extract after reclassification
- **WHEN** a segment is reclassified from `non_clinical` to `clinical` and extraction is re-run
- **THEN** a new extraction version incorporates the segment and the previous version is still retrievable
