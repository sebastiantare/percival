# Percival — Decision Brief: Blockers, AI Stack, Costs & Architecture

> Companion to the OpenSpec change `add-percival-platform` (`openspec/changes/add-percival-platform/`).
> Purpose: give you everything needed to unblock the project — the decisions only you can make,
> the recommended AI stack with real prices, the cost model per consultation, and the architecture.
> All prices in USD, verified July 2026. Sources at the bottom.

---

## 0. DECISIONS RECORDED — 2026-07-20 (supersede the recommendations below where they differ)

| # | Decision | Outcome |
|---|----------|---------|
| B1 | ASR | ✅ **Deepgram Nova-3** primary + **OpenAI** batch fallback (benchmark task 2.9 still gates beta) |
| B2 | First market | ✅ **Chile** — locale pack `es-CL` (ISP drug registry); compliance frame Ley 21.719 / 19.628 / 20.584 |
| B3 | Hosting | ✅ **Company VPS** (not AWS) — Docker Compose stack, TLS proxy, encrypted volumes, off-site backups. Replaces §4.3 AWS cost line: infra ≈ VPS cost only (~$20–80/mo) |
| B4 | Pricing unit | ✅ Per completed consultation (audio minutes tracked internally as guardrail) |
| B5 | AI-provider privacy | ✅ **Zero data retention** — Anthropic ZDR workspace + Deepgram no-storage config |
| B6 | CIE-10 catalog | ⏸ Deferred — v1 defaults to public WHO Spanish tables / MINSAL-DEIS usage; revisit later |
| B7 | Identity | ✅ As recommended — tenant API keys + professional references; clients own end-user auth |
| B8 | Entity | ✅ **Lonco Biotech SpA** — Sebastián Tare + Juan Stecher |

Residual items to close before pilot: VPS specifics (provider/location, sizing, backup destination), Chilean legal review of consent wording + cross-border transfer to US processors (Deepgram/Anthropic/OpenAI), **Anthropic API key + ZDR workspace** (production LLM), **Deepgram account signup** (new accounts get ~$200 free credit — covers all dev + the M1 benchmark).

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

| Provider | Streaming (es) | Price streaming | Price batch | Notes |
|---|---|---|---|---|
| **Deepgram Nova-3** ✅ recommended | Yes, multilingual incl. Spanish | ~$0.0058/min (multilingual) – $0.0077/min | ~$0.0043/min | Keyterm prompting (boost drug names), diarization, per-second billing, self-hosted option later. Nova-3 Medical variant is English — we use standard Nova-3 + our locale-pack boosting |
| **AssemblyAI Universal** | Yes, multilingual incl. Spanish | $0.15/hr (=$0.0025/min) base; ~$0.22/hr with diarization etc.; Universal-3 Pro $0.45/hr | ~$0.15–0.37/hr | Cheapest headline rate; feature add-ons stack; strong quality — keep as the benchmark challenger |
| **OpenAI gpt-4o-transcribe** | Realtime variant ~$0.017/min | $0.006/min (batch-ish REST); mini: $0.003/min | same | Great accuracy, weak streaming ergonomics for our use; ideal **batch fallback** |
| **Amazon Transcribe (standard)** | Yes (es-US/es-ES) | ~$0.024/min tier 1 | same | 4–8× pricier than Deepgram; no medical Spanish advantage |
| **Amazon Transcribe Medical** | — | — | — | **English (en-US) only → eliminated.** This is the incumbent product's blind spot and our accuracy opportunity |
| Self-hosted Whisper (fine-tuned) | Possible | GPU cost | GPU cost | Best long-term unit cost + control; deferred until volume justifies MLOps |

**Decision logic:** we need (a) real Spanish streaming, (b) vocabulary boosting for LatAm drug brand names, (c) diarization, (d) a privacy agreement. Only Deepgram and AssemblyAI check all four; Deepgram's keyterm boosting and per-second billing win the default slot. The **ASR adapter** in the architecture makes this swappable — the M1 benchmark (task 2.9: WER + drug-name accuracy on real Spanish consultation audio) is the final gate, and switching later costs one adapter implementation, not a rewrite.

### 3.2 Language models (clinical intelligence) — Anthropic Claude, tiered per stage

