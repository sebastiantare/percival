# Tasks: add-percival-platform

> **Status reconciled against the code on 2026-11-23.** A box is ticked only when every clause of the task is built and covered by a test. Unticked tasks carry a status line: *partial* (what exists, what is missing) or *not started*. Count: 24 done, 21 partial, 15 not started (60; task 3.14 was added and built on 2026-11-26).
> Nothing below has been run against a live model: the OpenAI key had no credit and there was no Anthropic key, so every stage is tested against mocked SDKs and scripted fakes. "Done" means built and tested to that standard.

## 1. M0 — Foundation & platform skeleton

- [ ] 1.1 Scaffold repo: Python 3.12, FastAPI app factory, Pydantic v2 settings, package layout per design D10, lint/format/type-check (ruff, mypy), pytest, pre-commit, conventional commits
  - Partial. Missing: pre-commit config; nothing enforces conventional commits. The `analytics`, `prediagnosis`, `processing` and `transcription` packages are empty placeholders.
- [ ] 1.2 Docker Compose dev environment: PostgreSQL, Redis, MinIO (S3-compatible); Makefile/scripts for run/test/migrate
  - Partial. Development runs on a native portable stack (`scripts/devstack.ps1`); there is no dev Compose file and no Makefile (commands are listed in the README).
- [x] 1.3 Database bootstrap: SQLAlchemy (async) + Alembic; base models with `tenant_id`, ULID primary keys, created/updated timestamps
- [ ] 1.4 Tenant model + API-key auth: key issuance/rotation/revocation, salted-hash storage, scopes, auth middleware resolving tenant context
  - Partial. Missing: a rotation flow; issuance and revocation exist only as functions plus `scripts/create_tenant.py`, with no API. Keys are stored as unsalted SHA-256 of a high-entropy random key (documented choice, differs from "salted"). A rejected revoked key is not audit-logged.
- [x] 1.5 Tenant-scoped repository layer (queries require tenant context) + cross-tenant access tests (404 semantics); enable Postgres RLS as defense-in-depth
- [x] 1.6 Consistent error model (problem-style JSON, request IDs) + idempotency-key middleware backed by Redis
- [ ] 1.7 Audit log service: append-only audit events table + writer API used by all later stages; admin query endpoint
  - Partial. The writer is used by every stage; database triggers reject UPDATE, DELETE and TRUNCATE on audit events; each read of a transcript, extraction, note or output writes one event. Missing: the admin endpoint returns the latest N events with no filters; authentication failures are not audited; the table's owning role can still disable the triggers (needs a separate migration role), and the 5-year retention job will need an explicit way past them.
- [x] 1.8 Job queue infrastructure (ARQ or Celery on Redis): idempotent stage runner, retry policy, dead-letter handling, domain-event bus
  - Note: the domain-event bus exists but has no producer or consumer; webhooks are fed directly.
- [x] 1.9 Webhook subsystem: endpoint registration (HTTPS-only), HMAC signing, delivery with exponential backoff, delivery log API
- [x] 1.10 CI pipeline: tests, type-check, OpenAPI contract export + additive-only diff check
  - Note: the workflow has never run on GitHub (nothing is pushed).
- [ ] 1.11 Production deployment on company VPS: Docker Compose stack (app, PostgreSQL, Redis, MinIO), TLS reverse proxy (Caddy/nginx), encrypted volumes, automated off-site encrypted backups + restore drill, deploy script/CI hook
  - Partial. The files are written (`Dockerfile`, `docker-compose.prod.yml`, `deploy/`, `docs/deploy-runbook.md`); nothing is deployed, the image has never been built, the restore drill has never run, volume encryption is left to the host, and there is no deploy hook.

## 2. M1 — Audio ingestion & transcription vertical slice

- [ ] 2.1 Session resource: CRUD, state machine (created/active/processing/completed/failed/cancelled), professional/patient references, mode, locale, consent attestation fields
  - Partial. Create, get and cancel only (no list, update or delete). Consent can be attested at creation or afterwards (`POST /v1/sessions/{id}/consent`), but there is no "attested by" field: only the API key is recorded, in the audit event. A failed session exposes `error_code` and `error_stage`.
- [ ] 2.2 Batch upload path: pre-signed upload + direct upload, format validation (WAV/MP3/M4A/OGG/WebM), duration limit, 202 job semantics
  - Partial. Missing: the pre-signed upload path; the duration limit is a 500 MB size proxy, not a duration check.
