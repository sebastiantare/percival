# Design: add-percival-platform

## Context

Greenfield build. The proposal defines ten capabilities forming a pipeline platform: audio in → transcript (ground truth) → extraction (canonical clinical model) → projections (notes, pre-diagnosis, client templates), wrapped by a multi-tenant API with compliance guarantees. The competitive reference (Denia Health, see `docs/competitor-analysis-denia-health.md`) validates the UX and value props; our differentiation is being API-first with client-defined output formats.

Constraints that shape everything: PHI handling (consent, audio non-retention, audit), provenance on every generated fact, Spanish-first medical accuracy, and pay-per-consultation economics (LLM/ASR cost per session must stay well under price per consultation).

## Goals / Non-Goals

**Goals:**
- One coherent data model where the transcript is immutable ground truth and every downstream artifact is a versioned, regenerable projection with provenance.
- Provider independence for both ASR and LLM from day one (adapters), so cost/quality can be tuned per tenant without API changes.
- A template/mapping engine good enough that onboarding a new client format is configuration, not code.
- An API surface (REST + WS + webhooks) our own frontend can be built on — we are customer zero.

**Non-Goals:**
- EHR features (patient charts, scheduling, imaging), billing/invoicing, frontend apps, on-prem deployment, non-Spanish locales at launch, formal certifications (HIPAA/SOC2) at launch — controls are designed to make certification feasible later.

## Decisions

### D1. Pipeline as event-driven stages over a job queue
Session processing runs as discrete, idempotent stages (`transcribe → process → extract → project`) coordinated by a queue (Redis-backed at first: ARQ or Celery), each stage persisting a versioned artifact and emitting domain events that drive webhooks.
**Why:** stages fail independently (LLM timeouts, ASR hiccups) and must be retryable and re-runnable per the specs' regeneration requirements; events map 1:1 to webhook notifications.
**Alternative considered:** a synchronous request that does everything — simpler, but couples client latency to LLM latency and makes partial retry impossible.

### D2. Canonical clinical model as the hub (star topology, not chained prose)
Notes, pre-diagnosis, and template outputs are all generated from the structured extraction (plus transcript access for narrative fields), never from each other.
**Why:** one place to enforce grounding/provenance; template mapping becomes structured-to-structured (reliable, validatable) instead of prose-to-form; specialty lenses and client formats are cheap projections.
**Alternative:** generate the note first and derive everything from it — how scribes without an API think; loses machine-readable fidelity and makes template filling a second extraction problem.

### D3. Provenance as segment-ID spans, enforced by schema
Transcript segments get stable ULIDs. Every extracted field is `{value, spans: [segment_id...], confidence, flags}`; LLM extraction is forced through tool/structured-output schemas that require spans, and a post-validation step drops any field whose spans don't exist or whose value has no lexical/semantic support in the cited segments.
**Why:** provenance is our trust feature; making it structurally mandatory (not prompt-encouraged) is the only way it survives model drift.

