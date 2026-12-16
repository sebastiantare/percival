# Percival — Production Deploy Runbook (VPS, Docker Compose)

Target architecture: design.md D10 — one VPS running the full stack behind
Caddy TLS. This runbook is written to be walked **together with the operator**;
nothing here runs automatically.

Artifacts it uses (all in the repo):

| File | Purpose |
| --- | --- |
| `Dockerfile` | One image for API, worker, and migrate roles |
| `constraints.txt` | Exact dependency versions the tests ran against; the image installs with them |
| `docker-compose.prod.yml` | Full production stack |
| `deploy/Caddyfile` | TLS reverse proxy (auto Let's Encrypt) |
| `deploy/postgres-init/01-create-app-role.sh` | NOSUPERUSER app role (RLS depends on it) |
| `deploy/backup.sh` | Nightly encrypted off-site Postgres backup |
| `.env.prod.example` | Template for `.env.prod` |
| `scripts/create_tenant.py` | Issue tenant + API key |
| `scripts/smoke_models.py` | One short live call per model role (§9) |
| `src/percival/aimodels/default_models.toml` | Model catalog: which model serves each role |

## 0. Prerequisites

- A VPS (2 vCPU / 4 GB RAM is plenty for beta; Ubuntu 22.04/24.04 assumed).
- A DNS **A record** for the API hostname (e.g. `api.yourdomain.cl`) pointing
  at the VPS IP. Caddy cannot obtain a certificate before DNS resolves.
- Ports 80 and 443 open in the provider firewall; nothing else inbound.
- Docker Engine + Compose plugin installed
  (`curl -fsSL https://get.docker.com | sh`).
- An OpenAI API key funded for ASR, with the account-level **no-storage**
  configuration in place (see `asr/openai_provider.py`). On 2026-11-22 the
  development key had no credits left; check the balance first.
- The extraction, note and template stages run on OpenAI text models in the
  shipped `.env.prod.example` (§9), so the same OpenAI key covers them and
  must be funded for text as well as speech.
- An Anthropic API key only if those stages are switched back to Claude. For
  real patient data it must come from the zero-data-retention workspace.
  With Claude selected and no key, sessions stop at the transcript.

## 1. Get the code onto the VPS

```bash
sudo mkdir -p /opt/percival && sudo chown "$USER" /opt/percival
git clone <repo-url> /opt/percival
cd /opt/percival
```

## 2. Configure secrets

```bash
cp .env.prod.example .env.prod
chmod 600 .env.prod
openssl rand -hex 32   # run once per secret, paste into .env.prod
nano .env.prod
```

Fill in: `PERCIVAL_DOMAIN`, `POSTGRES_SUPERUSER_PASSWORD`,
`PERCIVAL_DB_PASSWORD`, `MINIO_ROOT_PASSWORD`, `OPENAI_API_KEY`, and — only if
a browser app will call the API directly — `PERCIVAL_CORS_ALLOWED_ORIGINS`.
Leave `PERCIVAL_MODEL_ROLES` as shipped for the first launch (analysis on
OpenAI); `ANTHROPIC_API_KEY` is needed only if you remove it. §9 covers
changing models.

> `PERCIVAL_DB_PASSWORD` is baked into the Postgres role on **first** start of
> an empty data volume. Changing it later means `ALTER ROLE percival PASSWORD`
> inside the container, not just editing `.env.prod`.

## 3. First launch

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --build
docker compose -f docker-compose.prod.yml --env-file .env.prod ps
docker compose -f docker-compose.prod.yml --env-file .env.prod logs migrate
```

Expected: `migrate` exits 0 after `alembic upgrade head` plus
`storage bootstrap ok`; `app`, `worker`, `caddy`, `postgres`, `redis`,
`minio` all running/healthy.

The `audit_events` table is append-only at the database level: triggers
refuse `UPDATE`, `DELETE` and `TRUNCATE` (migration `f3a6c9d4e1b5`). To wipe
a test database, drop and recreate it rather than truncating tables.

Smoke test from anywhere:

```bash
curl https://$PERCIVAL_DOMAIN/v1/health
# {"status":"ok","version":"0.1.0","env":"prod"}
```

Then smoke-test the models before any audio is sent (§9). Until this passes,
nothing downstream of the API itself has been shown to work on this host:

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  run --rm app python scripts/smoke_models.py --all
```

## 4. Create the first tenant + API key

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  run --rm app python scripts/create_tenant.py --name "your-test-app"
```

Add `--consent-required` to make the tenant refuse audio for sessions without
a patient-consent attestation (`409 consent_required` on upload, close 4005
on the stream; default off). There is no API to change the flag afterwards.

Copy the printed `api_key` immediately — only its hash is stored. Verify it:

```bash
curl -H "Authorization: Bearer pcv_..." https://$PERCIVAL_DOMAIN/v1/whoami
```

## 5. End-to-end verification (batch path)

```bash
KEY="pcv_..."
BASE="https://$PERCIVAL_DOMAIN/v1"

SESSION=$(curl -s -X POST "$BASE/sessions" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"professional_ref":"dr-test","mode":"presential","consent_attested":true}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

curl -s -X POST "$BASE/sessions/$SESSION/audio" \
  -H "Authorization: Bearer $KEY" -F "file=@test-consultation.wav"

# Poll until status becomes "completed" (worker + OpenAI round-trip):
curl -s -H "Authorization: Bearer $KEY" "$BASE/sessions/$SESSION"
curl -s -H "Authorization: Bearer $KEY" "$BASE/sessions/$SESSION/transcript"

# Extraction and the SOAP note are produced automatically after the
# transcript (two more worker jobs, each one LLM call):
curl -s -H "Authorization: Bearer $KEY" "$BASE/sessions/$SESSION/extraction"
curl -s -H "Authorization: Bearer $KEY" "$BASE/sessions/$SESSION/notes"
# Take a note id from the list, then read it as pasteable text:
curl -s -H "Authorization: Bearer $KEY" "$BASE/notes/<note_id>?format=markdown"
```

Check three things in the result: every extracted fact lists `spans` that are
segment ids of the transcript; facts flagged `needs_review` are ones you would
want a clinician to look at; and the note says nothing the extraction does not.
This is the first time these stages meet a real model — they were built and
tested against a scripted stand-in.

For the streaming path, point the client app (or `web/demo.html` with the base
URL swapped) at `wss://$PERCIVAL_DOMAIN/v1/sessions/{id}/stream` — protocol
details in `docs/api/integration-guide.md`.

## 6. Backups (do this before real data exists)

```bash
sudo sh -c 'openssl rand -base64 48 > /root/.percival-backup-passphrase && chmod 600 /root/.percival-backup-passphrase'
# Store a copy of that passphrase somewhere OFF the VPS (password manager).
sudo apt-get install -y rclone gnupg
rclone config           # create a remote named "offsite"
sudo /opt/percival/deploy/backup.sh          # first run, by hand
sudo crontab -e         # add: 17 3 * * * /opt/percival/deploy/backup.sh >> /var/log/percival-backup.log 2>&1
```

Then perform the **restore drill** documented at the top of
`deploy/backup.sh` once, against a scratch database.

## 7. Deploying updates

```bash
cd /opt/percival && git pull
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --build
```

`migrate` re-runs migrations automatically; `app`/`worker` are recreated with
the new image. Rollback = `git checkout <previous-tag>` + same command
(migrations are forward-only; restore from backup if a migration must be
undone).

## 8. Troubleshooting

- **Caddy has no certificate** — DNS not propagated yet, or port 80 blocked.
  `docker compose ... logs caddy`.
- **`migrate` fails with role/password errors** — the Postgres volume was
  initialized with different credentials. Either fix the role inside the
  container or (empty install only) `docker compose ... down -v` and re-launch.
- **Uploads accepted but session stuck in `processing`** — check
  `docker compose ... logs worker`; usually a missing/invalid
  `OPENAI_API_KEY`. Terminal failures land in the Redis dead-letter list and
  the session moves to `failed` with an audit event.
- **Browser calls fail with CORS errors** — set
  `PERCIVAL_CORS_ALLOWED_ORIGINS` in `.env.prod` (JSON array, exact origins)
  and `up -d` again.
- **WebSocket closes immediately with 4000** — key missing `sessions:write`
  scope, or sent as neither `Authorization: Bearer` nor `?token=`.
- **Transcript appears but no extraction or note** — check
  `docker compose ... logs worker`. On the shipped OpenAI setup the usual
  causes are an OpenAI account without credit (HTTP 429) or a request
  parameter the text model rejects (HTTP 400; adjust the profile in a catalog
  override, §9). With Claude selected: `ANTHROPIC_API_KEY` missing or
  rejected; or every Sonnet/Opus call returning HTTP 400 because the account
  lacks the refusal-fallback beta — set `refusal_fallback = "off"` on those
  two profiles in a catalog override (§9) and restart.
- **Startup log warns that a model retires soon** — expected for the two
  speech models until they are switched (§9); OpenAI shuts them down on
  2027-02-26.

## 9. Models: smoke test and swapping

Every AI model is a catalog entry. The packaged catalog
(`src/percival/aimodels/default_models.toml`) maps each pipeline role to a
profile that declares the provider, the model id, its capabilities and its
price. Nothing else in the code names a model.

**Smoke test** — one very short live call per role, printing pass/fail, the
model that answered, latency and estimated cost:

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  run --rm app python scripts/smoke_models.py --all        # or --role asr.batch
```

Exit code 0 = all passed, 1 = a failure, 2 = only out-of-credit or rate-limit
failures. Run it after first launch, after any key change and after any model
change.

**Switching a role to another profile already in the catalog** — set it in
`.env.prod`, run the smoke test, then recreate the containers:

```bash
PERCIVAL_MODEL_ROLES='{"asr.batch": "openai/gpt-transcribe", "asr.realtime": "openai/gpt-live-transcribe"}'
```

That example is the switch that must happen before 2027-02-26. The two
successor profiles have never been called live, so expect to adjust their
capability flags (for instance `turn_detection`) the first time.

**Running the analysis stages on OpenAI instead of Claude** — the catalog
ships two OpenAI text profiles that no role uses by default. With this line
the whole pipeline needs only `OPENAI_API_KEY` (no `ANTHROPIC_API_KEY`). It
is the setup chosen for the first test (2026-11-23) and `.env.prod.example`
ships with it active: the stronger model extracts the clinical facts, the
cheap one writes the note and fills templates from them.

```bash
PERCIVAL_MODEL_ROLES='{"llm.classifier": "openai/gpt-6-luna", "llm.extractor": "openai/gpt-6.2-sol", "llm.notes": "openai/gpt-6-luna", "llm.templates": "openai/gpt-6-luna", "llm.prediagnosis": "openai/gpt-6.2-sol"}'
```

Neither profile has been called live. The output formats the pipeline sends
were checked offline against OpenAI's strict structured-output rules on
2026-11-23 and all convert; the smoke test is still the first real call.
To try the cheap model on extraction too, change `llm.extractor` to
`openai/gpt-6-luna` and compare the facts on the same recordings. Remove the
line to go back to Claude (which then needs `ANTHROPIC_API_KEY`).

**Adding or editing a profile** — copy the packaged catalog to
`deploy/models.prod.toml`, edit it, uncomment the `PERCIVAL_MODELS_FILE` and
`volumes` lines under both `app` and `worker` in `docker-compose.prod.yml`,
smoke-test, restart. A new *provider* needs one adapter class and one registry
entry in code; a new *model* never does.

**Scripted profiles are refused here.** The catalog also ships
`fake/scripted-transcript` (ASR) and `fake/scripted` (LLM): scripted,
no-network stand-ins for development, tests and `scripts/demo_pipeline.py`.
With `PERCIVAL_ENV=prod` any role pointing at one of them stops the app and
worker at startup with a `Model catalog ... is invalid` error naming the role
(and is refused again at every resolution) — point the role back at a real
profile.

## Known limitations of this setup (accepted for beta, design.md D10)

- Single node: a VPS outage is an API outage. Mitigation: backups + the fact
  that the stack is one `git clone` + `.env.prod` away from rebuildable.
- Disk encryption is the provider's/host's responsibility — prefer a VPS plan
  with encrypted volumes, or enable LUKS at provision time.
- MinIO data (transient audio) is deliberately not backed up.
