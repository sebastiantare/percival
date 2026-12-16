# Percival API — Integration Guide

Percival is an API-first medical-scribe platform: your application creates a
consultation **session**, sends audio (live WebSocket stream or file upload),
and gets back an immutable **transcript**, a structured **clinical
extraction** in which every fact cites the transcript segments that support
it, a **clinical note** (SOAP or a specialty format) that a professional
edits and signs, and the consultation in **your own report formats**
(templates) — plus per-consultation **usage** for billing.

- **Base URL:** `https://<your-percival-host>/v1`
- **Machine-readable spec:** `GET /openapi.json` on the running service, or
  regenerate `openapi.json` at the repo root with
  `python scripts/export_openapi.py`. Interactive docs at `/docs`.
- **Status:** everything in §1–§14 is implemented. Sections marked
  **[Planned]** (§15) describe API that is designed but **not implemented
  yet**. As of 2026-11-23 no stage has run against a live model (no funded
  keys yet): the AI stages are tested end to end with scripted fake models.
- The API is versioned under `/v1`; published-contract changes are
  additive-only.

The pipeline, each stage a background job chained to the next:

```
session ─▶ audio (upload or stream) ─▶ transcript ─▶ extraction ─▶ note (draft) ─▶ edit ─▶ sign ─▶ addenda
             webhooks:            transcript.ready   extraction.completed  note.generated        note.signed
                                  session.completed        │
                                                           └─▶ outputs in your own templates (on request)
                                                               webhook: output.ready
```

---

## 1. Authentication

Every request needs a tenant API key (issued by Percival's operator; keys
start with `pcv_`):

```
Authorization: Bearer pcv_<secret>
```

Keys carry **scopes**; a request to an endpoint whose scope your key lacks
fails with `403 permission_denied`.

| Scope | Grants |
| --- | --- |
| `sessions:write` | Create/cancel sessions, upload or stream audio, re-run extraction, generate notes, edit/sign notes, add addenda, generate template outputs |
| `sessions:read` | Read sessions, transcripts, extractions, notes, lenses, templates, template outputs |
| `templates:write` | Register templates and dry-run them (§10) |
| `usage:read` | Read usage and estimated cost (§11) |
| `webhooks:manage` | Register webhook endpoints |
| `webhooks:read` | Read webhook delivery logs |
| `audit:read` | Query your tenant's audit log |

First integration test:

```
GET /v1/whoami
→ 200 {"tenant_id": "...", "api_key_id": "...", "scopes": ["sessions:write", ...]}
```

Unauthenticated liveness probe: `GET /v1/health`.

Resources are strictly tenant-isolated. A resource belonging to another
tenant returns **404** (never 403) — the API does not reveal existence.

## 2. Error model

All errors share one shape:

```json
{
  "error": {
    "code": "validation_failed",
    "message": "Human-readable explanation.",
    "request_id": "req_01J...",
    "details": { "optional": "structured context" }
  }
}
```

| HTTP | `code` | Meaning |
| --- | --- | --- |
| 401 | `authentication_failed` | Missing/invalid API key |
| 403 | `permission_denied` | Key lacks the required scope |
| 404 | `not_found` | No such resource in *your* tenant |
| 409 | `conflict` | Invalid state transition, or concurrent idempotent request |
| 409 | `note_signed` | The note is signed; it can no longer change (add an addendum) |
| 409 | `note_not_signed` | Addendum on a draft (edit its sections instead) |
| 409 | `note_version_conflict` | `expected_version` is no longer the note's current version |
| 422 | `validation_failed` | Bad request body/file/query |
| 500 | `internal_error` | Unexpected failure; report the `request_id` |
| 503 | `service_unavailable` | The job queue is down; nothing was started — retry |

Every response carries an `X-Request-Id` header — log it; it is the
correlation key for support. Error messages and details never contain
clinical text.

## 3. Idempotency

Any mutating request may carry an `Idempotency-Key` header (any unique string,
e.g. a UUID). Retrying with the same key within 24 h replays the stored
response (`Idempotency-Replayed: true` header) instead of re-executing.
A retry that arrives while the first attempt is still running gets `409`.

```
POST /v1/sessions
Idempotency-Key: 7c9e6679-7425-40de-944b-e07fc1f90ae7
```

Use this on session creation, audio upload, note generation, signing and
addenda — network retries then can't create duplicates.

## 4. Sessions

A **session** is one consultation. Lifecycle:

```
created ──(WS stream starts)──▶ active ──(stream ends)──▶ processing ──▶ completed
   │ └──(batch upload)─────────────────────────────────▶ processing        │
   └────────────── cancel / failure possible from any non-terminal state ──┴─▶ cancelled / failed
```

`completed`, `failed`, `cancelled` are terminal. `completed` means a final
transcript exists; extraction and the note follow asynchronously (§8, §9) and
never change the session's status.

### Create

```
POST /v1/sessions                       (scope: sessions:write)
{
  "professional_ref": "dr-garcia-123",   // your identifier for the clinician (required)
  "patient_ref": "pat-456",              // optional, your identifier — send a pseudonym, not a name
  "mode": "presential",                  // "presential" | "remote"
  "locale": "es-CL",                     // default "es-CL"
  "consent_attested": true,              // you attest patient consent was obtained
  "consent_method": "verbal"             // free text, e.g. "verbal", "signed-form"
}
→ 201
{
  "id": "01J8...",
  "status": "created",
  "professional_ref": "dr-garcia-123",
  "patient_ref": "pat-456",
  "mode": "presential",
  "locale": "es-CL",
  "consent_attested": true,
  "created_at": "2026-08-16T14:03:11Z"
}
```

