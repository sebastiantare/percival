# Tasks: add-percival-platform

## 1. M0 — Foundation & platform skeleton

- [ ] 1.1 Scaffold repo: Python 3.12, FastAPI app factory, Pydantic v2 settings, package layout per design D10, lint/format/type-check (ruff, mypy), pytest, pre-commit, conventional commits
- [ ] 1.2 Docker Compose dev environment: PostgreSQL, Redis, MinIO (S3-compatible); Makefile/scripts for run/test/migrate
- [ ] 1.3 Database bootstrap: SQLAlchemy (async) + Alembic; base models with `tenant_id`, ULID primary keys, created/updated timestamps
- [ ] 1.4 Tenant model + API-key auth: key issuance/rotation/revocation, salted-hash storage, scopes, auth middleware resolving tenant context
- [ ] 1.5 Tenant-scoped repository layer (queries require tenant context) + cross-tenant access tests (404 semantics); enable Postgres RLS as defense-in-depth
- [ ] 1.6 Consistent error model (problem-style JSON, request IDs) + idempotency-key middleware backed by Redis
- [ ] 1.7 Audit log service: append-only audit events table + writer API used by all later stages; admin query endpoint
- [ ] 1.8 Job queue infrastructure (ARQ or Celery on Redis): idempotent stage runner, retry policy, dead-letter handling, domain-event bus
- [ ] 1.9 Webhook subsystem: endpoint registration (HTTPS-only), HMAC signing, delivery with exponential backoff, delivery log API
- [ ] 1.10 CI pipeline: tests, type-check, OpenAPI contract export + additive-only diff check
- [ ] 1.11 Production deployment on company VPS: Docker Compose stack (app, PostgreSQL, Redis, MinIO), TLS reverse proxy (Caddy/nginx), encrypted volumes, automated off-site encrypted backups + restore drill, deploy script/CI hook

## 2. M1 — Audio ingestion & transcription vertical slice

- [ ] 2.1 Session resource: CRUD, state machine (created/active/processing/completed/failed/cancelled), professional/patient references, mode, locale, consent attestation fields
- [ ] 2.2 Batch upload path: pre-signed upload + direct upload, format validation (WAV/MP3/M4A/OGG/WebM), duration limit, 202 job semantics
- [ ] 2.3 WebSocket streaming endpoint: session token handshake, codec negotiation (PCM 16k mono, Opus), sequence-numbered chunks with acks
- [ ] 2.4 Disconnect resilience: resume protocol from last acked sequence, gap detection, idle-timeout finalization; pause/resume/end commands
- [ ] 2.5 Transient audio buffer in object storage with TTL lifecycle + tenant-prefixed keys (design D7)
- [ ] 2.6 ASR adapter interface (`stream`, `transcribe_file`, vocabulary boost) + Deepgram Nova-3 streaming implementation + OpenAI (gpt-4o-mini-transcribe/Whisper) batch implementation + fallback-on-failure logic; no-storage/ZDR provider configuration
- [ ] 2.7 Locale pack `es-CL` v1: medical terminology + Chilean drug brand-name vocabulary (ISP registry) as data files; pack loading and provider boosting
- [ ] 2.8 Transcript persistence: immutable finalized transcript with ULID segments (timestamps, speaker labels, confidence, word timings, `low_confidence` flags); interim-vs-final segment delivery over WS
- [ ] 2.9 Spanish medical ASR benchmark: fixture set of recorded consultations, WER + drug-name accuracy per provider; document provider choice (gate for beta)
- [ ] 2.10 Audio retention policy enforcement: `discard` deletes buffer on finalization, `retain` N-days expiry; both audit-logged; verification test that no audio survives discard

## 3. M2 — Processing, extraction & notes

