# Percival — Decision Brief: Blockers, AI Stack, Costs & Architecture

> Companion to the OpenSpec change `add-percival-platform` (`openspec/changes/add-percival-platform/`).
> Purpose: give you everything needed to unblock the project — the decisions only you can make,
> the recommended AI stack with real prices, the cost model per consultation, and the architecture.
> All prices in USD, verified July 2026; §0, §3, §4.1, §4.2 and §4.4 re-verified 2026-11-22. Sources at the bottom.

---

## 0. DECISIONS RECORDED — 2026-07-20, ASR revised 2026-07-30 (supersede the recommendations below where they differ)

| # | Decision | Outcome |
|---|----------|---------|
| B1 | ASR | ✅ **OpenAI only**, with the model for each role set in the model catalog (`docs/plans/2026-11-22-v1-plan.md` §3). **Updated 2026-11-22:** OpenAI retires `whisper-1` (batch) and `gpt-4o-mini-transcribe` (realtime) on **2027-02-26**; the successors are `gpt-transcribe` ($0.0045/min) and `gpt-live-transcribe` ($0.017/min). The successors ship as ready catalog profiles, but the defaults stay on the two retiring models until a funded key allows a live smoke test — the OpenAI account had no credits on 2026-11-22. Neither successor returns timestamps or confidence, so Percival derives segment timing itself and stores confidence only when a provider supplies it (delegated decision, reviewable). Deepgram was the original plan but dropped before implementation once the OpenAI Realtime transcription-only session path was proven live; no second vendor in the stack. (benchmark task 2.9 still gates beta) |
| B2 | First market | ✅ **Chile** — locale pack `es-CL` (ISP drug registry); compliance frame Ley 21.719 / 19.628 / 20.584 |
| B3 | Hosting | ✅ **Company VPS** (not AWS) — Docker Compose stack, TLS proxy, encrypted volumes, off-site backups. Replaces §4.3 AWS cost line: infra ≈ VPS cost only (~$20–80/mo) |
| B4 | Pricing unit | ✅ Per completed consultation (audio minutes tracked internally as guardrail) |
| B5 | AI-provider privacy | ✅ **Zero data retention** — Anthropic ZDR workspace + OpenAI ASR no-storage config |
| B6 | CIE-10 catalog | ⏸ Deferred — v1 defaults to public WHO Spanish tables / MINSAL-DEIS usage; revisit later |
| B7 | Identity | ✅ As recommended — tenant API keys + professional references; clients own end-user auth |
| B8 | Entity | ✅ **Lonco Biotech SpA** — Sebastián Tare + Juan Stecher |

Residual items to close before pilot: VPS specifics (provider/location, sizing, backup destination), Chilean legal review of consent wording + cross-border transfer to US processors (Anthropic/OpenAI), **Anthropic API key + ZDR workspace** (production LLM). Added 2026-11-22: confirm ZDR eligibility of the Claude 5.5 tiers when that workspace is provisioned, and finish the migration off `whisper-1` / `gpt-4o-mini-transcribe` before OpenAI's 2027-02-26 shutdown.

**Dev/testing AI resources on hand (2026-07-20):** Claude Code Max w/ OAuth = the development tool only (never a runtime credential); MiniMax subscription = dev LLM backend via its Anthropic-compatible endpoint (same adapter as production Anthropic, different base URL); OpenAI API key = batch-ASR fallback + secondary dev LLM backend. Pipeline plumbing, schemas, and provenance enforcement are validated on MiniMax/OpenAI; quality evals run on the production Claude models once the API key exists.

---

## 1. BLOCKERS — decisions you must make before development starts

Each has a recommendation so you can decide fast. **B1–B4 block M1 (first vertical slice); B5–B8 block later milestones.**