Percival stores only your opaque `professional_ref`/`patient_ref` — identity
management stays in your application.

### Read / cancel

```
GET  /v1/sessions/{session_id}          (scope: sessions:read)
POST /v1/sessions/{session_id}/cancel   (scope: sessions:write) → 200, or 409 if terminal
```

The session also returns `consent_method` and `consent_attested_at`, and,
when `status` is `failed`, `error_code` and `error_stage` (below); these are
`null` otherwise.

### Consent attestation

A tenant can be configured as **`consent_required`** (set by the operator
when the tenant is created). For such a tenant, audio is refused for a
session without a consent attestation: the batch upload answers `409` with
error code `consent_required`, and the stream handshake answers
`{ "type": "error", "code": "consent_required" }` and closes with 4005. The
session stays `created`; nothing is stored. Attest at creation
(`consent_attested: true`) or afterwards:

```
POST /v1/sessions/{session_id}/consent  (scope: sessions:write)
{ "consent_method": "verbal" }          // optional, max 50 characters
→ 200 (the session)                     // 409 once processing started or the session ended
```

Attesting is idempotent: an already attested session keeps its first
attestation. Attestations (`session.consent_attested`) and refused attempts
(`session.consent_missing`) are audit-logged (§13). Tenants without the flag
behave as before.

### Why a session failed

A session that cannot produce a transcript ends **`failed`** — never stuck in
`processing`, never `completed` without a transcript. The reason is an error
code, returned by `GET /v1/sessions/{id}` as `error_code` together with
`error_stage` (`transcription` = the batch job of an upload, `realtime` =
live transcription of a stream), and carried by the `session.failed` webhook
(§12) and the `session.transcription_failed` audit event (§13). Failed
sessions from before these fields existed may show `null`.

| `error_code` | Path | Meaning |
| --- | --- | --- |
| `no_speech_detected` | both | The transcription ran but recognised no speech (silence, noise). No transcript is stored. |
| `stream_format_unsupported` | stream | The stream's codec/sample rate cannot be transcribed live (§6). Audio was stored, not transcribed. |
| `realtime_unavailable` | stream | Live transcription could not start or broke mid-stream (provider refused, e.g. rate limiting; or no provider credentials). |
| `asr_provider_error` | upload | The speech-recognition provider rejected the request (final). |
| `asr_provider_unavailable` | upload | Provider rate-limited / unreachable / 5xx on every retry. |
| `transcription_timeout` | upload | The transcription attempt ran out of time on every retry. |
| `transcription_input_missing` | upload | The uploaded audio was no longer in storage. |
| `transcription_result_invalid` | upload | The provider's answer did not validate. |
| `transcription_storage_failed` / `transcription_storage_unavailable` | upload | Object storage refused / was unreachable. |
| `transcription_persistence_failed` / `transcription_store_unavailable` | upload | Storing the transcript failed. |
| `transcription_enqueue_failed` | upload | The upload was received but could not be queued (the upload call itself answered 503). |

## 5. Batch audio upload

For pre-recorded consultations. Session must be in `created` state.

```
POST /v1/sessions/{session_id}/audio    (scope: sessions:write)
Content-Type: multipart/form-data; field name: file
→ 202 {"session_id": "01J8...", "status": "processing"}
```

- Formats (sniffed from content, not filename): **WAV, MP3, M4A, OGG, WebM**.
  Unsupported content → `422`.
- Max size: 500 MB.
- `202` means *accepted*: transcription runs asynchronously with retries.
  Completion is signaled by the `transcript.ready` and `session.completed`
  webhooks (§12) — or poll `GET /v1/sessions/{id}` until `status` is
  `completed` (then fetch the transcript) or `failed` (§4).

## 6. Real-time audio streaming (WebSocket)

For live consultations, with live interim transcription.

```
wss://<host>/v1/sessions/{session_id}/stream
```

**Auth:** `Authorization: Bearer pcv_...` header, or — for browsers, which
cannot set WebSocket headers — `?token=pcv_...` query parameter. Requires
`sessions:write`.

### Protocol

First client message must be the JSON handshake:

```json
{ "type": "start", "codec": "pcm16", "sample_rate": 24000 }
```

Codecs: `pcm16` or `opus` (anything else: error `unsupported_codec`, close
4003). `sample_rate` is required, an integer in Hz the codec takes —
`pcm16`: 8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000;
`opus`: 8000, 12000, 16000, 24000, 48000. A missing, non-integer or other
value gets `{ "type": "error", "code": "unsupported_sample_rate" }` and
close 4003, and the session is left unchanged. Server replies:

```json
{ "type": "started", "session_id": "01J8...", "resumed_from": null, "live_transcription": true }
```

`resumed_from` is the last acknowledged sequence number when reconnecting
(`null` on a fresh session) — resume sending from the chunk after it.

`live_transcription` says whether this stream will be transcribed. **Only
`pcm16` at `24000` Hz is transcribed live** (the realtime speech-recognition
format). Any other codec or rate — and any stream when the deployment has no
realtime provider credentials — is still acknowledged and stored, but gets no
transcript, and the reply says so up front:

```json
{ "type": "started", "session_id": "01J8...", "resumed_from": null,
  "live_transcription": false, "live_transcription_error": "stream_format_unsupported" }
```

When the stream ends (`end` or the idle timeout) such a session becomes
**`failed`** with that error code (`stream_format_unsupported`, or
`realtime_unavailable` for missing credentials) — a `{ "type": "state",
"status": "failed" }` message and a `session.failed` webhook. Re-encode to
pcm16 @ 24 kHz on the client (see `web/demo.html`) to get a transcript.

