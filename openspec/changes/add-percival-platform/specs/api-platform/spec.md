# api-platform

The multi-tenant API surface: authentication, isolation, webhooks, rate limiting, metering, versioning, and error semantics.

## ADDED Requirements

### Requirement: Multi-tenant isolation
Every resource (session, transcript, extraction, note, template, output) SHALL belong to exactly one tenant, and every API request SHALL be scoped to the authenticated tenant. Cross-tenant access MUST be impossible through any endpoint, including by resource-ID guessing.

#### Scenario: Foreign resource invisible
- **WHEN** tenant A requests a session ID belonging to tenant B
- **THEN** the API returns 404 (not 403), revealing nothing about the resource's existence

### Requirement: API-key authentication
The system SHALL authenticate clients via per-tenant API keys presented as bearer credentials. Keys SHALL be scoped (e.g. `sessions:write`, `templates:manage`, `analytics:read`), individually revocable, stored only as salted hashes, and rotatable without downtime (multiple concurrent active keys per tenant).

#### Scenario: Revoked key rejected
- **WHEN** a request uses a key revoked moments earlier
- **THEN** the API returns 401 and the attempt is audit-logged

#### Scenario: Scope enforcement
- **WHEN** a key scoped only to `sessions:write` calls a template-management endpoint
- **THEN** the API returns 403 with the missing scope named

### Requirement: Versioned API surface
All public endpoints SHALL live under a version prefix (`/v1`). Backwards-incompatible changes require a new version; within a version, only additive changes are allowed.

#### Scenario: Additive evolution
- **WHEN** a new optional response field is added within `/v1`
- **THEN** existing clients continue to work unchanged

### Requirement: Webhooks for asynchronous results
The system SHALL deliver event notifications (at minimum: `session.completed`, `session.failed`, `transcript.ready`, `note.generated`, `output.ready`) to tenant-configured HTTPS endpoints. Deliveries SHALL be signed (HMAC over the payload with a per-endpoint secret), retried with exponential backoff for at least 24 hours on failure, and observable via a delivery-log API.

#### Scenario: Signed delivery
- **WHEN** a `note.generated` event fires
- **THEN** the webhook POST includes a signature header the tenant can verify with their endpoint secret

#### Scenario: Endpoint down
- **WHEN** the tenant's endpoint returns 5xx
- **THEN** the system retries with backoff and exposes the failed attempts in the delivery log

### Requirement: Rate limiting
The system SHALL enforce configurable per-key rate limits and return 429 with `Retry-After` when exceeded, with headers exposing the remaining quota on every response.

#### Scenario: Limit exceeded
- **WHEN** a key exceeds its request quota
- **THEN** the API responds 429 with `Retry-After` and does not process the request

### Requirement: Usage metering
The system SHALL record a usage event per processed consultation (tenant, session, audio duration, features used: transcription/note/pre-diagnosis/template outputs) and expose queryable usage summaries per period. Metering is the source of truth for billing done outside the platform.

#### Scenario: Usage query
- **WHEN** a tenant queries usage for a month
- **THEN** the API returns consultation counts, total audio minutes, and per-feature counts for that period

### Requirement: Consistent error model
All errors SHALL use a single JSON error shape (machine-readable `code`, human `message`, optional `details`, `request_id`). Mutating endpoints SHALL accept an idempotency key and return the original result on retries with the same key.

#### Scenario: Idempotent session creation
- **WHEN** a client retries session creation with the same idempotency key after a network timeout
- **THEN** the API returns the originally created session rather than a duplicate