| # | Decision | Recommendation | Why | Blocks |
|---|----------|----------------|-----|--------|
| **B1** | **Primary ASR provider** | **Deepgram Nova-3** (streaming, multilingual) + **OpenAI gpt-4o-mini-transcribe** as batch fallback | Amazon Transcribe Medical is **English-only — ruled out**. Deepgram: real Spanish streaming, keyterm boosting for drug names, diarization, per-second billing, HIPAA-grade agreements available. Cheapest viable streaming option. Validated by benchmark task 2.9 before beta. | M1 — nothing transcribes without it |
| **B2** | **First target market / jurisdiction** | You decide: **Mexico** (competitor's turf, NOM-024) or **Chile** (Ley 19.628/21.719 privacy regime) or another. | Drives the first locale pack (drug brand names differ per country), the consent flow wording, and which lawyer we brief. The tech is multi-locale by design; the *first* market is a business call. | Locale pack content (task 2.7), compliance checklist (M5) |
| **B3** | **Cloud & region** | **AWS us-east-1** for MVP (cheapest, all services); revisit region pinning when first institutional client demands residency | No LatAm country currently *requires* in-country hosting for this data class, but institutions may contractually demand it. Design already supports per-tenant region routing later. | M0 infra setup |
| **B4** | **Pricing/metering unit** | **Per completed consultation** (like the competitor), with audio-minutes tracked internally as a guardrail (cap per consult, e.g. 90 min) | Simple for clients to predict; matches market convention (Denia sells consult bundles). Metering spec already records both. | Usage-metering granularity (task 5.5) |
| **B5** | **LLM data-processing agreement** | Sign Anthropic commercial terms; request **zero-data-retention** for the production workspace | We send PHI-bearing transcripts to the LLM. ZDR + our own audio non-retention = the strongest privacy story to sell. (Note: ZDR excludes Fable 5 — irrelevant, we don't need it.) Same exercise with Deepgram (they offer BAAs / no-storage configs). | Legal go-live; can develop with synthetic data meanwhile |
| **B6** | **CIE-10 catalog source** | Mexico's public **DGIS CIE-10 catalog** (free) if B2 = Mexico; WHO ICD-10 Spanish tables otherwise | Coding annotation needs a licensed/clean code table. Public catalogs are free; commercial terminology services (e.g. UMLS-derived) come later if clients demand deeper coding. | Task 3.7 |
| **B7** | **Professional identity at launch** | **Tenant API keys + professional references only** (no per-doctor login in the backend). Sign-off records the client-supplied professional reference. | Our clients (frontends/clinics) own user auth. Adding OIDC now doubles M0 scope for no first-customer value. Revisit when a client wants Percival-hosted identity. | Sign-off design (task 3.12) |
| **B8** | **Company entity / who signs contracts** | Needed before any pilot with a real clinic (DPAs, consent language, invoicing) | Not a technical blocker; flagging so it runs in parallel with development. | First pilot (M5) |

---

## 2. Design-feature decisions (confirm or veto — defaults already in the specs)

These are already specified; your veto changes the specs, silence means we build them as written.

1. **Audio non-retention by default** (`discard` mode): audio deleted the moment the transcript is final. Strong privacy pitch, lower storage cost, matches competitor. Tenants can opt into retention.
2. **Transcript = immutable ground truth**; notes/templates/diagnoses are regenerable projections with provenance spans. This is the trust feature — every field answers "where did the patient say that?"
3. **Real-time**: live *interim transcript* streams to the client during the consult; the structured note generates at consult end (≤60 s). We do **not** attempt live note-building in v1 (cost + complexity, no clear user value — the doctor is with the patient).
4. **Pre-diagnosis is a gated premium feature**, advisory-only, never auto-inserted into notes. Mirrors the competitor's Max tier and limits our liability surface.
5. **Client templates via JSON Schema + per-field descriptions**, filled by a validated mapping engine with honest `unmapped_fields`. Onboarding a new clinic format = configuration, not code.
6. **Webhooks as the primary async channel** (signed, retried); polling also available. Clients with in-house systems integrate either way.
7. **Deferred to post-v1** (proposed): agent-ensemble "high-assurance" verification tier, FHIR output, protocol-adherence scoring (the competitor's Vortex-style evaluation product), English locale, on-premise.

---

## 3. AI services: what we consume and why

### 3.1 Transcription (ASR) — the comparison

> **Superseded 2026-07-30, amended 2026-08-01:** the table below is the original 2026-07-20 analysis that recommended Deepgram. That plan was dropped before implementation — see B1 in §0. Actual build is **OpenAI only**: `whisper-1` batch ($0.006/min — the newer `gpt-transcribe` at $0.0045/min does NOT support verbose_json/word-segment timestamps, which transcript persistence requires, so the batch swap is deferred) + realtime targeting `gpt-live-transcribe` ($0.017/min, released 2026-07-28, replaces `gpt-4o-mini-transcribe` which we originally shipped). `gpt-live-transcribe` adds a native `keywords` field for drug-brand/literal-term boosting, which the locale packs will use instead of stuffing terms into the free-text prompt. Table kept for the original multi-vendor reasoning; Deepgram/AssemblyAI/Amazon rows are not in use.

> **Updated 2026-11-22:** `whisper-1`, `gpt-4o-transcribe`, `gpt-4o-mini-transcribe` and `gpt-4o-transcribe-diarize` are deprecated and shut down on **2027-02-26** (OpenAI deprecations page, notice 2026-08-26). The replacements are `gpt-transcribe` ($0.0045/min) and `gpt-live-transcribe` ($0.017/min); both prices are unchanged. OpenAI's guide says `timestamp_granularities[]` is supported only on `whisper-1` and names no successor for timestamps; `gpt-live-transcribe` returns no timestamps, speaker labels or confidence and, per the guide, has no server-side VAD. The "batch swap is deferred" position above is therefore reversed: batch moves to `gpt-transcribe` before the shutdown (a model-catalog switch, made once a live smoke test passes), and Percival derives segment timing itself.

| Provider | Streaming (es) | Price streaming | Price batch | Notes |
|---|---|---|---|---|
| **Deepgram Nova-3** (not used) | Yes, multilingual incl. Spanish | ~$0.0058/min (multilingual) – $0.0077/min | ~$0.0043/min | Keyterm prompting (boost drug names), diarization, per-second billing, self-hosted option later. Nova-3 Medical variant is English — we use standard Nova-3 + our locale-pack boosting |
| **AssemblyAI Universal** | Yes, multilingual incl. Spanish | $0.15/hr (=$0.0025/min) base; ~$0.22/hr with diarization etc.; Universal-3 Pro $0.45/hr | ~$0.15–0.37/hr | Cheapest headline rate; feature add-ons stack; strong quality — keep as the benchmark challenger |
| **OpenAI** ✅ actual (only vendor) | `gpt-live-transcribe` $0.017/min | `gpt-transcribe` $0.0045/min (`whisper-1` $0.006/min only until its 2027-02-26 shutdown) | — | Realtime: native `keywords` field for literal-term boosting (drug names); transcription-only sessions via ephemeral client secret; no timestamps, confidence or server VAD. Batch: `gpt-transcribe` takes `keywords` but returns no timestamps — see the 2026-11-22 note above |
| **Amazon Transcribe (standard)** | Yes (es-US/es-ES) | ~$0.024/min tier 1 | same | 4–8× pricier than Deepgram; no medical Spanish advantage |
| **Amazon Transcribe Medical** | — | — | — | **English (en-US) only → eliminated.** This is the incumbent product's blind spot and our accuracy opportunity |
| Self-hosted Whisper (fine-tuned) | Possible | GPU cost | GPU cost | Best long-term unit cost + control; deferred until volume justifies MLOps |

**Decision logic (original, 2026-07-20):** we need (a) real Spanish streaming, (b) vocabulary boosting for LatAm drug brand names, (c) diarization, (d) a privacy agreement. Only Deepgram and AssemblyAI check all four; Deepgram's keyterm boosting and per-second billing win the default slot. **What actually happened:** OpenAI's own Realtime API turned out to satisfy (a)/(b)/(d) once the transcription-only session type was implemented, and diarization (c) wasn't load-bearing enough to justify a second vendor/DPA — so OpenAI-only shipped instead. The **ASR adapter** (`ASRProvider` Protocol) keeps this swappable — the M1 benchmark (task 2.9: WER + drug-name accuracy on real Spanish consultation audio) is still the gate before beta, and adding a second vendor later costs one adapter implementation, not a rewrite.

### 3.2 Language models (clinical intelligence) — Anthropic Claude, tiered per stage

| Pipeline stage | Model | Price (in/out per MTok) | Why this tier |
|---|---|---|---|
| Non-clinical filtering, speaker roles, normalization | **Claude Haiku 5.5** (`claude-haiku-5-5`) | $0.10 / $0.50 (prompts up to 100K tokens) | Classification tasks; speed and cost matter, nuance doesn't. 10× cheaper than Haiku 4.5 ($1 / $5), which this row named until 2026-11-22 |
| Clinical extraction, note generation, template mapping | **Claude Sonnet 5.5** (`claude-sonnet-5-5`) | $2 / $10 | The workhorse: structured extraction with native structured outputs (schema-enforced JSON — our provenance validator needs this). Same price as Sonnet 5, whose $2 / $10 launch rate became permanent (the planned rise to $3 / $15 was cancelled). ZDR eligibility to reconfirm for this version |
| Pre-diagnosis (premium) | **Claude Opus 5.5** (`claude-opus-5-5`) | $4 / $20 | Differential diagnosis is the highest-stakes reasoning we sell; premium feature carries premium COGS and premium price. Cheaper than Opus 4.8 ($5 / $25) |

Cost levers already designed in: **prompt caching** (locale pack + prompt prefixes cached, reads at ~0.1×), **Batch API** (50% off for anything not latency-sensitive — e.g. re-processing, analytics), and per-stage model downgrades if quality allows. All behind the LLM adapter; provider-portable.

**Revised 2026-11-22:** tiers moved to the current same-tier models, and the stage→model mapping is now configuration, not code (see `docs/plans/2026-11-22-v1-plan.md`). Three API changes matter for the build: these models reject forced tool calls, so schema-valid output comes from structured outputs (`output_config.format`); they reject `temperature`/`top_p`/`top_k`; and thinking is adaptive (always on for Opus 5.5) and billed as output tokens, so the per-consult figures below are a floor until real usage is measured. Batch API is still −50%; cache reads are 0.05× on Sonnet 5.5 / Opus 5.5 and 0.1× on Haiku 5.5.

---

## 4. Cost model

### 4.1 Variable cost per consultation (the number that matters)

Assumptions: 20-minute consultation, Spanish speech ≈ 2,800 words ≈ ~6K tokens of transcript; prompts include schema + instructions.

| Component | Calculation | Cost |
|---|---|---|
| ASR streaming (OpenAI `gpt-live-transcribe`) | 20 min × $0.017 | **$0.34** |
| Filtering + roles (Haiku 5.5) | ~8K in / 1.5K out | **< $0.01** |
| Clinical extraction (Sonnet 5.5) | ~10K in / 3K out | **$0.05** |
| SOAP note (Sonnet 5.5) | ~8K in / 1.5K out | **$0.03** |
| One template output (Sonnet 5.5) | ~8K in / 1.5K out | **$0.03** |
| Infra amortized (compute, DB, storage, egress) | at modest volume | **~$0.03** |
| **Core total per consultation** | | **≈ $0.48** |
| Pre-diagnosis add-on (Opus 5.5, ~12K in / 3K out) | | **+ ~$0.11** |
| **Total with pre-diagnosis** | | **≈ $0.59** |

Sensitivity: a 40-min consult roughly doubles ASR and adds ~30% to LLM → ~$0.86 core. Thinking tokens are not in these figures; they bill as output, so measure real usage before treating the LLM lines as final. Caching + batch can take roughly another 10% off at volume — the LLM share is now small and ASR dominates.

> **Note (2026-07-30):** the `gpt-live-transcribe` swap raised ASR COGS from $0.12→$0.34/consult, pushing core total from ~$0.35→~$0.57. This is a real economic shift, not just a doc update — see §4.2 below, now stale in its own right.

> **Note (2026-11-22):** LLM prices fell. The classifier tier is 10× cheaper on Haiku 5.5, Sonnet stayed at $2/$10 instead of rising to $3/$15, and Opus 5.5 is $4/$20. That takes the LLM share from ~$0.20 to ~$0.11 and core total from ~$0.57 to ~$0.48. ASR ($0.34) is now ~70% of core COGS. Switching realtime to turn-committed `gpt-transcribe` ($0.09 per 20 min) would bring core to ≈ $0.23 (execution plan Phase B).

### 4.2 What this means commercially

The competitor sells ~80 consults for ~$30/mo ⇒ their *revenue* is ≈ **$0.37/consult** — now **below** our core COGS (was "right at it" under the old $0.35 estimate). Two implications:

1. **We should not fight them on B2C price.** As a B2B API, per-consult pricing of **$0.50–$1.50** (volume-tiered) is normal for infrastructure their product can't offer (custom formats, structured data, integration). At $1.00/consult, gross margin ≈ 52% core / 41% with pre-diagnosis (was 43%/29% before the 2026-11-22 LLM price update, and 65%/50% under the pre-2026-07-30 ASR estimate). At the investor memo's $0.75/consult (see there), margin is ≈ 36% core / 21% with pre-diagnosis — positive but thin, so the repricing question stays open and is the founders' call. (An earlier version of this sentence said $0.75 sat below core COGS; it did not, at $0.57 or now.)
2. **Pre-diagnosis must be priced as premium** (it is in the specs — entitlement-gated), because it roughly doubles the LLM cost of a consultation (≈ $0.11 on top of ≈ $0.11).

### 4.3 Fixed costs

**Infrastructure (monthly):**

| Phase | Setup | Est. monthly |
|---|---|---|
| Development | Docker Compose local (Postgres, Redis, MinIO) | **~$0** |
| MVP production (AWS) | 2× small Fargate/ECS tasks, RDS Postgres (small), ElastiCache Redis (small), S3 (tiny — we discard audio), ALB, CloudWatch | **$250–400** |
| Beta with ~10 clinic tenants | scale app + DB one notch, add staging env | **$500–800** |

**Development (effort, not cash — you + Claude Code):**

| Milestone | Content | Estimate |
|---|---|---|
| M0 | Platform skeleton: tenants, auth, queue, webhooks, audit | 3–4 weeks |
| M1 | Ingestion + transcription slice, ASR benchmark | 3–4 weeks |
| M2 | Extraction + notes + sign-off | 3–4 weeks |
| M3 | Template engine (the differentiator) | 2–3 weeks |
| M4 | Pre-diagnosis + analytics + metering | 2 weeks |
| M5 | Compliance hardening, docs, beta | 2–3 weeks |
| **Total to beta** | | **≈ 3.5–4.5 months** solo; ~2.5 months with a second dev |

**Other one-time/dev-phase cash:** AI API credits during development & benchmarking ~$200–500; legal review of consent/DPA per target country ~$1–3K (market-dependent); domain/misc ~$100.

---

### 4.4 Running cost of v1 (recorded 2026-07-20, VPS deployment)

Fixed: ~**$5–10/mo** (VPS already owned; TLS free; off-site backups ~$1–5; monitoring self-hosted). No new subscriptions — Anthropic/OpenAI are pay-as-you-go, MiniMax already paid.

Variable per 20-min consult on production models: ASR ~$0.34 (OpenAI `gpt-live-transcribe`, no vendor signup credit this time — Deepgram's $200 credit no longer applies since Deepgram isn't in the stack) + LLM core ~$0.11 (Haiku 5.5 / Sonnet 5.5, re-verified 2026-11-22; excludes thinking tokens) + optional pre-diagnosis ~$0.11 (Opus 5.5).

Table recomputed 2026-11-22 as volume × API spend ($0.45 core, $0.56 with pre-diagnosis) plus the fixed cost above; the earlier rows still assumed a Deepgram signup credit.

| Phase | Volume/mo | Monthly running cost |
|---|---|---|
| Dev/testing (synthetic, MiniMax + OpenAI) | ~0 | ~$5–20 |
| Pilot (1 clinic) | 300 | ~$140–145 core; ~$175–180 with pre-diagnosis on all |
| Early beta | 1,000 | ~$455–460 core; ~$565–570 with pre-diagnosis on all |
| Growth | 2,000 | ~$905–910 core; ~$1,125–1,130 with pre-diagnosis on all |

At $1/consult pricing, unit margin ≈ 52% and there is no fixed-cost volume threshold to cross. One-time cash before pilot: Anthropic credit top-up (~$25–50) and the legal review (~$1–3K).

## 5. Architecture

### 5.1 System diagram

```mermaid
flowchart TB
    subgraph Clients
        FE["Our frontend"]
        TP["Telehealth platforms"]
        CL["Clinic in-house systems"]
    end

    subgraph API["API Layer — FastAPI /v1"]
        REST["REST endpoints"]
        WS["WebSocket: live audio in, interim transcript out"]
        WH["Webhook dispatcher (HMAC, retries)"]
        AUTH["API-key auth · tenant scoping · rate limits · idempotency"]
    end

    subgraph Pipeline["Processing pipeline — queued, idempotent stages"]
        ING["Audio ingestion<br/>(sessions, resume, transient buffer w/ TTL)"]
        ASR["Transcription<br/>ASR adapter: OpenAI gpt-live-transcribe · gpt-transcribe<br/>+ locale packs (drug vocab boost)"]
        PROC["Transcript processing<br/>normalize · speaker roles · non-clinical filter<br/>(Claude Haiku)"]
        EXT["Clinical extraction<br/>canonical model + provenance spans + CIE-10<br/>(Claude Sonnet, structured outputs)"]
        NOTE["Note generation<br/>SOAP + specialty lenses · edit · sign-off"]
        DX["Pre-diagnosis (premium)<br/>differentials + red flags<br/>(Claude Opus)"]
        TPL["Template engine<br/>tenant JSON Schema + field descriptions<br/>→ validated client-format output"]
    end

    subgraph Data
        PG[("PostgreSQL<br/>multi-tenant, RLS")]
        RD[("Redis<br/>queue · rate limits · idempotency")]
        S3[("S3<br/>transient audio (TTL) · artifacts")]
        AUD[("Append-only audit log")]
    end

    Clients -->|"REST + WS"| API
    API --> ING --> ASR --> PROC --> EXT
    EXT --> NOTE
    EXT --> DX
    EXT --> TPL
    NOTE --> TPL
    Pipeline --- PG
    Pipeline --- RD
    ING --- S3
    Pipeline --- AUD
    WH -->|"session.completed · note.generated · output.ready"| Clients
```

### 5.2 The five structural decisions (full rationale in `design.md`)

1. **Event-driven stages over a queue** — each stage (transcribe → process → extract → project) is independently retryable and re-runnable; stage completion events drive webhooks. No client ever waits on an LLM inside an HTTP request.
2. **Star topology around the canonical clinical model** — notes, diagnoses, and client templates are all projections of one structured extraction, never chained off each other's prose. This is what makes "give us your format, we fill it" reliable.
3. **Provenance enforced by schema, not by prompt** — every extracted field is `{value, spans, confidence, flags}`; LLM calls go through structured outputs that *require* spans; a validator drops unsupported fields. Trust survives model upgrades.
4. **Adapters for ASR and LLM** — provider choice is config, benchmarks decide, switching is one adapter.
5. **Non-retention by architecture** — transient audio buffer with storage-lifecycle TTL *plus* explicit deletion on finalization, both audit-logged. "We never keep your audio" is provable, not a promise.

### 5.3 Trust boundaries

- PHI enters at the WS/upload edge → encrypted in transit (TLS) and at rest (AES-256 class).
- Third parties that see PHI: ASR provider (audio, transient) and LLM provider (transcript text) — both under DPAs/ZDR (blocker B5). Nothing else leaves.
- Tenant isolation: `tenant_id` on every row + repository-layer enforcement + Postgres RLS + 404-not-403 semantics + CI cross-tenant tests.
- Logs/telemetry are PHI-free by contract test.

---

## 6. What I need from you (summary)

Answer these and development can start the same day:

1. **B1** — approve Deepgram + OpenAI-fallback as the starting ASR pair (benchmark still gates beta)?
2. **B2** — first market: Mexico, Chile, or other?
3. **B3** — AWS us-east-1 for MVP: yes/no?
4. **B4** — per-consultation pricing unit: yes/no?
5. Any vetoes on the design-feature defaults in §2?

B5–B8 can be worked in parallel once these are set.

---

## Sources

- Deepgram pricing: [deepgram.com/pricing](https://deepgram.com/pricing), [Nova-3 pricing breakdown](https://convertaudiototext.com/blog/deepgram-nova-3-explained), [Nova-3 announcement (multilingual streaming)](https://deepgram.com/learn/introducing-nova-3-speech-to-text-api)
- AssemblyAI pricing: [assemblyai.com/pricing](https://www.assemblyai.com/pricing), [streaming product page](https://www.assemblyai.com/products/streaming-speech-to-text), [real-cost analysis](https://brasstranscripts.com/blog/assemblyai-pricing-per-minute-2025-real-costs)
- Amazon Transcribe Medical language support (en-US only): [AWS API reference — MedicalTranscriptionSetting](https://docs.aws.amazon.com/transcribe/latest/APIReference/API_MedicalTranscriptionSetting.html), [AWS Transcribe FAQs](https://aws.amazon.com/transcribe/faqs/)
- OpenAI transcription pricing: [openai pricing](https://developers.openai.com/api/docs/pricing), [2026 cost breakdown](https://diyai.io/ai-tools/speech-to-text/openai-whisper-api-pricing-2026/), [costgoat summary](https://costgoat.com/pricing/openai-transcription)
- Anthropic Claude pricing: [platform.claude.com/docs/en/about-claude/pricing](https://platform.claude.com/docs/en/about-claude/pricing) (re-verified 2026-11-22: Haiku 5.5 $0.10/$0.50 up to 100K-token prompts; Sonnet 5.5 and Sonnet 5 $2/$10; Opus 5.5 $4/$20; Opus 4.8 $5/$25; Haiku 4.5 $1/$5; Batch API −50%; cache reads 0.05× on Sonnet 5.5 / Opus 5.5, 0.1× otherwise)
- OpenAI ASR models, re-verified 2026-11-22: [deprecations](https://developers.openai.com/api/docs/deprecations), [gpt-transcribe](https://developers.openai.com/api/docs/models/gpt-transcribe), [gpt-live-transcribe](https://developers.openai.com/api/docs/models/gpt-live-transcribe), [speech-to-text guide](https://developers.openai.com/api/docs/guides/speech-to-text), [realtime transcription guide](https://developers.openai.com/api/docs/guides/realtime-transcription)