**Audio chunks** are binary frames: a **4-byte big-endian sequence number**
followed by raw audio bytes. Start at seq 0 (any monotonically increasing
scheme works), one chunk per frame. Each chunk is acknowledged:

```json
{ "type": "ack", "seq": 17 }                       // stored
{ "type": "ack", "seq": 17, "duplicate": true }    // already had it (safe on resend)
{ "type": "ack", "seq": 17, "discarded": true }    // received while paused, not stored
{ "type": "gap", "expected": 18, "got": 25 }       // missing chunks reported, stream continues
```

**Control messages** (client → server, JSON text frames):

```json
{ "type": "pause" }   → { "type": "state", "status": "paused" }
{ "type": "resume" }  → { "type": "state", "status": "active" }
{ "type": "end" }     → { "type": "state", "status": "processing" }  // then "completed" or "failed"
```

**Live transcription** (server → client), on live-transcribed streams:

```json
{ "type": "transcript", "partial": true, "item_id": "...", "delta": "el paciente refiere" }
{ "type": "transcript", "partial": false, "segment": {
    "index": 4, "text": "El paciente refiere dolor abdominal.",
    "start_seconds": 12.4, "end_seconds": 15.1,
    "confidence": 0.93, "low_confidence": false } }
```

Final segments are already persisted when you receive them — a client crash
never loses transcribed speech. `start_seconds`/`end_seconds` count seconds
of audio accepted for the session, across reconnects: segments after a
reconnect continue from the audio already acknowledged. Turns in which no speech was recognised
produce no segment. If **no** turn of the whole stream contained speech, the
session ends `failed` with `no_speech_detected` instead of `completed`.

**Live transcription lost mid-session.** If the speech-recognition provider
refuses the live session (e.g. rate limiting) or drops it mid-stream, you
receive

```json
{ "type": "error", "code": "realtime_unavailable", "message": "..." }
```

and the connection stays open: keep sending audio, it is still acknowledged
and stored. No transcript covers that audio, though, so when the stream
ends the session becomes **`failed`** with `"error_code":
"realtime_unavailable"`. Reconnecting the same session does not retry live
transcription (the reconnect's `started` says `live_transcription: false`
with the original error code); create a new session to try again.

### Disconnects and timeouts

- On network loss, reconnect to the same URL and re-handshake; `resumed_from`
  tells you where to resume. Re-sending already-acked chunks is harmless.
- If nothing reconnects within the idle timeout (default **15 minutes**), the
  session finalizes on its own with the audio received so far and is marked
  interrupted: `completed` if it has a transcript, otherwise `failed` with
  the codes above.

### Close codes (4000-range = application)

| Code | Meaning |
| --- | --- |
| 4000 | Auth failed / missing `sessions:write` |
| 4001 | Session not found |
| 4002 | Session not in a streamable state |
| 4003 | Unsupported codec or sample rate |
| 4004 | Protocol error (bad handshake) |
| 4005 | Consent attestation required (`consent_required` tenant, §4) |
| 1000 | Clean close after `end` |

## 7. Transcripts

```
GET /v1/sessions/{session_id}/transcript    (scope: sessions:read)
→ 200
{
  "id": "01J8...",
  "session_id": "01J8...",
  "text": "…full transcript…",
  "language": "es",
  "duration_seconds": 1180.4,
  "provider": "openai",
  "model": "whisper-1",
  "profile_key": "openai/whisper-1",
  "locale_pack_used": "es-CL",
  "locale_pack_fallback": false,
  "timing_source": "provider",
  "segments": [
    {
      "id": "01J8SEG...",          // stable ULID — provenance target for all later artifacts
      "index": 0,
      "text": "Buenos días, ¿qué le trae por acá?",
      "start_seconds": 0.0,
      "end_seconds": 2.6,
      "speaker_label": null,
      "confidence": 0.97,
      "low_confidence": false
    }
  ]
}
```

`404` until the first segment is final. The transcript is **immutable ground
truth**: it is never edited after finalization. Treat `low_confidence: true`
segments as needing human review (facts citing them are flagged, §8).

