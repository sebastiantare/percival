# Proposal: add-percival-platform

## Why

Physicians in LatAm spend ~40% of clinical time on documentation. Existing AI scribes (e.g. Denia Health, analyzed in `docs/competitor-analysis-denia-health.md`) prove the market but are closed consumer apps whose output escapes only by copy-paste. There is no API-first platform that transcribes consultations, extracts structured clinical data with provenance, and returns it **in the client's own report/form format**. Percival fills that gap: a flexible, multi-tenant backend that our frontends and third-party clinic systems consume.

## What Changes

- Greenfield build of the Percival backend platform (nothing exists yet).
- Consultation session lifecycle: create → stream or upload audio → transcribe → process → generate outputs → professional review/sign-off.
- Real-time (WebSocket) and batch (file upload) audio ingestion, resilient to disconnects.
- Provider-agnostic ASR with Spanish-first medical vocabulary and speaker diarization.
- Transcript stored as immutable ground truth; segments addressable so every downstream artifact carries provenance spans (traceability).
- Transcript processing: normalization, speaker-role inference, non-clinical chatter filtering.
- Clinical extraction into a canonical structured representation (symptoms, vitals, meds with dosage, allergies, history, findings, plan; coded where possible with CIE-10/ICD-10).
- Clinical note generation: SOAP by default, specialty lenses (e.g. gastroenterology, surgical/post-op, emergency), regenerable from the same transcript; editable; sign-off state machine.
- Pre-diagnosis clinical decision support: differential diagnoses with evidence for/against and suggested confirmatory tests, plus red-flag alerts. Advisory only, opt-in per tenant.
- Client-defined output templates: tenants register their form/report schema; Percival maps consultation data into that exact format (JSON first; FHIR/PDF-oriented layouts later).
- Multi-tenant API platform: API-key auth, tenant configuration, webhooks for async results, rate limiting, per-consultation usage metering.
- Compliance layer: patient-consent tracking, configurable audio non-retention (transcribe-and-discard), encryption, audit logging.
- Analytics endpoints: per-tenant/per-professional consult counts, time-saved estimates, specialty breakdowns (the "clinic panel" as an API).

## Capabilities

### New Capabilities
- `audio-ingestion`: consultation sessions; real-time audio streaming and batch upload; disconnect resilience; audio format handling.
- `transcription`: provider-agnostic ASR; Spanish medical accuracy; diarization; noise robustness; streaming + batch modes.
- `transcript-processing`: immutable ground-truth transcript with addressable segments; normalization; speaker-role inference; non-clinical filtering.
- `clinical-extraction`: canonical structured clinical data model extracted from the transcript, with provenance spans and coding (CIE-10/ICD-10).
- `note-generation`: structured clinical notes (SOAP + specialty formats), regeneration, editing, professional sign-off.
- `pre-diagnosis`: differential diagnosis suggestions (for/against/tests), red-flag alerts; advisory-only guardrails.
- `output-templates`: tenant-defined output schemas and the mapping engine that fills them from consultation data.
- `api-platform`: multi-tenancy, authentication, webhooks, rate limiting, usage metering, versioned REST/WS API surface.
- `compliance-security`: consent tracking, audio retention policy, encryption, audit trail, data lifecycle.
- `admin-analytics`: usage and time-saved statistics per tenant/professional/specialty.

### Modified Capabilities
(none — greenfield project)

## Impact

- New codebase: Python 3.12 / FastAPI / Pydantic v2, PostgreSQL, Redis, S3-compatible storage (MinIO).
- External dependencies: ASR (Deepgram Nova-3 primary; OpenAI gpt-4o-mini-transcribe/Whisper batch fallback), LLM (Anthropic Claude, zero-data-retention workspace) — all behind adapters.
- New public API surface (REST + WebSocket + webhooks) that our frontend and third-party clients will build against; versioned from day one.
- Deployment target: company VPS (Docker Compose stack behind TLS reverse proxy); cloud migration path kept open.
- Handles PHI: infrastructure and processes must meet Chilean health-data protection norms first — Ley 21.719 (data protection, fully in force Dec 2026) / Ley 19.628 and Ley 20.584 (patient rights & clinical records) — extensible to other LatAm jurisdictions.

## Non-goals

- Being an EHR/expediente clínico: no patient master records, no longitudinal medical charts, no imaging storage. We are a documentation/extraction layer.
- Building the frontend apps themselves (they are separate consumers of this API).
- Autonomous diagnosis or treatment decisions — output is always advisory and requires professional sign-off.
- Billing/payments processing (we meter usage; invoicing is out of scope for now).
- English or non-Spanish locales in the first release (architecture allows them later).
- On-premise deployment (cloud multi-tenant first).
