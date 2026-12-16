# Percival — Execution Plan (authored 2026-08-01)

> Written by a high-effort planning session for later execution by a smaller model
> (Sonnet-class). Everything here is pre-decided and pre-verified where possible —
> the executor's job is to implement, test, and report, not to re-litigate
> architecture. When something below says **USER GATE**, stop and ask the user;
> do not guess.
>
> Companion docs: `openspec/changes/add-percival-platform/` (design.md, tasks.md,
> 10 capability specs), `docs/percival-decision-brief.md` (§0 has the recorded
> business decisions).
>
> **Revised 2026-11-22 — model facts re-verified against vendor docs.** Phase A,
> Phase B's context, C2, D1 and the execution order were rewritten to match;
> nothing else was touched.
>
> 1. **OpenAI is retiring both ASR models the code uses today.** `whisper-1`
>    (batch) and `gpt-4o-mini-transcribe` (realtime) shut down **2027-02-26**
>    (notice 2026-08-26), along with `gpt-4o-transcribe` and
>    `gpt-4o-transcribe-diarize`. Official replacements: `gpt-transcribe` and
>    `gpt-live-transcribe`. Phase A is now deadline work, and the old
>    "batch: DO NOT migrate" rule is reversed.
> 2. **The replacements return less.** Neither returns timestamps or
>    confidence, and `gpt-live-transcribe` has no server-side VAD. That collides
>    with transcript persistence (task 2.8) and the `low_confidence` →
>    `needs_review` chain. See the new **A0 USER GATE**.
> 3. **Claude tiers have cheaper same-tier successors** (Haiku 5.5, Sonnet 5.5,
>    Opus 5.5) whose API rules change how D1 must be built. Core COGS drops from
>    ≈ $0.57 to ≈ $0.48 per 20-min consult (decision brief §4.1).
> 4. **Status since August:** the Phase E2 files were authored on 2026-08-16
>    (still uncommitted). E1's CI workflow has existed since commit `e53e4ed`,
>    but the GitHub remote has no branches, so it is not running.
> 5. **Superseded in part the same night.** The founder delegated the open
>    decisions; A0 was resolved as option 1, model choice became a catalog
>    file, and the work was re-sequenced in
>    `docs/plans/2026-11-22-v1-plan.md`. Where the two documents differ, that
>    one wins; §0 of this one (conventions, commands) still applies.

---

## 0. Ground rules for the executing model

### Environment
- Windows 11, PowerShell primary shell. Git Bash exists but produced broken
  `file:///` paths at least once (headless-Chrome PDF bug) — prefer PowerShell
  with `Resolve-Path` for anything path-sensitive.
- Dev stack (Docker Compose, already running normally): Postgres on
  `127.0.0.1:55432`, Redis on `56379`, MinIO on `59000`. Connection strings are
  defaults in `src/percival/config.py`.
- `.env` holds `OPENAI_API_KEY` (real, funded, gitignored). Never print or commit it.
- Dev server, when needed:
  `.venv/Scripts/python.exe -m uvicorn percival.app:app --app-dir src --host 127.0.0.1 --port 8000`
  (check port 8000 for a stale process first — this has bitten us; kill via
  `Stop-Process -Id <pid> -Force`).
- Browser demo page: `web/demo.html` (open as a file; dev-only CORS is already
  configured in `app.py`).

### Commands (run all three before claiming any task done)
```
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe -m mypy src
.venv/Scripts/python.exe -m ruff check src tests
```
Live tests that hit OpenAI are marked `skipif` on `OPENAI_API_KEY` — they run
locally and cost real money; keep any new live tests short (seconds of audio).

### Repo conventions (copy these patterns, don't invent new ones)
- One package per domain under `src/percival/` with `models.py` (SQLAlchemy),
  `service.py` (functions taking `AsyncSession` + tenant context), optionally
  `jobs.py` (ARQ). See `transcripts/`, `ingestion/`, `webhooks/` as templates.
- API routers under `src/percival/api/v1/`, one file per resource.
- All tenant tables are RLS-protected. **In tests, never `session.add()` a
  tenant-scoped row directly** — the RLS GUC won't be set and you'll get a
  confusing failure. Use `TenantScopedRepository` (`platform/repository.py`) the
  way `tests/test_transcripts.py` does.