- `timing_source` says where segment `start_seconds`/`end_seconds` came from:
  `provider` (the speech-recognition provider's own timestamps),
  `audio_clock` (live streaming: Percival's count of audio seconds per spoken
  turn) or `estimated` (the model returned plain text; sentence timings are
  spread proportionally over the audio). Segment `id`s, not timestamps, are
  the provenance targets.
- `confidence` is `null` when the model reports none.
- `model` names whichever model the deployment's catalog assigned;
  `profile_key` is that catalog profile (`null` on transcripts made before it
  was recorded).
- `speaker_label` is not populated yet (§15).

Audio is **not retained**: under the default policy, all audio objects of a
session are deleted the moment its transcript finalizes (audit-logged as
`session.audio_discarded`), with a storage TTL as backstop. The audio of a
`failed` session is left to that TTL (default 2 days).

## 8. Clinical extraction

Once a session is `completed`, Percival extracts a structured clinical record
from its transcript (the `llm.extractor` model), automatically. Every fact
carries its provenance:

```json
{ "value": "dolor abdominal epigástrico", "spans": ["01J8SEG..."], "confidence": 0.91, "flags": [] }
```

- `spans` — transcript segment ids (§7) that state the fact; never empty.
- `confidence` — the extraction model's own probability (0–1) that the fact
  is stated as written and placed in the right section.
- `flags` — `needs_review` plus why: `uncertain` (the model marked it
  ambiguous), `weak_grounding` (only partial word overlap with the cited
  segments, or a number not found there), `low_asr_confidence` (a cited
  segment is `low_confidence`), `low_extraction_confidence` (confidence below
  the deployment's threshold, default 0.7).

**`needs_review`** is the one flag to route on: the fact is kept, but a
professional should check it against the cited segments before relying on
it. It does not depend only on speech-recognition confidence — some models
report none.

**Grounding (no invention):** a fact whose citations resolve to no segment,
or whose value has no lexical support in the cited segments, is **dropped**,
not guessed; `dropped_facts` lists where and why (path and reason, never the
value).

```
GET  /v1/sessions/{session_id}/extraction             (scope: sessions:read)  latest version; ?version=N
GET  /v1/sessions/{session_id}/extraction/versions    (scope: sessions:read)  every version, oldest first
POST /v1/sessions/{session_id}/extraction/rerun       (scope: sessions:write) → 202 {"session_id", "status": "queued", "job_id"}
```

```json
{
  "id": "01J9EXT...", "session_id": "01J8...", "transcript_id": "01J8TR...",
  "version": 1, "status": "completed", "trigger": "auto",
  "created_at": "...",
  "summary": { "fact_count": 29, "needs_review_count": 4, "dropped_count": 0, "overall_confidence": 0.9 },
  "provenance": { "provider": "anthropic", "model": "...", "requested_model": "...",
                  "profile_key": "anthropic/claude-sonnet-5-5",
                  "prompt_name": "clinical.extract", "prompt_version": 2 },
  "payload": {
    "chief_complaint": { "value": "...", "spans": ["..."], "confidence": 0.93, "flags": [] },
    "history_of_present_illness": [ ... ],
    "symptoms": [ { "name": {...}, "negated": true, "onset": {...}, "severity": {...} } ],
    "vital_signs": { "blood_pressure": [ { "value": {"systolic": 128, "diastolic": 82, "unit": "mmHg"}, ... } ],
                     "heart_rate": [ { "value": {"value": 76, "unit": "bpm"}, ... } ], ... },
    "current_medications": [ { "name": {...}, "dose": {...}, "route": {...}, "frequency": {...},
                               "duration": {...}, "normalization": {...} } ],
    "allergies": [ { "substance": {...}, "reaction": {...} } ],
    "no_known_allergies": { "value": true, ... },
    "personal_pathological_history": [ ... ], "family_history": [ { "condition": {...}, "relative": {...} } ],
    "physical_examination": [ ... ],
    "assessment": [ { "description": {...}, "code_candidates": [] } ],
    "plan": { "prescribed_medications": [...], "tests_ordered": [...], "non_pharmacological": [...], "follow_up": [...] },
    "patient_education": [ ... ]
  },
  "dropped_facts": [ { "path": "allergies[2].substance", "reason": "no_lexical_support" } ],
  "usage": { "input_tokens": 1066, "output_tokens": 890, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0, "cost_usd": 0.011, "latency_seconds": 4.2, "llm_attempts": 1 }
}
```

**Transcript review (passages to confirm).** Speech recognition gets some
passages wrong, and a wrong passage that no fact cites carries no flag. So
with each extraction a second model (`llm.classifier`) reads the transcript
and lists what a professional should confirm, in `transcript_review`:

```json
"transcript_review": {
  "status": "completed",                 // "failed": the review could not be made (see error_code)
  "error_code": null,
  "confidence_threshold": 0.7,           // warnings below it are not listed
  "suppressed_count": 1,
  "issues": [
    { "segment_ids": ["01J8SEG6...", "01J8SEG7..."],
      "kind": "answer_mismatch",         // | unintelligible | contradiction | implausible_value
      "message": "Confirmar a qué se refiere «Sí, 24 horas»: no encaja con la pregunta.",
      "confidence": 0.99 }
  ],
  "provenance": { "provider": "...", "model": "...", "profile_key": "...",
                  "prompt_name": "transcript.review", "prompt_version": 1 },
  "usage": { "input_tokens": 1898, "output_tokens": 1969, "cost_usd": 0.0012, "latency_seconds": 14.7, ... }
}
```

- `kind`: `answer_mismatch` (an answer that does not fit its question),
  `unintelligible` (words that make no sense in context), `contradiction`
  (two statements that disagree; both sides are cited), `implausible_value`
  (a number or unit that cannot be right).
- `confidence` is the model's own probability (0–1) that the passage needs
  confirming. The deployment's threshold (default 0.7) decides what is
  listed; `suppressed_count` says how many fell below it.
- `message` is written for the professional, in the transcript's language,
  and quotes the transcript: treat it as clinical text. It never says what
  was actually said.
- A warning changes nothing else: the transcript, the facts and their flags
  are as they would be without it. Show the warnings next to the transcript
  and let the professional correct the note. There is no API yet to answer
  a warning (§15).
- Best effort: `status: "failed"` (with `error_code`, e.g. `llm_refusal`,
  `transcript_review_timeout`) leaves the extraction itself complete. The
  key is absent when no review was attempted (switched off, no credentials
  for the model, a failed extraction, or a version older than the feature).
  `summary.transcript_issue_count` repeats the number of listed warnings.
- In usage (§11) the review is a second run of the `extraction` stage,
  marked `"step": "transcript_review"`, with its own model and cost.

- Absent information is an absent field (or an empty list) — never a guessed
  value.
- Values are in the speakers' own Spanish words. `normalization` on a
  medication is an advisory match against the session's locale pack (brand →
  generic); it never replaces the stated name.
- `code_candidates` (CIE-10) are always empty today (§15).
- Versions are immutable. A re-run (e.g. after a model upgrade) adds a new
  version; earlier versions stay readable. A failed run is stored too
  (`status: "failed"`, `error_code`, no payload), so the history shows every
  attempt. Re-run needs a `completed` session with a transcript (else 409).
- Completion: webhook `extraction.completed` or `extraction.failed` (§12).

## 9. Clinical notes

When an extraction version completes, Percival writes a draft note from it in
the default lens (SOAP) — from the extracted facts, never from the raw
transcript — with section-level provenance. A professional reviews, edits and
signs it.

### Lenses (formats)

```
GET /v1/note-lenses     (scope: sessions:read)
→ 200 {"default": "soap", "lenses": [{"key": "soap", "version": 1, "name": "Nota SOAP",
        "description": "...", "sections": [{"key": "subjetivo", "heading": "Subjetivo"}, ...]}, ...]}
```

Built in: `soap` (Subjetivo / Objetivo / Análisis / Plan), `gastroenterology`,
`surgical_postop`, `emergency`.

### Generate, list, read

```
POST /v1/sessions/{session_id}/notes          (scope: sessions:write)   body optional: {"lens": "gastroenterology"}
→ 202 {"session_id", "status": "queued", "job_id", "lens", "extraction_id", "extraction_version"}
GET  /v1/sessions/{session_id}/notes          (scope: sessions:read)    the session's notes, oldest first
GET  /v1/notes/{note_id}                      (scope: sessions:read)    ?version=N; ?format=json|markdown|text
GET  /v1/notes/{note_id}/versions             (scope: sessions:read)
```

Each request makes a **separate note** from the session's latest completed
extraction (409 if there is none); regenerating in another lens never
changes an existing note. Completion: `note.generated` / `note.failed`
webhooks.

```json
{
  "id": "01J9NOTE...", "session_id": "...", "lens": "soap", "lens_version": 1,
  "title": "Gastritis aguda", "status": "draft", "trigger": "auto",
  "extraction_id": "...", "extraction_version": 1,
  "current_version": 1, "version": 1, "needs_review_count": 4,
  "author": { "type": "ai", "ref": null, "change_kind": "generated" },
  "review_section_keys": ["subjetivo", "analisis"],
  "sections": [
    {
      "key": "subjetivo", "heading": "Subjetivo", "content": "…",
      "authorship": "ai",
      "provenance_spans": ["01J8SEG...", "..."],
      "cited_facts": [ { "path": "allergies[0].substance", "spans": ["01J8SEG..."], "needs_review": false } ],
      "needs_review": true, "needs_review_count": 3,
      "review_reasons": ["fact_needs_review"]
    }
  ],
  "addenda": [],
  "discarded_citations": [],
  "uncited_facts": [],
  "provenance": { "provider": "...", "model": "...", "profile_key": "...", "prompt_name": "clinical.note", "prompt_version": 1 },
  "usage": { "input_tokens": 1171, "output_tokens": 506, ... }
}
```

- **Provenance:** a section's `provenance_spans` are exactly the union of the
  spans of the facts it cites (`cited_facts`, by extraction path) — inherited
  from the extraction, never asserted by the note model. Text the model wrote
  without citing a valid fact is discarded (`discarded_citations` says where,
  never what), so the section is stored empty.
- **Review:** `needs_review` on a section, with `review_reasons`:
  `fact_needs_review` (a cited fact is flagged, §8), `number_not_in_cited_facts`
  (the text has a number — a dose, a value — that no cited fact contains),
  `citations_discarded`. `review_section_keys` lists the sections to check
  before signing; `uncited_facts` lists extraction facts the draft left out.
- **Formats:** `?format=markdown` and `?format=text` render the note for
  pasting into an EHR: title, non-empty sections, the signature line and the
  addenda — no ids, flags or provenance.

```
GET /v1/notes/{note_id}/sections/{key}/provenance     (scope: sessions:read)   ?version=N; ?fact=plan.prescribed_medications[0]
→ 200 {"note_id", "version", "section_key", "heading", "authorship", "provenance_spans",
       "cited_facts": [...], "segments": [ <transcript segments, in transcript order> ]}
```

### Edit, sign, addenda

`professional_ref` is your own reference for the professional acting; it is
trusted under your API key (Percival does not authenticate individual
professionals) and recorded on the version, signature or addendum and in the
audit log.

```
PATCH /v1/notes/{note_id}/sections/{key}      (scope: sessions:write)
{ "content": "…", "professional_ref": "dr-garcia-123", "expected_version": 1, "heading": "…" }
→ 200 <the note at its new version>
```

- Editing a section makes a **new version** (earlier versions stay readable);
  its `authorship` becomes `human_edited` and it keeps its provenance. A key
  the note does not have **adds** a section (`human_added`, no provenance;
  `heading` required). An unchanged submission writes no version.
- `expected_version` (optional): refused with `409 note_version_conflict`
  unless it is the current version.
- A signed note refuses edits with `409 note_signed` (the attempt is
  audited).

```
POST /v1/notes/{note_id}/sign                 (scope: sessions:write)
{ "professional_ref": "dr-garcia-123", "expected_version": 2 }
→ 200 <the note, "status": "signed", "signed_by", "signed_at", "signed_version">
```

Signing is once: draft → signed, then the note and its versions are frozen
(the database enforces it too). Pass the version the professional reviewed as
`expected_version`, so a signature never covers a change they did not see.
Emits `note.signed`.

```
POST /v1/notes/{note_id}/addenda              (scope: sessions:write)
{ "content": "…", "professional_ref": "dr-garcia-123" }
→ 201 {"id", "note_id", "sequence": 1, "content", "author_ref", "created_at"}
```

Corrections after signing are addenda, linked to the signed note, which
itself never changes. On a draft: `409 note_not_signed`.

## 10. Output templates (your own formats)

Register your report or form format once — a JSON Schema in which every
field carries a `description` of the clinical information it expects —
and get any session back in exactly that shape: validated against your
schema, every filled field traceable to transcript segments, every empty
field listed with why. The full playbook, supported schema shape, formatting
rules (`x-percival-format`) and deterministic bindings
(`x-percival-source`) are in **[docs/templates-onboarding.md](../templates-onboarding.md)**,
with a worked example.

```
POST /v1/templates                       (scope: templates:write)  register; same name = next version
GET  /v1/templates                       (scope: sessions:read)    built-ins + your templates (latest versions)
GET  /v1/templates/{name}                (scope: sessions:read)    ?version=N
GET  /v1/templates/{name}/versions       (scope: sessions:read)
POST /v1/templates/dry-run               (scope: templates:write)  {"draft": {...}} or {"template", "version"}
POST /v1/sessions/{session_id}/outputs   (scope: sessions:write)   {"template", "version"?}
GET  /v1/sessions/{session_id}/outputs   (scope: sessions:read)
GET  /v1/outputs/{output_id}             (scope: sessions:read)
GET  /v1/outputs/{output_id}/provenance  (scope: sessions:read)    ?field=<path>
```

- **Registration** validates the schema: a field without a description, or
  a construct Percival cannot fill (recursion, remote `$ref`, unions beyond
  nullable, `allOf`, …), is `422 template_invalid` naming the field and the
  construct (`details.problems`). Warnings (e.g. a required field with no
  valid empty value) do not block it. Built-in names are reserved (409).
  Identical content re-registered returns the existing version (200).
- **Versions are immutable**; an edit is a new version, and outputs keep
  the version that produced them.
- **Built-ins**, no registration needed: `soap-json` (the latest SOAP note,
  one string per section), `note-text` (the latest note as plain text),
  `full-extraction` (the canonical clinical model, §8).
- **Generating**: built-ins and templates whose every field is bound come
  back inline (`201`, the output in the body). Templates with fields the
  mapper model fills are queued (`202 {"output_id", "job_id", …}`); then
  `output.ready` (or `output.failed`) and `GET /v1/outputs/{output_id}`. 409
  when the session has no completed extraction (or no note, for the note
  built-ins); 422 for an unknown template or version, or
  `template_required_field_unfilled` when a required field with no empty
  value cannot be filled.
- **The output**: `document` (conforms to your schema; its keys follow the
  order of your schema's `properties`, nested objects and list items
  included — also on dry-run), `unmapped_fields`
  (`path`, `reason`: `not_mentioned` | `ambiguous` | `low_confidence` |
  `invalid`, `source`, `detail`), `review_fields` (filled fields to check),
  `provenance` (model/prompt) and `usage`. Nothing is ever fabricated to
  fill a field: a mapper value must cite existing extraction facts, and a
  value whose only support is flagged `needs_review` is left empty
  (`low_confidence`) unless the template sets `accept_low_confidence`.
- **Provenance** per field: the extraction facts it was built from and the
  transcript segments they cite.
- **Dry-run** renders against a bundled synthetic consultation: no output is
  stored and no usage is created. If the mapper model cannot be called, it
  still answers 200 with bound fields filled and the others listed as
  `model_unavailable` (see `model` in the response).

## 11. Usage

What each consultation used, read from what the stages stored — the
transcript's audio seconds and the ASR profile's list price recorded on it,
each extraction version's, each note draft's and each template output's
token counts and cost (`templates`, added with §10: a run per stored output;
built-ins and fully bound templates cost nothing; dry-runs are not counted).
**Every money figure is an estimate from the model catalog's list prices at
the time the artifact was produced** (`"estimate": true`, USD); it is not an
invoice and excludes provider discounts, taxes, and attempts that failed
without storing an artifact (e.g. a note generation that failed for good).

```
GET /v1/sessions/{session_id}/usage            (scope: usage:read)
→ 200
{
  "session_id": "01J8...", "session_status": "completed",
  "estimate": true, "currency": "USD", "pricing": "Estimated cost in USD from the model catalog's list prices ...",
  "transcription": [ { "transcript_id": "...", "provider": "openai", "model": "whisper-1",
                       "profile_key": "openai/whisper-1", "audio_seconds": 1180.4, "audio_minutes": 19.6733,
                       "price_per_minute_usd": 0.006, "estimated_cost_usd": 0.11804, "priced": true, ... } ],
  "extraction":    [ { "artifact_id": "<extraction id>", "version": 1, "status": "completed", "model_called": true,
                       "profile_key": "...", "input_tokens": 9000, "output_tokens": 2500, "cache_read_input_tokens": 0,
                       "cache_creation_input_tokens": 0, "llm_attempts": 1, "estimated_cost_usd": 0.043, "priced": true, ... } ],
  "notes":         [ { "artifact_id": "<note id>", "version": 1, "status": "signed", "lens": "soap", ... } ],
  "stages": { "transcription": <totals>, "extraction": <totals>, "notes": <totals> },
  "total":  { "runs": 3, "audio_seconds": 1180.4, "audio_minutes": 19.6733, "input_tokens": ..., "output_tokens": ...,
              "cache_read_input_tokens": ..., "cache_creation_input_tokens": ..., "estimated_cost_usd": ..., "unpriced_runs": 0 }
}
```

```
GET /v1/usage?from=2026-11-01&to=2026-12-01    (scope: usage:read)
→ 200
{
  "period_start": "2026-11-01T00:00:00Z", "period_end": "2026-12-01T00:00:00Z",
  "estimate": true, "currency": "USD", "pricing": "...",
  "consultations": 412,
  "audio_seconds": 488123.0, "audio_minutes": 8135.3833,
  "tokens": { "input": ..., "output": ..., "cache_read_input": ..., "cache_creation_input": ... },
  "estimated_cost_usd": { "transcription": ..., "extraction": ..., "notes": ..., "total": ... },
  "features": { "transcription": 412, "extraction": 415, "extraction_failed": 1, "note_generated": 430, "note_signed": 398 },
  "unpriced": { "transcription": 0, "extraction": 0, "notes": 0 }
}
```

- `from` (inclusive) and `to` (exclusive): ISO dates or date-times; no
  offset means UTC. Default: the current UTC calendar month. `from` must be
  earlier than `to` (else 422).
- Each artifact counts in the period it was produced: a transcript when it
  was made, an extraction version or note draft when it was stored, a
  signature when it was signed. `consultations` = sessions with a transcript
  produced in the period.
- `features` counts runs (re-runs and extra lenses included).
- For a live stream, audio seconds are the audio clock at the end of the last
  recognised turn (trailing silence is not counted).
- A run without a recorded price (transcripts made before 2026-11-23) is
  counted, reported under `unpriced` / `priced: false`, and left out of the
  cost — never priced by guessing.

## 12. Webhooks

Register an HTTPS endpoint to be notified instead of polling:

```
POST /v1/webhooks                     (scope: webhooks:manage)
{ "url": "https://your-app.example.com/percival-events", "event_types": [] }
→ 201 { "id": "01J8WH...", "url": "...", "secret": "<hex>", "event_types": [], "is_active": true }
```

- HTTPS is mandatory. Empty `event_types` = subscribe to everything.
- Store the returned `secret` — it signs every delivery.

**Delivery format** — `POST` to your URL:

```
Content-Type: application/json
X-Percival-Event: session.completed
X-Percival-Signature: <hex HMAC-SHA256 of the raw request body, keyed with your secret>

{"session_id": "01J8..."}
```

Verify before trusting (constant-time compare):

```python
import hashlib, hmac

def verify(secret: str, raw_body: bytes, signature_header: str) -> bool:
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)
```

Respond with any 2xx within 10 s. Failures are retried with exponential
backoff (30 s doubling, capped at 6 h per gap) for at least 24 h; a
delivery whose attempt fails more than 24 h after the event is given up.
**Deliveries may repeat — make your handler idempotent** (key on event + the
resource id in the payload).

### Events

Payloads carry ids, counts, codes and statuses only — never clinical text.

| Event | When | Payload |
| --- | --- | --- |
| `transcript.ready` | The transcript is final and readable | `session_id`, `transcript_id`, `segment_count` |
| `session.completed` | Transcription done, audio discarded | `session_id` |
| `session.failed` | No transcript could be produced (§4) | `session_id`, `status: "failed"`, `error_code`, `error_stage` (`transcription`/`realtime`) |
| `extraction.completed` | An extraction version was stored | `session_id`, `extraction_id`, `version`, `status`, `trigger` (`auto`/`rerun`), `needs_review_count`, `overall_confidence`, `error_code` (null) |
| `extraction.failed` | An extraction run failed for good (a failed version is stored) | same fields; `status: "failed"`, `error_code` (e.g. `llm_refusal`, `llm_rate_limited`, `llm_schema_validation_failed`, `extraction_timeout`) |
| `note.generated` | A draft note was stored | `session_id`, `note_id`, `version`, `status: "draft"`, `lens`, `lens_version`, `extraction_id`, `extraction_version`, `trigger` (`auto`/`request`), `job_id`, `needs_review_count` |
| `note.failed` | A note generation failed for good (no note is stored) | `session_id`, `status: "failed"`, `lens`, `extraction_id`, `trigger`, `job_id`, `error_code` (e.g. `llm_refusal`, `note_input_missing`, `note_timeout`) |
| `note.signed` | A note was signed | `session_id`, `note_id`, `version` (signed version), `status: "signed"`, `lens`, `signed_by`, `signed_at` |
| `output.ready` | A template output was stored (§10) | `session_id`, `output_id`, `status: "ready"`, `template`, `template_version`, `builtin`, `extraction_id`, `extraction_version`, `note_id`, `note_version`, `mode` (`inline`/`queued`), `job_id`, `filled_field_count`, `unmapped_field_count`, `needs_review_count` |
| `output.failed` | A template output could not be produced (nothing is stored) | `session_id`, `output_id`, `status: "failed"`, `template`, `template_version`, `job_id`, `error_code` (e.g. `llm_refusal`, `template_required_field_unfilled`, `templates_timeout`) |

For one consultation the normal order is `transcript.ready`,
`session.completed`, `extraction.completed`, `note.generated`, then
`note.signed` when the professional signs. `extraction.completed` and
`note.generated` repeat for every re-run or extra lens.

Delivery log:

```
GET /v1/webhooks/{endpoint_id}/deliveries?limit=100    (scope: webhooks:read)   newest first
```

Each delivery's `status` is `pending` (not attempted yet), `success`,
`failed` (retried at `next_retry_at`) or `exhausted` (given up after the
24 h window, or the endpoint was deactivated).

## 13. Audit log

Every significant action on your tenant's data is recorded append-only (the
database refuses to update or delete audit events):