### D4. ASR (revised 2026-07-30, updated 2026-11-22): OpenAI only — model per role set in the model catalog (D12), no second vendor
**Why:** Deepgram was the original plan (2026-07-20) but was dropped before implementation — once the OpenAI Realtime API's transcription-only session type was proven live (ephemeral client-secret handshake, see `asr/openai_realtime.py`), a second ASR vendor added integration/compliance surface (a second DPA, a second no-storage config) without a clear accuracy or cost win over OpenAI's own realtime path. As of 2026-07-28 OpenAI replaced the model family we'd targeted: realtime moves `gpt-4o-mini-transcribe` → **`gpt-live-transcribe`** ($0.017/min, purpose-built for streaming transcription sessions). Batch stays on **`whisper-1`** for now — the newer `gpt-transcribe` ($0.0045/min, more accurate) does NOT support `verbose_json`/`timestamp_granularities` (verified 2026-08-01 against the speech-to-text guide), and per-segment/per-word timestamps are a hard requirement of transcript persistence (task 2.8); revisit when OpenAI adds timestamps, and evaluate `gpt-4o-transcribe-diarize` (speaker labels + segment timing, but no prompt/keywords boosting) in the task 2.9 benchmark. Both new models add a native `keywords` field for literal terms (drug brand names) separate from free-text `prompt` — this replaces the locale-pack boost-prompt workaround that caused a real hallucination bug in testing (the old approach stuffed the drug-brand list into `prompt`, which the model sometimes echoed back as if spoken). The `ASRProvider` Protocol adapter interface (`transcribe_file()`, streaming bridge) keeps this swappable if a second vendor is ever justified; the M1 accuracy benchmark on Spanish medical audio (task 2.9) remains the gate before beta.
**Update 2026-11-22:** OpenAI deprecated `whisper-1`, `gpt-4o-transcribe`, `gpt-4o-mini-transcribe` and `gpt-4o-transcribe-diarize`; all shut down on 2027-02-26. The successors are `gpt-transcribe` (batch, or committed-turn realtime, $0.0045/min) and `gpt-live-transcribe` (realtime, $0.017/min). Neither returns timestamps or confidence — OpenAI's guide documents `timestamp_granularities[]` for `whisper-1` only and names no successor — and `gpt-live-transcribe` has no server-side VAD per its guide. This supersedes the "batch stays on `whisper-1`" sentence above. Consequences, decided 2026-11-22 under delegated authority: (1) ASR models are selected per role (`asr.batch`, `asr.realtime`) from the model catalog and adapters branch on declared capabilities, never on model names (D12); (2) Percival derives segment timing itself when the provider gives none and records a `timing_source` on each transcript (`provider`, `audio_clock`, `estimated`); (3) confidence is stored only when the provider supplies it, so `needs_review` also draws on extraction-level confidence and the grounding validator (D3); (4) default roles stay on the last live-verified models (`whisper-1`, `gpt-4o-mini-transcribe`) until a funded key allows a smoke test of the successors, and the switch must happen before 2027-02-26.
**Alternative:** self-hosted fine-tuned Whisper — best long-term accuracy/cost, deferred until volume justifies MLOps. Deepgram remains a fallback option if OpenAI-only accuracy or reliability proves insufficient at the M1 benchmark.