- Alembic: adding a NOT NULL column to a table that may have rows **requires**
  `server_default` (e.g. `server_default=sa.false()`); this has failed twice
  without it. Workflow: write migration by hand under `alembic/versions/`
  following the existing files' style, then `alembic upgrade head`.
- New tables need an RLS migration too — copy the pattern in migration
  `325b7e606848` (transcripts RLS).
- Logging: `logger.debug()` is invisible under default config. Anything that
  explains "why did nothing happen" must be `logger.warning()` or above. This
  exact mistake cost a debugging session in the realtime bridge.
- OpenAI SDK typing: use `from openai import omit` / `Omit` for conditional
  kwargs (NOT `NOT_GIVEN`, NOT dict-unpacking conditionals — both break mypy
  overload resolution). See `asr/openai_provider.py` for the working pattern.
- Errors: raise domain errors subclassing `PercivalError` (see
  `asr/base.py::ASRProviderError`, HTTP status carried on the class).

### Standing guardrails
- **Never modify `docs/investor/percival-investment-memo.html`/`.pdf` numbers
  without explicit user approval** — pricing/projections are the user's call
  (this was already an explicit negotiation once; see decision brief §4.2 note).
- Don't deploy anything anywhere. Deployment is **USER GATE** (Phase E prep
  tasks are file-authoring only).
- Transcript = immutable ground truth; provenance spans mandatory on every
  extracted fact; audio non-retention by default; pre-diagnosis is advisory-only.
  These four pillars are non-negotiable (design.md).

---

## Phase A — ASR migration off the retiring OpenAI models (hard deadline 2027-02-26)

**Why (revised 2026-11-22):** both models in the code today are deprecated and
shut down on **2027-02-26** — `gpt-4o-mini-transcribe` (realtime bridge) and
`whisper-1` (batch). OpenAI's stated replacements are `gpt-live-transcribe`
(realtime, $0.017/min) and `gpt-transcribe` (batch or committed-turn realtime,
$0.0045/min); both prices are unchanged since 2026-08-01. The original reason
still holds too: the native `keywords` field is the *structural* fix for the
prompt-echo hallucination bug we hit live (locale-pack drug-brand list fed via
free-text `prompt` got echoed back as "speech").

**What the replacements do not return** (checked 2026-11-22 against the
speech-to-text guide, the realtime-transcription guide and the API reference):

| Capability | `whisper-1` (batch, retiring) | `gpt-4o-mini-transcribe` (realtime, retiring) | `gpt-transcribe` | `gpt-live-transcribe` |
| --- | --- | --- | --- | --- |
| Word / segment timestamps | yes (`verbose_json`) | no | no | no |
| Confidence | segment `avg_logprob` | logprobs via `include` | no | no |
| Speaker labels | no | no | no | no |
| `keywords` + `languages` | no | no | yes | yes |
| Server-side VAD in realtime | n/a | yes | not stated | no, per the guide |

The guide states `timestamp_granularities[]` "is only supported for `whisper-1`"
and names no successor; it treats `whisper-1` as a stopgap until the shutdown.
So the old "Batch path: DO NOT migrate" rule is **reversed**: batch must leave
`whisper-1` before 2027-02-26, and how it does so depends on A0.

### A0. USER GATE — how to replace timestamps and confidence (decide first)

> **Decided 2026-11-22 under delegated authority (reviewable): option 1**, with
> the ASR defaults left on the last live-verified models until a funded key
> allows a smoke test. See `docs/plans/2026-11-22-v1-plan.md` §2 (V3–V5).

Transcript persistence (task 2.8) stores segment timestamps, word timings,
confidence and `low_confidence` flags, and extraction (D6) turns
`low_confidence` into `needs_review`. After 2027-02-26 OpenAI supplies none of
those. Options:

1. **Stay OpenAI-only and derive timing ourselves (recommended default).**
   A segment = one committed turn. Realtime: the bridge knows the audio offset
   of every commit, so segment start/end come from our own clock. Batch: split
   the upload on silence server-side and transcribe chunk by chunk with
   `gpt-transcribe`, so chunk offsets become segment timestamps. Word timings
   become optional in the transcript spec. Confidence is lost, so
   `needs_review` needs a different trigger (for example a classifier-tier pass
   that flags garbled or implausible segments). Smallest change; keeps one
   vendor and one DPA. Why it is defensible: provenance spans cite segment
   ULIDs, not timestamps (design D3), and audio is discarded by default, so
   word timings have little product value. The real loss is confidence.