- [ ] 3.1 LLM adapter with two backends: Anthropic-compatible (env-configurable base URL — Anthropic prod / MiniMax dev) + OpenAI; structured-output calls, model tiers per stage, prompt registry with versioning recorded on artifacts (design D5)
- [ ] 3.2 Transcript normalization layer: punctuation, numerals/units (vitals, dosages), casing — as annotations over raw text
- [ ] 3.3 Speaker-role inference (professional/patient/other) with confidence + role-correction endpoint (versioned, transcript untouched)
- [ ] 3.4 Non-clinical segment classification + reclassification endpoint; exclusion defaults for downstream stages
- [ ] 3.5 Canonical clinical model (Pydantic): all sections from the clinical-extraction spec with `{value, spans, confidence, flags}` field wrapper
- [ ] 3.6 Extraction stage: LLM structured extraction with mandatory provenance spans; grounding validator (spans exist + support value); `needs_review` propagation from low-confidence segments
- [ ] 3.7 CIE-10 coding annotation: catalog ingestion (public WHO Spanish tables / MINSAL-DEIS usage for Chile), candidate-code matching with confidence; medication normalization against locale pack
- [ ] 3.8 Extraction versioning + re-run endpoint (new immutable version, priors retrievable)
- [ ] 3.9 SOAP note generation from extraction: sections, auto title, section-level provenance; ≤60 s target for ≤30 min consultations
- [ ] 3.10 Specialty/format lenses: lens registry + gastroenterology, surgical/post-op, emergency lenses; regeneration as new artifacts
- [ ] 3.11 Note editing with authorship tracking (ai/human_edited/human_added) and versioning; plain-text/Markdown export
- [ ] 3.12 Sign-off state machine: draft→signed immutability, signer identity, addendum flow; audit events
- [ ] 3.13 End-to-end pipeline test: recorded Spanish consultation fixture → transcript → extraction → SOAP note with verifiable provenance

## 4. M3 — Output templates (core differentiator)

- [ ] 4.1 Template resource: registration with JSON Schema + per-field semantic descriptions + formatting rules + locale; validation (reject undescribed fields); immutable versioning
- [ ] 4.2 Built-in templates: `soap-json`, `note-text`, `full-extraction`
- [ ] 4.3 Mapping engine: deterministic copy for typed fields from canonical model; LLM field-mapper for semantic/narrative fields with spans; JSON Schema validation gate with one guided retry (design D8)
- [ ] 4.4 `unmapped_fields` reporting with reasons (not_mentioned/ambiguous/low_confidence); no-fabrication tests
- [ ] 4.5 Per-field provenance view endpoint for template outputs
- [ ] 4.6 Dry-run endpoint against bundled synthetic sample session (non-billable)
- [ ] 4.7 Onboarding pilot: reproduce a realistic in-house clinic report format as a registered template end-to-end; document the onboarding playbook

## 5. M4 — Pre-diagnosis & analytics

- [ ] 5.1 Entitlement system: per-tenant (and per-key) feature flags; 403 with entitlement error when gated
- [ ] 5.2 Pre-diagnosis stage: ranked differentials with CIE-10 candidates; evidence typed as `encounter_fact` (with spans) vs `medical_knowledge`; suggested tests
- [ ] 5.3 Red-flag alerts list with rationale, separate from ranking
- [ ] 5.4 Advisory guardrails: `advisory: true` + disclaimer on every response; no insertion into notes/templates without explicit professional action (accept-hypothesis endpoint)
- [ ] 5.5 Usage metering: per-consultation usage events (duration, features used) + usage summary endpoints
- [ ] 5.6 Analytics endpoints: consultation stats by period/professional/specialty, notes generated/signed, time-saved estimate (configurable baseline, `estimate: true`), JSON+CSV export, `analytics:read` scope, aggregates-only tests
- [ ] 5.7 Rate limiting per key (Redis) with 429 + Retry-After + quota headers

## 6. M5 — Compliance hardening & beta readiness

- [ ] 6.1 Consent enforcement mode (`consent_required` tenants block processing without attestation) + consent audit events
- [ ] 6.2 Erasure API: session + derived artifacts deletion with legal-hold check, ≤30-day physical completion, erasure audit trail
- [ ] 6.3 PHI-free logging/telemetry: log scrubbing, contract tests asserting no clinical text in logs/errors
- [ ] 6.4 Encryption verification: TLS-only ingress, at-rest encryption for DB/objects/queues, HTTPS-only webhook enforcement test
- [ ] 6.5 Security pass: dependency audit, authz fuzz of cross-tenant paths, WS auth abuse cases, secrets management review
- [ ] 6.6 Load/latency validation: streaming session concurrency target, note ≤60 s SLO, webhook delivery SLO; capacity notes
- [ ] 6.7 API documentation portal: published OpenAPI, integration guide (session lifecycle, streaming protocol, webhooks, template onboarding), sandbox tenant with synthetic fixtures
- [ ] 6.8 Beta onboarding runbook + demo script against a live recorded consultation
- [ ] 6.9 Chile compliance mapping: consent wording, cross-border transfer safeguards for US processors (Deepgram/Anthropic/OpenAI), retention defaults reviewed against Ley 21.719 / 19.628 / 20.584 (input for legal review)
