# output-templates

The core flexibility promise: tenants register their own report/form formats and Percival returns consultation data mapped into exactly that shape.

## ADDED Requirements

### Requirement: Template registration
The system SHALL let a tenant register output templates consisting of: a JSON Schema describing the target structure, per-field semantic descriptions/mapping hints (what clinical information each field expects, in natural language), optional per-field formatting rules (e.g. date formats, text vs list), and locale. Registration SHALL validate the schema and reject templates with fields lacking descriptions.

#### Scenario: Register an in-house clinic report format
- **WHEN** a tenant registers a template whose JSON Schema mirrors their in-house consultation report, with each field described
- **THEN** the template is stored with a version identifier and becomes usable for that tenant's sessions

#### Scenario: Undescribed field rejected
- **WHEN** a registered schema contains a field with no semantic description
- **THEN** registration fails with a validation error naming the field

### Requirement: Template-mapped output generation
Given a completed session and a template version, the system SHALL produce an output document conforming to the template's JSON Schema, filling each field from the session's canonical extraction (and note, where the field asks for narrative). The output MUST validate against the schema; non-conforming generations SHALL be retried and, if still failing, reported as errors — never returned malformed.

#### Scenario: Fill client format
- **WHEN** a client requests session output with template `clinic-report-v2`
- **THEN** the response conforms to that template's JSON Schema with clinical data placed in the described fields

### Requirement: Explicit unmapped-field reporting
Fields whose requested information is absent from the consultation SHALL be emitted as null/empty per the schema and enumerated in an `unmapped_fields` list with the reason (`not_mentioned` | `ambiguous` | `low_confidence`). The system MUST NOT fabricate content to fill a template field.

#### Scenario: Missing data surfaced honestly
- **WHEN** a template requires "family history of diabetes" and the consultation never touched family history of diabetes
- **THEN** the field is empty and appears in `unmapped_fields` with reason `not_mentioned`

### Requirement: Per-field provenance
Template outputs SHALL offer a provenance view mapping each filled field to the transcript segment IDs supporting it, consistent with the extraction's provenance.

#### Scenario: Auditor checks a field
- **WHEN** a client requests provenance for a filled template field
- **THEN** the API returns the supporting transcript segments for that field

### Requirement: Template versioning and dry-run
Templates SHALL be immutable once used; changes create new versions. The system SHALL provide a dry-run endpoint that renders a template against a sample/synthetic session so tenants can iterate on their format before going live.

#### Scenario: Dry-run a draft template
- **WHEN** a tenant dry-runs a draft template against the provided sample session
- **THEN** the system returns the rendered output and `unmapped_fields` without creating billable usage

#### Scenario: Version immutability
- **WHEN** a tenant edits a template that has produced outputs
- **THEN** a new version is created and existing outputs keep referencing the version that produced them

### Requirement: Built-in templates
The system SHALL ship built-in templates usable by any tenant without registration: `soap-json` (structured SOAP), `note-text` (plain-text note), and a `full-extraction` dump of the canonical clinical model.

#### Scenario: Zero-setup integration
- **WHEN** a new tenant requests output with built-in template `soap-json`
- **THEN** the system returns the structured SOAP output with no prior template registration