2. **Add a second vendor that returns word timings and confidence.** Deepgram
   Nova-3 was the original 2026-07-20 choice (word timestamps, per-word
   confidence, diarization, keyterm boosting). Third-party listings put its
   multilingual streaming rate at about $0.0058–0.0092/min, below
   `gpt-live-transcribe` — re-verify on deepgram.com/pricing before relying on
   it. Reverses the 2026-07-30 single-vendor decision: second DPA, second
   no-storage config, second adapter.
3. **Self-host open-source Whisper for batch** (for example faster-whisper on
   the VPS). Keeps word timestamps and logprobs and keeps batch audio on our
   own box, but is CPU-heavy for a 2 vCPU VPS and does nothing for realtime.

Present these to the user alongside the task 2.9 benchmark: adding Deepgram as
the benchmark challenger lets option 2 be decided on measured Spanish accuracy
rather than on feature lists. **Do not edit the capability specs until the user
chooses** — option 1 changes the transcript spec.

### A1. Upgrade the OpenAI SDK and confirm surface (½ h)
- `uv pip install -U openai` (or the pip equivalent used in this venv), then
  confirm: `python -c "import openai; print(openai.__version__)"` — need a
  version released ≥ 2026-07-28.
- Grep the installed SDK (`.venv/Lib/site-packages/openai/types/realtime/`) for
  `keywords` in the transcription session-config types. If the SDK has no typed
  field yet, pass it via the untyped dict (we already `# type: ignore[arg-type]`
  the `client_secrets.create(session=...)` call in
  `asr/openai_realtime.py:150`) — fine, but note it in a comment.
- Sanity-check current tests still pass after the upgrade **before** changing code.

