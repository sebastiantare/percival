# admin-analytics

The "clinic panel" as an API: usage and value statistics per tenant, professional, and specialty.

## ADDED Requirements

### Requirement: Consultation statistics
The system SHALL expose per-tenant statistics filterable by period, professional reference, and specialty: consultation counts, total audio minutes, notes generated, notes signed, and template outputs produced.

#### Scenario: Clinic dashboard query
- **WHEN** an admin-scoped key queries statistics for the current month grouped by professional
- **THEN** the API returns per-professional consultation counts and related metrics for that tenant only

### Requirement: Time-saved estimation
The system SHALL compute an estimated time-saved metric per period (documentation minutes avoided), based on a configurable per-consultation baseline (default 10 minutes) and actual consultation counts, clearly labeled as an estimate.

#### Scenario: Monthly time saved
- **WHEN** a tenant with 480 completed consultations in a month queries time saved with the default baseline
- **THEN** the API reports an estimated 4800 minutes (80 hours) saved, marked `estimate: true`

### Requirement: Analytics access control
Analytics endpoints SHALL require the `analytics:read` scope and SHALL return aggregate data only — no transcript or clinical content is ever exposed through analytics.

#### Scenario: Aggregates only
- **WHEN** any analytics endpoint is called
- **THEN** responses contain counts, durations, and estimates but never clinical text or patient references

### Requirement: Export
Analytics results SHALL be exportable as JSON and CSV.

#### Scenario: CSV export
- **WHEN** an admin requests monthly statistics with `format=csv`
- **THEN** the API returns a CSV rendering of the same aggregate data