```
GET /v1/audit-events?limit=100    (scope: audit:read)   newest first
→ 200 [ { "id": "...", "created_at": "...", "actor_type": "api_key", "actor_id": "...",
          "action": "session.audio_discarded", "resource_type": "session",
          "resource_id": "01J8...", "details": {"deleted_count": 3} } ]
```

Actions include `session.created`, `session.audio_uploaded`,
`session.cancelled`, `session.transcribed`, `session.audio_discarded`,
`session.transcription_failed` (with `error_code`),
`session.realtime_unavailable`, `extraction.completed`, `extraction.failed`,
`extraction.rerun_requested`, `note.requested`, `note.generated`,
`note.failed`, `note.section_edited`, `note.section_added`,
`note.edit_rejected`, `note.signed`, `note.addendum_added`,
`template.registered`, `template.dry_run`, `output.requested`,
`output.generated`, `output.failed`, `session.consent_attested`,
`session.consent_missing`, and `*.enqueue_failed`. `details` carry ids,
names, counts, codes, model/prompt names and professional references — never
clinical text.

Reads of clinical content are audited too, one event per request:
`transcript.read` (`GET .../transcript`), `extraction.read`
(`GET .../extraction`), `note.read` (`GET /v1/notes/{id}` in any format, and
section provenance) and `output.read` (`GET /v1/outputs/{id}` and its
provenance). Each carries the resource id, `actor_id` (the API key that read)
and `details.session_id` (plus a version or view name). List endpoints
(`.../notes`, `.../outputs`, `.../extraction/versions`, note versions) return
metadata only and are not audited.