| Pipeline stage | Model | Price (in/out per MTok) | Why this tier |
|---|---|---|---|
| Non-clinical filtering, speaker roles, normalization | **Claude Haiku 4.5** | $1 / $5 | Classification tasks; speed and cost matter, nuance doesn't |
| Clinical extraction, note generation, template mapping | **Claude Sonnet 5** | $3 / $15 (intro **$2 / $10** through 2026-08-31) | The workhorse: near-Opus quality on structured extraction, native structured outputs (schema-enforced JSON — our provenance validator needs this), works under zero-data-retention |
| Pre-diagnosis (premium) | **Claude Opus 4.8** | $5 / $25 | Differential diagnosis is the highest-stakes reasoning we sell; premium feature carries premium COGS and premium price |

Cost levers already designed in: **prompt caching** (locale pack + prompt prefixes cached, reads at ~0.1×), **Batch API** (50% off for anything not latency-sensitive — e.g. re-processing, analytics), and per-stage model downgrades if quality allows. All behind the LLM adapter; provider-portable.

---

## 4. Cost model

### 4.1 Variable cost per consultation (the number that matters)

Assumptions: 20-minute consultation, Spanish speech ≈ 2,800 words ≈ ~6K tokens of transcript; prompts include schema + instructions.

| Component | Calculation | Cost |
|---|---|---|
| ASR streaming (Deepgram Nova-3 multilingual) | 20 min × $0.0058 | **$0.12** |
| Filtering + roles (Haiku 4.5) | ~8K in / 1.5K out | **$0.02** |
| Clinical extraction (Sonnet 5) | ~10K in / 3K out | **$0.08** |
| SOAP note (Sonnet 5) | ~8K in / 1.5K out | **$0.05** |
| One template output (Sonnet 5) | ~8K in / 1.5K out | **$0.05** |
| Infra amortized (compute, DB, storage, egress) | at modest volume | **~$0.03** |
| **Core total per consultation** | | **≈ $0.35** |
| Pre-diagnosis add-on (Opus 4.8, ~12K in / 3K out) | | **+ ~$0.14** |
| **Total with pre-diagnosis** | | **≈ $0.49** |

Sensitivity: a 40-min consult roughly doubles ASR and adds ~30% to LLM → ~$0.55 core. Sonnet's intro pricing (through Aug 2026) shaves ~$0.06. Caching + batch can take another 15–25% off at volume.

### 4.2 What this means commercially

The competitor sells ~80 consults for ~$30/mo ⇒ their *revenue* is ≈ **$0.37/consult** — right at our COGS. Two implications:

1. **We should not fight them on B2C price.** As a B2B API, per-consult pricing of **$0.50–$1.50** (volume-tiered) is normal for infrastructure their product can't offer (custom formats, structured data, integration). At $1.00/consult, gross margin ≈ 65% core / 50% with pre-diagnosis.
2. **Pre-diagnosis must be priced as premium** (it is in the specs — entitlement-gated), because its COGS is ~40% of the whole pipeline.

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

Fixed: ~**$5–10/mo** (VPS already owned; TLS free; off-site backups ~$1–5; monitoring self-hosted). No new subscriptions — Anthropic/Deepgram/OpenAI are pay-as-you-go, MiniMax already paid.

Variable per 20-min consult on production models: ASR $0.116 (**free for the first ~1,700 consults** via Deepgram's $200 signup credit) + LLM core ~$0.20 (~$0.14 on Sonnet intro pricing through 2026-08-31) + optional pre-diagnosis $0.14.

| Phase | Volume/mo | Monthly running cost |
|---|---|---|
| Dev/testing (synthetic, MiniMax + OpenAI) | ~0 | ~$5–20 |
| Pilot (1 clinic) | 300 | ~$50–65 (ASR on free credit) |
| Early beta | 1,000 | ~$150–210 during credit; ~$270–330 after |
| Growth | 2,000 | ~$520–640 core; ~$800–920 with pre-diagnosis on all |

At $1/consult pricing, unit margin ≈ 65% and there is no fixed-cost volume threshold to cross. One-time cash before pilot: Anthropic credit top-up (~$25–50) and the legal review (~$1–3K).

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
        ASR["Transcription<br/>ASR adapter: Deepgram ▸ Whisper fallback<br/>+ locale packs (drug vocab boost)"]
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
- Anthropic Claude pricing: platform.claude.com/docs/en/pricing (Sonnet 5 $3/$15 with intro $2/$10 through 2026-08-31; Opus 4.8 $5/$25; Haiku 4.5 $1/$5; Batch API −50%; cache reads ~0.1×)
