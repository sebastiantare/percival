# pre-diagnosis

Advisory clinical decision support: differential diagnosis suggestions with evidence for/against and suggested tests, plus red-flag alerts. Strictly assistive — never a diagnosis.

## ADDED Requirements

### Requirement: Differential diagnosis suggestions
On request (and only for tenants with the feature enabled), the system SHALL produce a ranked list of differential diagnosis hypotheses for a session. Each hypothesis SHALL include: name with CIE-10 candidate code, evidence in favor (with provenance spans into the transcript), evidence against (with provenance spans where applicable), and suggested confirmatory or discriminating tests.

#### Scenario: Differential with evidence
- **WHEN** pre-diagnosis is requested for a session whose extraction shows pyrosis, regurgitation, and nocturnal symptoms
- **THEN** the response includes a GERD hypothesis citing those findings as evidence in favor, lists atypical findings (e.g. diarrhea) as evidence against, and suggests tests such as therapeutic PPI trial or upper endoscopy

### Requirement: Red-flag alerts
The system SHALL surface "cannot-miss" conditions compatible with the session's findings (e.g. peptic ulcer with bleeding risk, intestinal obstruction) as a distinct `red_flags` list, even when their probability is low, each with the reason and the findings that triggered it.

#### Scenario: Low-probability but dangerous condition
- **WHEN** findings are weakly compatible with a dangerous condition
- **THEN** the condition appears under `red_flags` with its rationale, separated from the main differential ranking

### Requirement: Advisory-only guardrails
Every pre-diagnosis response SHALL carry a machine-readable `advisory: true` marker and a human-readable disclaimer that the content is clinical decision support and does not replace professional judgment. The system MUST NOT write pre-diagnosis content into any note or template output without an explicit professional-attributed action.

#### Scenario: No silent insertion
- **WHEN** a note is generated for a session that has pre-diagnosis results
- **THEN** the note contains no pre-diagnosis content unless the professional explicitly accepted specific hypotheses

### Requirement: Grounded patient evidence
Evidence attributed to the patient encounter SHALL carry provenance spans; medical-knowledge statements (e.g. "diarrhea is atypical for GERD") SHALL be distinguishable from encounter facts in the response structure.

#### Scenario: Evidence types distinguished
- **WHEN** a hypothesis lists evidence
- **THEN** each evidence item is typed as `encounter_fact` (with provenance) or `medical_knowledge` (without), never conflated

### Requirement: Feature gating
Pre-diagnosis SHALL be an entitlement configurable per tenant (and optionally per API key). Requests for non-entitled tenants SHALL be rejected with a clear error and no clinical processing.

#### Scenario: Non-entitled tenant
- **WHEN** a tenant without the pre-diagnosis entitlement requests it
- **THEN** the API returns a 403 with an entitlement error and no differential is computed