### D5. LLM: Anthropic Claude via a thin adapter; per-stage model tiers
Extraction and note generation use a high-quality model; classification tasks (non-clinical filtering, speaker roles) use a fast/cheap model. All calls are structured-output (schema-constrained through the provider's structured-output mode; current Claude models reject sampling parameters such as `temperature`, so consistency comes from the schema and a fixed `effort`), with per-stage prompt versioning stored alongside artifact versions (an artifact records which prompt+model produced it).
**Why:** cost control per consultation and reproducibility/auditability of generations. Tiers (decided 2026-07-20, moved to the same-tier successors 2026-11-22): Haiku 5.5 for classification stages, Sonnet 5.5 for extraction/notes/templates, Opus 5.5 for pre-diagnosis — each a catalog entry, not a code constant (D12). These models reject forced tool calls, so the adapter uses structured outputs; thinking is adaptive and billed as output, so token usage is stored with every artifact. The production workspace runs under Anthropic zero-data-retention; OpenAI ASR sessions are configured no-storage — the ZDR posture is part of the product's privacy story.

**Environment strategy (2026-07-20):** the adapter ships with two backends — an Anthropic-compatible backend (configurable base URL: Anthropic API in production; MiniMax's Anthropic-compatible endpoint in dev, covered by the existing subscription) and an OpenAI backend (existing API key; also useful for structured-output parity testing). Dev/testing runs on MiniMax + OpenAI; production switches to Anthropic with an API key + ZDR workspace (provisioning is a pre-pilot action item). Claude Code Max (OAuth) is the development tool only — the runtime never uses consumer-subscription credentials. Quality evals (extraction fidelity, note quality) are only meaningful on the production models; dev models validate plumbing, schemas, and provenance enforcement.

### D6. Multi-tenancy: single database, `tenant_id` on every row, enforced in the data layer
Repository layer (`TenantScopedRepository`) requires tenant context for every query — created via `.create(session, tenant_id, model)`, which sets the `percival.tenant_id` session-local GUC via `set_config(..., true)` before returning, so RLS enforcement is inseparable from repository use. Postgres RLS (`ENABLE` + `FORCE ROW LEVEL SECURITY`, policy `tenant_id = current_setting('percival.tenant_id', true)`) is the second wall on top of application-level filtering; `current_setting(..., true)` returns NULL when unset, so an unset GUC fails closed (denies all rows) rather than failing open. RLS requires the app's Postgres role to be a plain role, not superuser — superusers and, without FORCE, table owners bypass RLS entirely (a real gotcha hit during implementation: the dev role was initially created as SUPERUSER for convenience, which silently made RLS a no-op). Object storage keys are tenant-prefixed with per-tenant encryption contexts.
**Exception — the `api_keys` table is deliberately NOT RLS-protected.** `authenticate()` looks up a key by hash *before* any tenant is known — RLS needs the tenant GUC set first, which is exactly the information authentication is trying to produce. Applying RLS there would require a second, RLS-bypassing database role just for that one lookup, adding real infrastructure complexity to solve a problem that application-level filtering (plus the unique index on `key_hash`) already handles correctly for this specific table. RLS is the right tool for business resources accessed *after* tenant context is established (sessions, transcripts, notes, templates, from M1 onward) — not for the identity table that establishes it. See the docstring on `percival.platform.models.ApiKey`.
**Why (single DB):** operational simplicity at our scale; RLS gives a second wall. Schema-per-tenant rejected as migration-painful; database-per-tenant deferred to when a large institution demands it (the design leaves room: tenant → connection routing).

### D7. Audio handling honors non-retention by architecture
Streamed audio chunks go to a transient encrypted buffer (object storage under a `transient/` prefix with a TTL lifecycle rule) used only for ASR retries; under the default `discard` policy the buffer is deleted on transcript finalization (plus TTL as backstop). Retained audio (opt-in) lives under a separate prefix with tenant-configured expiry.
**Why:** "we never keep your audio" must be provable — deletion by explicit act *and* by storage lifecycle, both audit-logged.

### D8. Template engine: JSON Schema + per-field semantic descriptions → LLM field-mapper with hard validation
Mapping runs per field-group: the mapper receives the canonical extraction plus the template's field descriptions and returns field values with spans; output is validated against the tenant's JSON Schema; failures retry once with the validator's errors, then surface as `unmapped_fields`.
**Why:** deterministic where possible (typed fields copied straight from the canonical model), LLM only where semantics require it (narrative fields, client-specific groupings); the schema validation gate guarantees we never return a malformed client document.
**Alternative:** hand-written mapping DSL per client — predictable but turns every onboarding into an engineering project, killing the business model.

### D9. API: FastAPI, `/v1`, resource-oriented REST + one WS endpoint per live session; webhooks with HMAC + retries
OpenAPI generated from code and treated as a published contract (CI diff check against additive-only rule). Idempotency keys stored in Redis with a 24h window.

### D10. Deployment (decided): company VPS running the Docker Compose stack
App containers, PostgreSQL, Redis, and MinIO run on Lonco Biotech's VPS behind a TLS-terminating reverse proxy (Caddy or nginx); encrypted volumes; automated off-site encrypted backups; deploys via compose + CI.
**Why:** near-zero fixed cost at MVP scale and full control over where PHI lives. The stack is already containerized, so migrating to a cloud (when an institutional client demands residency guarantees or scale requires it) is a re-hosting exercise, not a rewrite.
**Trade-off:** single-node availability — accepted for beta; mitigated by backups, health monitoring, and the documented migration path.

### D11. Repo layout: single service (modular monolith) with capability-aligned packages
`percival/` packages: `ingestion`, `transcription`, `processing`, `extraction`, `notes`, `prediagnosis`, `templates`, `platform` (tenants/auth/webhooks/metering), `compliance` (consent/audit/retention), `analytics`. Strict import direction (pipeline stages depend on `platform`/`compliance`, never sideways into each other's internals).
**Why:** one deployable keeps early iteration fast; package boundaries mirror the specs so a later service split follows the same seams.

### D12. Model catalog (added 2026-11-22): every AI model is a configuration entry
Pipeline code asks for a role (`asr.batch`, `asr.realtime`, `llm.classifier`, `llm.extractor`, `llm.notes`, `llm.templates`, `llm.prediagnosis`) and receives a ready adapter. A catalog file (`aimodels/default_models.toml`, replaceable with `PERCIVAL_MODELS_FILE`, individual roles overridable with `PERCIVAL_MODEL_ROLES`) maps each role to a profile that declares the provider, the model id, its capabilities (timestamps, confidence, turn detection, keyword boosting, structured-output mode, sampling support) and its price. Adapters branch on those capabilities, never on a model name; no model id appears in pipeline code, and a test enforces it. The catalog is validated at startup, a profile close to its announced retirement date logs a warning, and `scripts/smoke_models.py` makes one short live call per role before a switch goes live.
**Why:** OpenAI retired four transcription models with six months' notice and their successors behave differently (D4). Swapping a model must be an edit to one file plus a smoke test, and a new provider must be one adapter plus one registry entry.
**Alternative:** per-stage model settings in environment variables (what the code had) — fine for a model id, but it cannot express that a replacement model lacks timestamps or server-side VAD, which is exactly what changed.

## Risks / Trade-offs

- [Spanish medical ASR accuracy below expectations] → locale-pack vocabulary boosting, provider benchmarking (M1) as a gate before beta, human-review flags (`low_confidence`) throughout, fine-tuned Whisper as the escalation path.
- [LLM hallucination in extraction/templates] → structured outputs with mandatory spans (D3), grounding validator, `unmapped_fields` honesty rule, professional sign-off as final gate.
- [A vendor retires or changes a model we depend on] → model catalog (D12): roles resolve to profiles with declared capabilities, announced retirement dates warn at startup, and a smoke-test script gates every switch.
- [Cost per consultation exceeds pricing headroom] → per-stage model tiering (D5), usage metering from day one to observe real costs, caching of locale/terminology contexts.
- [Regulatory exposure across LatAm jurisdictions] → consent + audit + erasure designed in (not bolted on); legal review per target country before commercial launch; audio non-retention default shrinks the risk surface.
- [Single-DB multi-tenancy leak] → tenant-scoped repository layer + Postgres RLS + 404-not-403 semantics + cross-tenant access tests in CI.
- [WebSocket reliability on poor clinic networks] → sequence-numbered chunks, client resume protocol, idle-timeout finalization so partial consultations still yield notes.
- [Single-VPS deployment: node failure or disk loss] → encrypted off-site backups with restore drills, container health monitoring, infrastructure-as-code so the stack can be rebuilt on a fresh host quickly; cloud migration path documented (D10).
- [Cross-border PHI transfer (Chilean data → US-based ASR/LLM processors)] → ZDR/no-storage configurations, explicit consent language covering processors, DPAs with Anthropic/OpenAI; item for the Chilean legal review before commercial launch.

## Migration Plan

Greenfield: no migration. Delivery is phased (see tasks.md): M0 skeleton/platform → M1 transcription vertical slice → M2 extraction+notes → M3 templates → M4 pre-diagnosis+analytics → M5 hardening/beta. Each milestone ends with the API deployable and demo-able against real recorded audio (we already have `asrOutput.json`-style material for fixtures).

## Resolved Decisions (2026-07-20)

- ASR: OpenAI only (D4, revised 2026-07-30; the 2026-07-20 decision was Deepgram Nova-3 primary + OpenAI batch fallback).
- First market: Chile — locale pack es-CL, compliance frame Ley 21.719 / 19.628 / 20.584.
- Hosting: company VPS, Docker Compose stack (D10).
- Pricing/metering unit: per completed consultation (audio minutes tracked internally as guardrail).
- AI-provider privacy posture: Anthropic zero-data-retention workspace; OpenAI ASR no-storage (originally Deepgram no-storage).
- Identity: tenant API keys + professional references only at launch; clients own end-user auth.
- Entity: Lonco Biotech SpA (Sebastián Tare, Juan Stecher).

## Open Questions

- CIE-10 catalog source for coding annotations — default to the public WHO Spanish tables / MINSAL-DEIS usage in Chile for v1; revisit licensed terminology services if clients demand deeper coding.
- VPS specifics: provider/location, sizing, backup destination — needed before M0 task 1.11.
- Chilean legal review timing (consent wording, cross-border transfer safeguards) — must complete before first real-patient pilot.
- Whether the agent-ensemble consensus tier (competitor's simulation-evaluation pattern) is worth productizing in v1 or parked as roadmap.