- [ ] 2.3 WebSocket streaming endpoint: session token handshake, codec negotiation (PCM 16k mono, Opus), sequence-numbered chunks with acks
  - Partial. The handshake takes the tenant API key, not a session-scoped token. An invalid or unsupported sample rate is refused at the handshake (`unsupported_sample_rate`). Only PCM16 at 24 kHz is transcribed live; other valid formats (PCM 16 kHz, Opus) are accepted and stored, the client is told `live_transcription: false`, and the session ends `failed` with `stream_format_unsupported`.
- [ ] 2.4 Disconnect resilience: resume protocol from last acked sequence, gap detection, idle-timeout finalization; pause/resume/end commands
  - Partial. Segment timestamps continue across a reconnect (verified with a test double, not a live model). Missing: the idle watchdog lives in the API process, so a restart before it fires leaves the session `active` with nothing to finalize it.
- [x] 2.5 Transient audio buffer in object storage with TTL lifecycle + tenant-prefixed keys (design D7)
- [x] 2.6 ASR adapter interface (`ASRProvider` Protocol: `transcribe_file`, realtime streaming bridge) + OpenAI batch implementation (`whisper-1` — kept for verbose_json timestamps; `gpt-transcribe` lacks them) + realtime streaming implementation (transcription-only session via ephemeral client secret; currently `gpt-4o-mini-transcribe`, migration to `gpt-live-transcribe` + native `keywords` field planned — see docs/plans/2026-08-01-execution-plan.md Phase A); no-storage provider configuration is account-level (see openai_provider.py docstring). **Both current models retire 2027-02-26** (OpenAI deprecation notice 2026-08-26) — see 2.11 and 2.12
- [ ] 2.7 Locale pack `es-CL` v1: medical terminology + Chilean drug brand-name vocabulary (ISP registry) as data files; pack loading and provider boosting
  - Partial. Loading, fallback and boosting work; the pack itself is a small hand-curated seed and nothing is imported from the ISP registry.
- [ ] 2.8 Transcript persistence: immutable finalized transcript with ULID segments (timestamps, speaker labels, confidence, word timings, `low_confidence` flags); interim-vs-final segment delivery over WS
  - Partial. Speaker labels are never populated (no diarization). Transcript immutability is by convention, with no database guard.
- [ ] 2.9 Spanish medical ASR benchmark: fixture set of recorded consultations, WER + drug-name accuracy per provider; document provider choice (gate for beta)
  - Not started. Needs real recordings and a funded key.
- [ ] 2.10 Audio retention policy enforcement: `discard` deletes buffer on finalization, `retain` N-days expiry; both audit-logged; verification test that no audio survives discard
  - Partial. `discard` is built, audited and verified on both paths (`tests/test_pipeline_e2e.py`). Missing: the `retain` mode entirely; audio of failed sessions relies on the 2-day storage TTL.
- [x] 2.11 Model catalog + capability-driven ASR (design D12, added 2026-11-22): roles → profiles in `aimodels/default_models.toml`, overrides via `PERCIVAL_MODELS_FILE` / `PERCIVAL_MODEL_ROLES`; profiles for the successor models `gpt-transcribe` / `gpt-live-transcribe`; `timing_source` on transcripts; bridge-side turn detection for models without server VAD; live tests opt-in; `scripts/smoke_models.py`
  - Note: the successor profiles have never been called live.
- [ ] 2.12 Switch `asr.batch` / `asr.realtime` to the successor profiles after a passing live smoke test (hard deadline 2027-02-26, when OpenAI shuts down `whisper-1` and `gpt-4o-mini-transcribe`; needs a funded OpenAI key)
  - Not started. Blocked on a funded OpenAI key.

## 3. M2 — Processing, extraction & notes

- [x] 3.1 LLM adapter resolved through the model catalog (design D12): Anthropic-compatible backend (env-configurable base URL — Anthropic prod / MiniMax dev), OpenAI backend, deterministic fake backend for tests; structured outputs (current Claude models reject forced tool calls and sampling parameters), `stop_reason` handling, token-usage capture, model tiers per stage, prompt registry with versioning recorded on artifacts (design D5)
  - Note: never run against a live Anthropic, OpenAI or MiniMax endpoint (SDKs mocked).