### A2. Locale pack: add `build_boost_keywords()` (1 h)
File: `src/percival/locale/packs.py`
- New function `build_boost_keywords(pack, *, max_keywords: int = 60) -> list[str]`:
  drug brand names first, then `medical_terms`, deduped, truncated to
  `max_keywords`. Enforce the documented constraint: strip/skip any term
  containing `<`, `>`, `\r`, `\n` ("Keep each keyword on one line and don't
  include `<`, `>`, a carriage return, or a line feed" — speech-to-text guide).
- Keep `build_boost_prompt()` (whisper-1 batch, unchanged) and
  `build_boost_instruction()` (still used until A3 lands; after A3 it becomes the
  *short context sentence only* — it already is one; just delete the brand-name
  examples from it once keywords carry them, so the prompt no longer contains any
  echoable term list).
- Tests in `tests/test_locale_packs.py`: keywords come from the pack; cap
  respected; forbidden characters filtered; brands ordered before general terms.

### A3. Realtime bridge: model + session config (2 h)
File: `src/percival/asr/openai_realtime.py`
- Default model `"gpt-4o-mini-transcribe"` → `"gpt-live-transcribe"`, sourced
  from a new setting `asr_openai_realtime_model: str = "gpt-live-transcribe"` in
  `config.py` (mirror how `asr_openai_model` works; keep constructor override).
- In `__aenter__` session config, `transcription` block becomes:
  - `model`: the setting
  - `prompt`: `build_boost_instruction(pack)` **minus brand examples** (short
    scene-setting sentence only)
  - `keywords`: `build_boost_keywords(pack)` (only when a locale pack is loaded)
  - `languages`: `[language]` if provided — confirmed 2026-11-22: for the new
    models the plural `languages` array replaces singular `language`; send
    only one of them. Watch for a top-level `error` event in logs (the handler
    at `openai_realtime.py:222` now surfaces them as warnings).
- **Turn detection changes (revised 2026-11-22).** The realtime-transcription
  guide says `gpt-live-transcribe` does not support `server_vad` or
  `semantic_vad`: set `turn_detection` to `null`, detect end of speech
  yourself, and send `input_audio_buffer.commit` to finalize each turn. The
  API reference does not say either way, so **check at runtime first** — send
  the current server-VAD config (threshold 0.6 / 700 ms) and read the `error`
  event. If it is rejected, add turn detection to the bridge and reuse the
  700 ms silence window that was tuned against real noise.
- **Confidence goes away.** The guide says this model returns no confidence
  scores, timestamps or speaker labels. Keep the
  `include: ["item.input_audio_transcription.logprobs"]` request only if the
  API accepts it; expect `_average_logprob` to yield `None`, which means no
  `low_confidence` flags on the realtime path. What replaces them is the A0
  decision, not something to improvise here.
- Completed events from different turns can arrive out of order — match them
  by `item_id`.
- Connection: the guide's WebSocket URL is
  `wss://api.openai.com/v1/realtime?intent=transcription` with no `model`
  query parameter (a model-based URL opens a conversation session that
  rejects the transcription update). Confirm the bridge's ephemeral-secret
  path lands on a transcription session.
- Do not set the new `transcription.delay` field yet — the guide and the API
  reference disagree on which models accept it.
- `session_stream.py` passes `locale`/`language` through already — no changes
  expected there beyond none; verify with the existing tests.

### A4. Verification (1 h)
- Unit tests: extend `tests/test_session_stream_realtime.py` /
  `tests/test_asr_openai.py` for the new config shape (mock-level).
- **Live smoke** (needs `OPENAI_API_KEY`): stream a few seconds of PCM16@24k
  through `OpenAIRealtimeTranscriber` and assert ≥1 segment. There is an
  existing live-test pattern in `tests/test_asr_openai.py` — copy it.
- Manual: run uvicorn + `web/demo.html`, speak Spanish incl. a drug brand
  ("Tapsin"), confirm live transcript, no prompt echo, `low_confidence` behaves.
- Then update `design.md` D4 / decision brief / tasks.md 2.6 wording from
  "planned" to "done", and report actual observed behavior to the user.

### A5. Batch path: `whisper-1` → `gpt-transcribe` (added 2026-11-22; after A0, before 2027-02-26)
File: `src/percival/asr/openai_provider.py`
- Model setting `asr_openai_model` default → `gpt-transcribe`.
- Request changes per the speech-to-text guide: `languages` (array) replaces
  `language` — send only one; drug brands go in `keywords`, scene-setting in
  `prompt` (retire `build_boost_prompt()` once nothing calls it);
  `response_format=verbose_json` and `timestamp_granularities` no longer apply.
- Segment construction follows the A0 choice. Under option 1: silence-split
  the upload, one request per chunk, segment timestamps = chunk offsets, word
  timings and confidence stored as null.
- `gpt-transcribe` also supports `stream=true` and returns detected languages;
  neither is needed for v1.
- Live test: copy the short-audio pattern in `tests/test_asr_openai.py`.

---

## Phase B — Cost experiment + pricing decision (USER GATE at the end)

**Context (revised 2026-11-22):** the decision brief §4.1 now shows core COGS ≈
**$0.48**/20-min consult. The LLM share fell to ≈ $0.11 on the current Claude
tiers, so ASR at $0.34 is ~70% of the total and the main lever left. The
investor memo prices at $0.75/consult → ≈ 36% gross margin core, ≈ 21% with
pre-diagnosis. Measure the cheaper ASR option before deciding.

### B1. Measure the cheap-realtime alternative (2 h)
`gpt-transcribe` is *also* usable inside realtime transcription sessions
($0.0045/min — 3.75× cheaper) but only transcribes after each committed audio
turn (no streaming deltas; per the realtime-transcription guide it's for "when
you specifically need transcription to begin after a committed audio turn").
- Add a throwaway script `scripts/asr_latency_compare.py` (not shipped API):
  stream the same ~60 s Spanish fixture through a session configured with
  `gpt-live-transcribe` vs `gpt-transcribe`, record: time from end-of-turn to
  final text, presence/cadence of interim deltas, transcript quality (eyeball).
- Output a small markdown table into `docs/asr-cost-latency-notes.md`.

### B2. USER GATE — present and decide
Present to the user: (a) measured latency difference, (b) per-consult COGS at
each option ($0.34 vs $0.09 ASR per 20 min, i.e. ≈ $0.48 vs ≈ $0.23 core), (c) the pricing implication for the
$0.75/consult memo figure. The user decides: keep `gpt-live-transcribe`
(smoothest live UX), switch to turn-committed `gpt-transcribe` (cheapest), or
make it per-tenant configurable (both already trivially supported via the model
setting). **Do not** edit the investor memo until they choose.

---

## Phase C — M1 closeout

### C1. Reconcile `openspec/changes/add-percival-platform/tasks.md` (1–2 h)
Most M0/M1 checkboxes are stale (still `[ ]` though implemented). For each task
1.1–2.10: find the implementing code + a passing test, tick `[x]` and append a
short evidence note (`— src/percival/...`, `tests/...`). Known truthful state:
1.1–1.9 and 2.1–2.8 are implemented; 1.10 (CI) and 1.11 (VPS deploy) are NOT;
2.9 (benchmark) NOT; 2.10 partially (deletion happens in
`transcripts/finalize.py::complete_session`; the *verification test* that no
audio survives may be missing — check `tests/`, write it if absent). Verify each
claim against code before ticking — do not tick from this paragraph alone.

### C2. Benchmark harness for task 2.9 (3 h; real audio is USER GATE)
- New `benchmarks/asr/` folder: `run_benchmark.py` — takes a folder of
  `{name}.wav` + `{name}.ref.txt` fixture pairs, runs each through the batch
  provider (and optionally the realtime bridge), computes WER (add `jiwer` as a
  dev dependency) plus drug-brand hit-rate (did each brand present in the
  reference appear in the hypothesis?). Writes `results.md`.
- Include 2–3 synthetic fixtures so the harness itself is testable (generate
  with any TTS or record scratch audio; mark them as non-representative).
- **USER GATE:** real recorded Spanish consultations must come from the user;
  the benchmark verdict (gate for beta) waits for those.
- (Added 2026-11-22) Benchmark the replacement models, `gpt-transcribe` and
  `gpt-live-transcribe`, not the retiring ones. If A0 leaves a second vendor
  on the table, add it here as the challenger.

### C3. Audio retention verification test (task 2.10 tail) (1 h)
Test: complete a session (batch and realtime paths both call
`complete_session()`), then assert the object-storage key is gone
(`ingestion/storage.py` has `download_audio` — expect a not-found). Also assert
an audit event for the deletion exists.

---

## Phase D — M2: processing, extraction & notes (the next milestone)

Work top-to-bottom; each task lists its dependency. Specs live in
`openspec/changes/add-percival-platform/specs/` — read the relevant spec file
before implementing each stage (they are the contract; this plan is the route).

### D1. LLM adapter (`src/percival/llm/`) — foundation, everything depends on it (1–2 days)
- `base.py`: `LLMProvider` Protocol (mirror `asr/base.py` style) with one core
  method: `complete_structured(prompt: PromptRef, input: dict, schema: type[BaseModel], *, model_tier: Tier) -> BaseModel`
  plus `LLMProviderError(PercivalError)` (502).
- Two backends:
  - `anthropic_provider.py`: Anthropic SDK, **base URL configurable** —
    production Anthropic vs MiniMax's Anthropic-compatible endpoint for dev
    (design.md D5). Settings: `llm_anthropic_api_key`, `llm_anthropic_base_url`
    (default `None` = real Anthropic). Get schema-valid output with
    **structured outputs** — `client.messages.parse()` /
    `output_config={"format": ...}` with the Pydantic schema; retry once on
    validation failure with the error appended.
  - `openai_provider.py`: parity backend for dev cross-checking (existing key).
- Model tiers (revised 2026-11-22 to the same-tier successors): `classifier` →
  Haiku 5.5 (`claude-haiku-5-5`, $0.10/$0.50 per MTok), `extractor` → Sonnet 5.5
  (`claude-sonnet-5-5`, $2/$10), `prediagnosis` → Opus 5.5 (`claude-opus-5-5`,
  $4/$20). Map tier→model-id per backend in settings so dev can point tiers at
  MiniMax model names. Use the IDs exactly as written — no date suffixes.
- **API rules for these models** (they differ from what this plan assumed in
  August; breaking any of the first three returns an HTTP 400):
  - No forced tool use: `tool_choice` `any`/`tool` is rejected on Sonnet 5.5
    and Opus 5.5. That is why the bullet above says structured outputs, not a
    forced tool call.
  - No sampling parameters: do not send `temperature`, `top_p` or `top_k`.
    design.md D5's "temperature-low" no longer applies; consistency comes from
    the schema plus a fixed `effort`.
  - No `budget_tokens` and no assistant prefill. Thinking is adaptive: always
    on for Opus 5.5, on by default for the other two.
  - Set `output_config={"effort": ...}` explicitly per tier — defaults differ
    (Sonnet 5.5 `high`; Opus 5.5 and Haiku 5.5 `medium`). Start at `low` for
    the classifier, `medium` for extraction/notes, `high` for pre-diagnosis,
    then tune against the D13 fixture.
  - Thinking tokens bill as output tokens. Persist `usage` on every artifact
    so real per-consult cost is measured; the decision brief's figures
    exclude thinking.
  - Check `stop_reason` before parsing. `refusal` (safety classifiers;
    clinical text could trip them) and `max_tokens` must raise
    `LLMProviderError`, never yield a half-parsed artifact. Sonnet 5.5 and
    Opus 5.5 accept a server-side `fallbacks` parameter (beta
    `server-side-fallback-2026-07-01`); Haiku 5.5 has no server-side fallback.
- **Verify before relying on MiniMax for dev:** its Anthropic-compatible
  endpoint must accept `output_config.format` and `effort`. If it does not,
  the dev backend needs its own code path — or dev simply runs on Haiku 5.5,
  which at $0.10/$0.50 costs cents.
- **ZDR:** the Fable/Mythos models are documented as unavailable under zero
  data retention; the three tiers above are not listed as excluded. Confirm
  with Anthropic when the ZDR workspace is provisioned (pre-pilot item).
- **Prompt registry** (`llm/prompts.py`): prompts as versioned constants
  (`PromptRef = (name, version)`); every generated artifact must record
  `prompt_name`, `prompt_version`, `model` used (columns on the artifact tables,
  D8+). No prompt text inline at call sites.
- Tests: fake in-memory provider implementing the Protocol (deterministic
  outputs) — all downstream stage tests use the fake; live tests minimal.

### D2. Canonical clinical model (`src/percival/clinical/schema.py`) (1 day)
- Pydantic models per the clinical-extraction spec. Every leaf field wrapped:
  `Field[T] = {value: T, spans: list[str] (segment ULIDs), confidence: float, flags: list[str]}`.
  Implement as a generic `Sourced[T]` model.
- **Check first**: transcript segments need stable ULID ids exposed —
  `transcripts/models.py::TranscriptSegment` has a PK; confirm it's a ULID string
  usable as span target, and that the API exposes it (`session_transcript.py`).
  If segments are keyed some other way, add the ULID now (migration; remember
  `server_default` rules don't apply to PKs but RLS migration patterns do).

### D3. Normalization annotations (`src/percival/processing/normalization.py`) (1 day)
- Annotations OVER raw text, never mutating transcript rows: new table
  `transcript_annotations` (transcript_segment FK, kind, payload JSON, versioned).
  Punctuation/casing/numerals+units (vitals, dosages) via the `classifier` tier
  with structured output; deterministic regex pass first for numerals/units
  where possible (cheaper, testable).

### D4. Speaker-role inference + correction endpoint (1 day)
- Job stage (ARQ, pattern from `transcripts/jobs.py`): classify each segment
  professional/patient/other with confidence (classifier tier, batched segments
  per call). Persist as versioned annotation, transcript untouched.
- `POST /v1/sessions/{id}/speaker-roles` correction endpoint: new version row,
  audit event. 404-not-403 tenant semantics like every other endpoint.

### D5. Non-clinical segment classification + reclassification endpoint (½ day)
Same shape as D4 (classifier tier; exclusion defaults consumed by D6/D9).

### D6. Extraction stage + grounding validator (2 days — the heart of M2)
- `extractions` table: immutable versions (session FK, version int, payload
  JSON = canonical model dump, prompt/model provenance columns, RLS).
- Stage: extractor tier, structured output = D2 schema (spans required by the
  schema itself — a field without spans fails validation and triggers the one
  guided retry, design.md D3/D8).
- **Grounding validator** (pure Python, no LLM): every span id exists in the
  transcript; every `value` has lexical support in its cited segments (start
  with substring/normalized-token overlap; keep the check function isolated so
  it can grow). Fields failing → dropped + flagged in the artifact.
- `needs_review` propagation: any field citing a `low_confidence` segment gets
  flagged (this is why the ASR confidence work exists).
- Webhook event on completion (pattern: `transcripts/finalize.py` dispatch).

### D7. CIE-10 coding (1–2 days)
- Catalog ingestion script: public WHO Spanish tables / MINSAL-DEIS (decision
  B6) → `cie10_codes` table (code, description, normalized search text). This is
  reference data, NOT tenant-scoped — no RLS, no tenant_id.
- Candidate matching: normalized text search (pg_trgm or plain tsvector) over
  extracted diagnosis strings → candidate codes with confidence; annotation on
  the extraction, professional confirms later (sign-off flow).
- Medication normalization: map extracted meds against locale-pack
  `drug_brands[].generic`.

### D8. Extraction versioning + re-run endpoint (½ day)
`POST /v1/sessions/{id}/extraction/rerun` → new immutable version; priors
retrievable via `?version=`; audit events. (Table already versioned from D6.)

### D9. SOAP note generation (1–2 days)
- `notes` table (versioned, section-level provenance: each section carries the
  extraction-field paths + spans it drew from; prompt/model provenance columns).
- Extractor tier; input = extraction artifact (NOT raw transcript — extraction
  is the ground truth for notes, design.md D2); auto title; ≤60 s target for
  ≤30-min consultations (measure in the e2e test, don't hand-wave).

### D10. Specialty lenses (1 day)
Lens registry (data-driven prompt variants: gastroenterology, surgical/post-op,
emergency) — regeneration creates a new note artifact with the lens recorded.

### D11. Note editing + export (1 day)
Edit endpoint with authorship tracking per section (`ai` / `human_edited` /
`human_added`), versioned; plain-text + Markdown export endpoints.

### D12. Sign-off state machine (1 day)
draft→signed; signed = immutable (reject edits with a domain error); signer =
client-supplied professional reference (decision B7 — no per-doctor auth);
addendum flow (post-sign additions as separate records); audit everything.

### D13. End-to-end pipeline test (1 day)
Recorded Spanish fixture (or the best synthetic until real audio arrives) →
upload → transcript → extraction (fake LLM provider with golden outputs for CI;
live variant skipif-gated) → SOAP note → assert every extracted field's spans
resolve to real segments and the note's sections cite real extraction fields.
This test is M2's definition of done.

---

## Phase E — CI + deploy prep (file-authoring only; execution is USER GATE)

### E1. CI pipeline (task 1.10) (½ day)
GitHub Actions: pytest (with Postgres/Redis/MinIO services), mypy, ruff, OpenAPI
export + additive-only diff check. Live/OpenAI tests excluded in CI (no key in
CI secrets unless the user adds one — don't).

### E2. Production deploy artifacts (task 1.11 prep) (1 day)
Author only: `Dockerfile` (multi-stage, uvicorn), `docker-compose.prod.yml`
(app + worker + Postgres + Redis + MinIO + Caddy TLS), backup script (encrypted
off-site), `docs/deploy-runbook.md`. **Do not run against any server.** VPS
host/credentials/domain are unknown — when the user provides them, walk the
runbook together. (The user said "deploy" once before and the clarification is
still pending — surface Phase E early and ask what they want.)

---

## Suggested execution order

1. **A0** (USER GATE: timestamps/confidence) — the rest of A depends on it, and
   the 2027-02-26 shutdown date is fixed.
2. **A1–A5** (ASR migration, realtime then batch) — no longer optional; it also
   closes the hallucination-bug arc properly.
3. **C1** (tasks.md reconciliation) — cheap, makes all later status reports honest.
4. **B** (cost experiment → USER GATE on pricing) — the answer may change the
   default realtime model before M2 work bakes it in.
5. **D1 → D13 in order** — each task's dependency is the previous one except
   D3/D4/D5 which can interleave after D1.
6. **C2/C3** anytime idle (C2's verdict still waits on real audio — USER GATE).
7. **E1** once D-work starts landing (CI protects it); **E2** when the user
   re-raises deployment.

Rough total (revised 2026-11-22): Phase A+B+C ≈ 1–1.5 weeks — A grew with the
batch migration and possible bridge-side turn detection; Phase D ≈ 2–3 weeks;
Phase E ≈ 1.5 days, of which E2's file authoring is already done.
