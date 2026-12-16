# Percival

API-first clinical documentation & AI medical-scribe platform — Lonco Biotech SpA.

Transcribes clinic consultations (streaming or batch, Spanish-first), extracts a structured
clinical record in which every fact cites the transcript segments it came from, and drafts
a clinical note (SOAP or a specialty format) that a professional edits and signs — all via
API. Client-defined report formats come next.

Pipeline: session → audio (upload or WebSocket stream) → transcript → extraction → note →
sign-off, each stage a background job chained to the next. Integration reference:
[`docs/api/integration-guide.md`](docs/api/integration-guide.md).

## Development

Requirements: Python 3.12+, Windows (portable dev stack) or Docker.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -c constraints.txt -e ".[dev]"

# Start local Postgres/Redis/MinIO (portable, no Docker/admin needed)
powershell -File scripts/devstack.ps1 up
.venv\Scripts\python -m alembic upgrade head

# Run the API (and, in a second shell, the job worker)
.venv\Scripts\uvicorn percival.app:app --reload --app-dir src
.venv\Scripts\arq percival.platform.queue.WorkerSettings

# Tests / lint / types (tests need the dev stack running)
.venv\Scripts\python -m pytest             # live-provider tests are excluded by default
.venv\Scripts\python -m pytest -m live     # only the live tests: real, paid provider calls
.venv\Scripts\python -m ruff check .
.venv\Scripts\python -m mypy src
```

### Without any API key: the scripted demo

```powershell
.venv\Scripts\python scripts\demo_pipeline.py --out demo-output.md
```

Runs the whole pipeline in-process against the dev stack with scripted fake models and a
bundled synthetic Spanish consultation, and prints the transcript, the extraction (facts
with their segment citations and flags), the signed SOAP note as Markdown and the usage
summary. **The content is scripted: it shows the pipeline's plumbing, not model quality.**
To run the API itself with no keys, point every role at the scripted profiles, e.g.
`PERCIVAL_MODEL_ROLES={"asr.batch": "fake/scripted-transcript", "asr.realtime":
"fake/scripted-transcript", "llm.extractor": "fake/scripted", "llm.notes": "fake/scripted"}`
(refused when `PERCIVAL_ENV=prod`).

### Demo for clinics (browser, Spanish)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 up              # scripted mode (default)
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 up -Mode real   # real providers: needs funded keys
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 status
powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 down
```

`up` starts the dev stack, migrates, starts the API (port 8040), the worker and a static
server for `web/` (port 8041), creates a `consent_required` demo tenant, API key and the
example clinic template once (reused later; state in `.demo/`, gitignored), writes
`web/demo.local.js` (gitignored: it holds the key) and opens
`http://127.0.0.1:8041/consulta.html`. The demo uses Redis database 1, so the test suite
(database 0) is unaffected. `down` stops only what `up` started.

The page drives the real API end to end: consent attestation, live transcript, the
clinical data with each fact linked to the transcript lines it cites, the SOAP note
(edit, sign, addenda), the consultation in the clinic's own format and in a built-in one,
and a technical drawer (models per artifact, timings, estimated cost, audit trail).
Beside the transcript it lists the passages the API asks the professional to confirm, each
with the system's confidence (the transcript review stored with the extraction). In real
mode a click on a transcript line plays that passage from the recording the page keeps in
the browser while it stays open; the API itself discards the audio, so nothing is playable
after a reload.

- **Scripted mode** — every model role on the scripted stand-ins: the transcript,
  extraction, note and template mapping are **prewritten** (the bundled synthetic
  consultation) whatever the audio, so the microphone and file inputs are disabled. The
  page speaks the dialogue with the browser's Spanish speech synthesis (Edge has Chilean
  voices; they need internet) and streams the matching silence after each line, so each
  line is "transcribed" right after it is heard. A banner says the content is simulated;
  it follows the provenance the API reports for each artifact, not only the mode.
- **Real mode** — no role override (the roles in `.env` apply): live microphone or an
  audio file, real cost per consultation. Untested against a real model so far; each
  failed stage is explained in plain Spanish, with the error code in the drawer.
- Not shown because not built: speaker identification, CIE-10 codes, pre-diagnosis.

Presenter script (Spanish): [`docs/demo-guion.md`](docs/demo-guion.md). Rehearsal:
`consulta.html?auto=1&speed=4` runs the scripted flow without clicks
(`window.__percivalDemo` exposes its state). The spoken lines come from
`web/assets/consulta-ejemplo.json`, exported from `percival.fakes.consultation.SEGMENTS`
by `scripts/export_demo_script.py` (a test fails when it is stale).

### Measuring a consultation (cost, tokens, latency, accuracy)

```powershell
.venv\Scripts\python scripts\measure_consultation.py --print-script          # the lines to read aloud
.venv\Scripts\python scripts\measure_consultation.py --audio recording.wav   # upload, wait, report
.venv\Scripts\python scripts\measure_consultation.py --session latest        # a consultation recorded in the page
```

Runs against the demo API (`demo.ps1 up -Mode real`: real, paid calls) and prints a Markdown
report: models, tokens, estimated cost and latency per stage, the transcript, the extraction,
the note and one template output. With the default `--reference script` the audio is taken to
be the bundled synthetic consultation read aloud: the transcript gets a word error rate and
the extraction is paired against the scripted demo's hand-written answer key.
`--reference FILE` scores the transcript against your own text; `--reference none` skips
accuracy. One recording is a spot check, not the ASR benchmark of task 2.9.

### Models

Every AI model is chosen by configuration: the packaged catalog
(`src/percival/aimodels/default_models.toml`) maps each pipeline role (`asr.batch`,
`asr.realtime`, `llm.extractor`, `llm.notes`, ...) to a profile that declares the provider,
model, capabilities and list price, and the code asks only for roles. Override a role with
`PERCIVAL_MODEL_ROLES` (JSON) or replace the whole catalog with `PERCIVAL_MODELS_FILE`, then
check the change with one short live call per role:
`python scripts/smoke_models.py --role <role>` (or `--all`; spends real money, needs funded
keys). Design and defaults: [`docs/plans/2026-11-22-v1-plan.md`](docs/plans/2026-11-22-v1-plan.md)
§3; production swap procedure: [`docs/deploy-runbook.md`](docs/deploy-runbook.md) §9.

Project specification lives in `openspec/` (proposal, design, capability specs, tasks).
Plans in `docs/plans/`, business docs in `docs/`.