## 14. Data and models

- Which AI model serves each stage is configuration (a model catalog), not
  code; the transcript, every extraction version and every note draft record
  the provider, model, catalog profile and prompt version that produced them
  (`provenance`), and their usage.
- Content sent to model providers: the audio (speech recognition), the
  transcript segments (extraction), the extracted facts (note writing) and
  the extracted facts with your template's field descriptions (template
  fields without a binding).
  Percival logs, errors, audit details and webhooks carry no clinical text.

---

## 15. [Planned] Upcoming API surface (not yet implemented)

Everything below is design contract, not running code (see
`openspec/changes/add-percival-platform/specs/`). Shapes may change until
shipped; anything here ships as additive `/v1` endpoints.

### Transcript enrichment

Speaker-role inference (professional/patient/other, populating
`speaker_label`), normalization annotations and non-clinical-chatter
classification, as versioned annotations with correction endpoints. The raw
transcript never changes. Until then every non-empty segment goes to the
extraction model.

### Answering a transcript warning, and listening to the passage

A way for the professional to answer a `transcript_review` warning (§8) —
confirm the passage or state what was said — stored as an annotation next to
the immutable transcript and taken into account by a re-run of the
extraction. And, for tenants that choose to retain audio, a way to fetch the
audio of a segment to listen to it; today audio is discarded when the
transcript finalizes (§7), so an application that wants playback keeps its
own copy while the consultation is open, as `web/consulta.html` does.