- [ ] 3.2 Transcript normalization layer: punctuation, numerals/units (vitals, dosages), casing — as annotations over raw text
  - Not started.
- [ ] 3.3 Speaker-role inference (professional/patient/other) with confidence + role-correction endpoint (versioned, transcript untouched)
  - Not started.
- [ ] 3.4 Non-clinical segment classification + reclassification endpoint; exclusion defaults for downstream stages
  - Not started. Extraction and notes currently use every segment.
- [x] 3.5 Canonical clinical model (Pydantic): all sections from the clinical-extraction spec with `{value, spans, confidence, flags}` field wrapper
- [x] 3.6 Extraction stage: LLM structured extraction with mandatory provenance spans; grounding validator (spans exist + support value); `needs_review` propagation from low-confidence segments
  - Note: the grounding check is lexical and numeric, not semantic.
- [ ] 3.7 CIE-10 coding annotation: catalog ingestion (public WHO Spanish tables / MINSAL-DEIS usage for Chile), candidate-code matching with confidence; medication normalization against locale pack
  - Partial. Medication normalization is built. CIE-10 is a stub: no catalog, `code_candidates` is always empty.
- [x] 3.8 Extraction versioning + re-run endpoint (new immutable version, priors retrievable)
- [ ] 3.9 SOAP note generation from extraction: sections, auto title, section-level provenance; ≤60 s target for ≤30 min consultations
  - Partial. Everything is built; the 60 s target has never been measured against a real model.
- [x] 3.10 Specialty/format lenses: lens registry + gastroenterology, surgical/post-op, emergency lenses; regeneration as new artifacts
- [x] 3.11 Note editing with authorship tracking (ai/human_edited/human_added) and versioning; plain-text/Markdown export
- [x] 3.12 Sign-off state machine: draft→signed immutability, signer identity, addendum flow; audit events
- [ ] 3.13 End-to-end pipeline test: recorded Spanish consultation fixture → transcript → extraction → SOAP note with verifiable provenance
  - Partial. The test exists for the batch and streaming paths and checks that every fact and note section resolves to transcript segments, but it runs a hand-written consultation through the fake ASR and fake LLM. Missing: a recorded consultation fixture and a live-gated variant.
