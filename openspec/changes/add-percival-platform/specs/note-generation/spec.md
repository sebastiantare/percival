# note-generation

Generating structured clinical notes from the extraction: SOAP by default, specialty lenses, editing, and professional sign-off.

## ADDED Requirements

### Requirement: SOAP note generation
The system SHALL generate a structured clinical note in SOAP format (Subjetivo, Objetivo, Análisis, Plan) from the session's extraction, including an auto-generated title derived from the consultation context, within 60 seconds of the request for a typical (≤30 min) consultation.

#### Scenario: Note generated after session end
- **WHEN** a session completes processing and a note is requested (or auto-generation is enabled for the tenant)
- **THEN** a SOAP note with title and all supported sections is produced and retrievable via the API

### Requirement: Section-level provenance
Every note section SHALL expose the provenance spans (transcript segment IDs) supporting its content, inherited from the extraction, so a reviewer can jump from any note statement to where it was said.

#### Scenario: Verify an allergy statement
- **WHEN** a client requests provenance for the note's allergy statement
- **THEN** the API returns the transcript segments where the patient declared the allergy

### Requirement: Specialty and format lenses
The system SHALL regenerate a note from the same session using a different built-in format (e.g. specialty-oriented such as gastroenterology, surgical/post-operative, emergency dictation) without re-transcribing. Each generated note is a separate versioned artifact; regeneration MUST NOT alter existing notes.

#### Scenario: Regenerate with specialty lens
- **WHEN** a client requests the same session's note with the `gastroenterology` lens
- **THEN** a new note artifact is generated from the same extraction, organized per that lens, and the original SOAP note remains unchanged

### Requirement: Note editing with authorship tracking
The system SHALL allow the professional to edit any note section before sign-off. Edits SHALL be versioned and each section SHALL track whether its current content is AI-generated, human-edited, or human-added.

#### Scenario: Edit a medication line
- **WHEN** a professional corrects a drug name in the plan section
- **THEN** the note stores a new version, marks that section `human_edited`, and preserves the prior version

### Requirement: Sign-off state machine
Notes SHALL move through `draft → signed`. Signing requires an authenticated professional identity and SHALL freeze the note: signed notes are immutable; corrections happen only as new addendum versions that reference the signed note.

#### Scenario: Sign a note
- **WHEN** a professional signs a draft note
- **THEN** the note becomes immutable, records signer identity and timestamp, and the event is written to the audit log

#### Scenario: Post-signature correction
- **WHEN** a professional needs to amend a signed note
- **THEN** the system creates an addendum linked to the signed note rather than modifying it

### Requirement: Non-clinical exclusion with recovery
Generated notes SHALL include only content from segments classified `clinical`. Content from excluded segments SHALL be recoverable into the note through explicit professional action (reclassification + regeneration, or manual edit).

#### Scenario: Off-topic content absent
- **WHEN** the consultation contained off-topic conversation
- **THEN** no trace of it appears in the generated note

### Requirement: Note export
The system SHALL return any note as structured JSON (sections as fields) and as rendered plain text/Markdown suitable for copy-paste into any EHR.

#### Scenario: Plain-text export
- **WHEN** a client requests a note with `format=text`
- **THEN** the API returns a clean plain-text rendering of the note suitable for pasting into an external system