### CIE-10 coding

Candidate CIE-10/ICD-10 codes on `assessment[].code_candidates`, with
confidence (the field exists and is always empty today).

### Pre-diagnosis support (M4, opt-in per tenant)

Ranked differential diagnoses with evidence for/against and suggested
confirmatory tests, plus red-flag alerts. Always `advisory: true`; never
inserted into notes without explicit professional action.

### Analytics, entitlements and rate limiting (M4)

Per-professional/specialty consultation stats, time-saved estimates,
per-tenant feature entitlements, and rate limiting (429 + `Retry-After`).
Usage metering (§11) is already live.

---

## Appendix A — Quick start (curl)

```bash
BASE="https://<host>/v1"; KEY="pcv_..."

curl -s -H "Authorization: Bearer $KEY" "$BASE/whoami"

SESSION=$(curl -s -X POST "$BASE/sessions" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"professional_ref":"dr-1","mode":"presential","consent_attested":true}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

curl -s -X POST "$BASE/sessions/$SESSION/audio" \
  -H "Authorization: Bearer $KEY" -F "file=@consulta.mp3"

# …wait for the webhooks (or poll the session), then:
curl -s -H "Authorization: Bearer $KEY" "$BASE/sessions/$SESSION/transcript"
curl -s -H "Authorization: Bearer $KEY" "$BASE/sessions/$SESSION/extraction"

NOTE=$(curl -s -H "Authorization: Bearer $KEY" "$BASE/sessions/$SESSION/notes" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["notes"][0]["id"])')
curl -s -H "Authorization: Bearer $KEY" "$BASE/notes/$NOTE?format=markdown"

curl -s -X POST "$BASE/notes/$NOTE/sign" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"professional_ref":"dr-1","expected_version":1}'

curl -s -H "Authorization: Bearer $KEY" "$BASE/sessions/$SESSION/usage"
```

## Appendix B — Browser streaming sketch

```js
const ws = new WebSocket(`wss://<host>/v1/sessions/${sessionId}/stream?token=${apiKey}`);
ws.onopen = () => ws.send(JSON.stringify({ type: "start", codec: "pcm16", sample_rate: 24000 }));

let seq = 0;
function sendChunk(pcm16Bytes /* Uint8Array */) {
  const frame = new Uint8Array(4 + pcm16Bytes.length);
  new DataView(frame.buffer).setUint32(0, seq++, false); // big-endian seq
  frame.set(pcm16Bytes, 4);
  ws.send(frame);
}

ws.onmessage = (e) => {
  const msg = JSON.parse(e.data);
  if (msg.type === "started" && !msg.live_transcription) warn(msg.live_transcription_error);
  if (msg.type === "transcript" && !msg.partial) render(msg.segment);
};
// To finish: ws.send(JSON.stringify({ type: "end" }));
```

A working reference implementation (mic capture, resampling to 24 kHz PCM16,
level meter) lives in `web/demo.html`.