- [x] 3.14 Transcript review warnings (added 2026-11-26, from the first live test: "Sí, 24 horas" as the answer to the patient's age went unnoticed because no field cites it): alongside each extraction the `llm.classifier` model lists the passages to confirm (answer that does not fit its question, unintelligible words, contradictions, impossible values) with segment ids, a message and a confidence; warnings below `PERCIVAL_TRANSCRIPT_REVIEW_CONFIDENCE_THRESHOLD` (0.7) are suppressed and counted; stored with the extraction version (`transcript_review`), metered as a second run of the extraction stage, best effort (a failed review never fails the extraction)
  - Note: a professional cannot yet answer a warning through the API (confirm or correct the passage); they correct the note. The scripted stand-in reports no warnings. Shown in `web/consulta.html`, which also plays the passage from the recording the page itself keeps (the API still discards audio; server-side `retain` is task 2.10).

## 4. M3 — Output templates (core differentiator)

- [x] 4.1 Template resource: registration with JSON Schema + per-field semantic descriptions + formatting rules + locale; validation (reject undescribed fields); immutable versioning
  - Note: supported shape is narrower than JSON Schema at large — list items must be flat objects, no unions, enums cannot be bound to a canonical field. Unsupported constructs are rejected at registration, naming the field.
- [x] 4.2 Built-in templates: `soap-json`, `note-text`, `full-extraction`
- [x] 4.3 Mapping engine: deterministic copy for typed fields from canonical model; LLM field-mapper for semantic/narrative fields with spans; JSON Schema validation gate with one guided retry (design D8)
  - Note: the field mapper has only ever answered through a scripted fake; its prompts have not met a real model.
- [x] 4.4 `unmapped_fields` reporting with reasons (not_mentioned/ambiguous/low_confidence); no-fabrication tests
  - Note: a fourth reason, `invalid`, was added for values that fail validation twice or cite no real fact.
- [x] 4.5 Per-field provenance view endpoint for template outputs
- [x] 4.6 Dry-run endpoint against bundled synthetic sample session (non-billable)
  - Note: dry-run calls the configured `llm.templates` model, so on a live deployment it spends tokens that are not metered.
- [ ] 4.7 Onboarding pilot: reproduce a realistic in-house clinic report format as a registered template end-to-end; document the onboarding playbook
  - Partial. The playbook (`docs/templates-onboarding.md`) and a worked example (`docs/examples/informe-consulta-ambulatoria.template.json`) exist and run end to end, but the format was invented for the example and filled by the scripted fake. Missing: a real clinic's format, filled by a real model.

## 5. M4 — Pre-diagnosis & analytics

- [ ] 5.1 Entitlement system: per-tenant (and per-key) feature flags; 403 with entitlement error when gated
  - Not started.
- [ ] 5.2 Pre-diagnosis stage: ranked differentials with CIE-10 candidates; evidence typed as `encounter_fact` (with spans) vs `medical_knowledge`; suggested tests
  - Not started (only the `llm.prediagnosis` catalog role exists).
- [ ] 5.3 Red-flag alerts list with rationale, separate from ranking
  - Not started.
- [ ] 5.4 Advisory guardrails: `advisory: true` + disclaimer on every response; no insertion into notes/templates without explicit professional action (accept-hypothesis endpoint)
  - Not started.
- [ ] 5.5 Usage metering: per-consultation usage events (duration, features used) + usage summary endpoints
  - Partial. `GET /v1/sessions/{id}/usage` and `GET /v1/usage` report audio minutes, tokens and estimated cost per stage (transcription, extraction, notes, templates). Missing: usage is derived from the stored artifacts rather than recorded as events, so deleting a session would delete its billing history; attempts that failed without storing an artifact are not counted.
- [ ] 5.6 Analytics endpoints: consultation stats by period/professional/specialty, notes generated/signed, time-saved estimate (configurable baseline, `estimate: true`), JSON+CSV export, `analytics:read` scope, aggregates-only tests
  - Not started.
- [ ] 5.7 Rate limiting per key (Redis) with 429 + Retry-After + quota headers
  - Not started.

## 6. M5 — Compliance hardening & beta readiness

- [x] 6.1 Consent enforcement mode (`consent_required` tenants block processing without attestation) + consent audit events
  - Note: the flag is per tenant, off by default, set with `scripts/create_tenant.py --consent-required`. Enforced at batch upload and at the stream handshake. Not built: recording who attested (beyond the API key), and revoking consent.
- [ ] 6.2 Erasure API: session + derived artifacts deletion with legal-hold check, ≤30-day physical completion, erasure audit trail
  - Not started.
- [ ] 6.3 PHI-free logging/telemetry: log scrubbing, contract tests asserting no clinical text in logs/errors
  - Partial. Logs carry error class names only, SQL parameters are hidden, and tests check audit, webhook, dead-letter and job-error text. Missing: a log-scrubbing filter and a test on actual log output.
- [ ] 6.4 Encryption verification: TLS-only ingress, at-rest encryption for DB/objects/queues, HTTPS-only webhook enforcement test
  - Partial. The HTTPS-only webhook test exists. TLS through Caddy is written but unverified (nothing deployed). No at-rest encryption for Postgres, MinIO or Redis beyond the host disk.
- [ ] 6.5 Security pass: dependency audit, authz fuzz of cross-tenant paths, WS auth abuse cases, secrets management review
  - Not started (only per-endpoint cross-tenant 404 tests from other tasks).
- [ ] 6.6 Load/latency validation: streaming session concurrency target, note ≤60 s SLO, webhook delivery SLO; capacity notes
  - Not started.
- [ ] 6.7 API documentation portal: published OpenAPI, integration guide (session lifecycle, streaming protocol, webhooks, template onboarding), sandbox tenant with synthetic fixtures
  - Partial. The integration guide covers the session lifecycle, streaming, transcripts, extraction, notes, templates, usage and webhooks; `openapi.json` is committed and served at `/docs`. Missing: a published portal and a sandbox tenant (the synthetic fixtures are development-only and refused in production).
- [ ] 6.8 Beta onboarding runbook + demo script against a live recorded consultation
  - Partial. The deploy runbook, the microphone demo page and a scripted pipeline demo exist. Missing: a client-facing onboarding runbook and a demo on a real recorded consultation.
- [ ] 6.9 Chile compliance mapping: consent wording, cross-border transfer safeguards for US processors (Anthropic/OpenAI), retention defaults reviewed against Ley 21.719 / 19.628 / 20.584 (input for legal review)
  - Not started.
