# compliance-security

PHI protection: consent, audio retention policy, encryption, audit trail, deletion, and data minimization. Target frameworks: Chile first — Ley 21.719 (data protection, fully in force Dec 2026) / Ley 19.628, and Ley 20.584 (patient rights & clinical records) — designed to extend to other LatAm jurisdictions (and HIPAA-shaped controls).

## ADDED Requirements

### Requirement: Patient-consent tracking
Each session SHALL carry a consent attestation (who attested, method, timestamp) supplied by the client. Tenants SHALL be configurable as `consent_required`, in which case the system MUST refuse to start processing sessions lacking the attestation.

#### Scenario: Consent enforced
- **WHEN** a `consent_required` tenant creates a session without a consent attestation and attempts to stream audio
- **THEN** the system rejects processing with a consent error until the attestation is provided

### Requirement: Configurable audio non-retention
Audio retention SHALL be a per-tenant policy with modes: `discard` (default — audio is deleted immediately after transcription finalizes and is never persisted beyond transient processing needs) and `retain` (kept N days, then deleted). Deletions SHALL be effective across primary storage and caches, and each deletion SHALL produce an audit event.

#### Scenario: Transcribe and discard
- **WHEN** a session completes under the `discard` policy
- **THEN** no audio bytes remain retrievable for the session and an audio-deletion audit event exists

#### Scenario: Retention window expiry
- **WHEN** the retention window elapses for a `retain` tenant's session
- **THEN** the audio is deleted automatically with an audit event

### Requirement: Encryption
All API traffic SHALL require TLS 1.2+. All stored data (database, object storage, queues at rest) SHALL be encrypted at rest with industry-standard encryption (AES-256 class). Webhook deliveries SHALL only target HTTPS endpoints.

#### Scenario: Plain HTTP webhook rejected
- **WHEN** a tenant configures a webhook URL with scheme `http://`
- **THEN** the configuration is rejected

### Requirement: Immutable audit log
The system SHALL append an immutable audit event for: resource access to PHI, processing runs, note sign-off, consent changes, deletions, authentication failures, and administrative configuration changes. Audit events SHALL be queryable by tenant administrators for their own tenant and retained for a configurable period (default ≥ 5 years).

#### Scenario: Who saw this transcript
- **WHEN** a tenant admin queries the audit log for a session
- **THEN** they receive the ordered list of access and processing events with actor, action, and timestamp

### Requirement: Data deletion (erasure)
The system SHALL provide an API to delete a session and all derived artifacts (transcript, extractions, notes, outputs), honoring legal-hold exceptions, completing within 30 days, and leaving only the audit trail of the deletion itself.

#### Scenario: Erasure request
- **WHEN** a client requests deletion of a session
- **THEN** the session's PHI artifacts become immediately inaccessible, physical deletion completes within the SLA, and an erasure audit event is recorded

### Requirement: PHI minimization
The system SHALL NOT require direct patient identifiers: patients are referenced by client-supplied pseudonymous references. The platform SHALL treat transcripts and derived artifacts as PHI regardless, and MUST exclude PHI from application logs, error messages, and telemetry.

#### Scenario: PHI-free logs
- **WHEN** processing fails on a session and an error is logged
- **THEN** the log entry contains resource IDs but no transcript text or clinical content
