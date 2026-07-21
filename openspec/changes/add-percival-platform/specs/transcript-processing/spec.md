# transcript-processing

The immutable ground-truth transcript and the processing that structures it: normalization, speaker-role inference, and non-clinical chatter filtering.

## ADDED Requirements

### Requirement: Immutable ground-truth transcript
Once a session's transcription is finalized, the system SHALL store the transcript as an immutable, versioned document composed of addressable segments (stable segment IDs with timestamps, speaker labels, and text). All downstream artifacts MUST reference transcript content exclusively via these segment IDs. No process SHALL mutate a finalized transcript.

#### Scenario: Segment addressability
- **WHEN** any downstream artifact (note field, extraction, template output) cites its source
- **THEN** the citation resolves to one or more segment IDs of the finalized transcript, retrievable via the API

#### Scenario: Immutability enforced
- **WHEN** any component attempts to modify a finalized transcript segment
- **THEN** the operation is rejected and the attempt is recorded in the audit log

### Requirement: Transcript normalization
The system SHALL produce a normalized rendering layer over the raw ASR output — punctuation restoration, numeral and unit formatting (e.g. "ciento diecisiete ochenta y dos" → "117/82", "treinta miligramos" → "30 mg"), and casing — stored as an annotation layer that never replaces the raw text.

#### Scenario: Vitals normalization
- **WHEN** the raw transcript contains spoken-form vitals or dosages
- **THEN** the normalized layer renders them in standard clinical notation while the raw text remains retrievable

### Requirement: Speaker-role inference
The system SHALL classify each diarized speaker into a role: `professional`, `patient`, or `other` (companion, family member), using conversational cues, and SHALL expose per-role confidence. Role assignments SHALL be correctable via API without altering the underlying transcript.

#### Scenario: Roles inferred
- **WHEN** a finalized transcript has two or more speakers
- **THEN** each speaker label carries an inferred role and confidence, exposed with the transcript

#### Scenario: Role correction
- **WHEN** a client corrects a speaker's role via the API
- **THEN** subsequent processing uses the corrected role and the correction is versioned, leaving the transcript unchanged

### Requirement: Non-clinical content filtering
The system SHALL classify transcript segments as `clinical` or `non_clinical` (small talk, off-topic conversation). Non-clinical segments SHALL be excluded by default from extraction, notes, and template outputs, but SHALL remain in the ground-truth transcript and be reclassifiable via API.

#### Scenario: Small talk excluded
- **WHEN** a consultation includes off-topic conversation (e.g. a birthday party)
- **THEN** those segments are marked `non_clinical`, are absent from the generated note, and remain visible in the full transcript

#### Scenario: Reclassification
- **WHEN** a professional marks a `non_clinical` segment as `clinical`
- **THEN** the segment becomes available to regeneration of downstream artifacts

### Requirement: Re-runnable processing
All processing outputs (normalization, roles, filtering) SHALL be versioned artifacts derived from the transcript, and the system SHALL support re-running processing (e.g. with improved models) producing a new version without destroying prior versions.

#### Scenario: Reprocess with new model version
- **WHEN** processing is re-run on an existing session
- **THEN** a new processing version is created, becomes the default for new reads, and previous versions remain retrievable
