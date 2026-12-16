"""Percival pipeline demo -- SCRIPTED CONTENT. NO MODEL IS CALLED.

Runs the entire pipeline in-process against the local dev stack (Postgres,
Redis and MinIO from scripts/devstack.ps1) with the fake ASR and the fake LLM
selected through the model catalog (PERCIVAL_MODEL_ROLES set to the scripted
profiles), on the bundled synthetic Spanish consultation
(src/percival/fakes/consultation.py), then prints:

  1. the transcript (segments with timing, confidence, low_confidence),
  2. the extraction (every fact with the transcript segments it cites and its
     flags, plus anything the grounding check dropped),
  3. the SOAP note as Markdown, after a professional signs it,
  4. the consultation in a clinic's own report format (the onboarding example
     template, docs/examples/), with its unmapped fields,
  5. the usage summary of the consultation.

WHAT THIS SHOWS: the pipeline's plumbing -- the API, storage, the job
chaining, audio deletion, provenance from note section to fact to transcript
segment, review flags, sign-off and usage metering, all running for real.

WHAT THIS DOES NOT SHOW: model quality. The "recording" is silence, the
transcript is written by hand, and the extraction and note are scripted
answers. Nothing here says how well a real speech-recognition model or LLM
handles a real consultation; that needs funded keys and real recordings
(docs/plans/2026-11-22-v1-plan.md section 5).

Dev only: it creates a tenant and an API key in whatever database
PERCIVAL_DATABASE_URL points at, and it refuses to run with PERCIVAL_ENV=prod
(the catalog would refuse the fake profiles anyway).

Usage:
    .venv\\Scripts\\python.exe scripts\\demo_pipeline.py [--out demo-output.md]
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from percival.fakes.consultation import (  # noqa: E402 -- before the env is read
    LOCALE,
    SCRIPT_DURATION_SECONDS,
    SCRIPTED_MODEL_ROLES,
    silent_wav,
)

# Must be set before percival reads its settings (cached on first use): the
# scripted profiles for every role, and no automatic chaining -- this script
# runs each stage itself instead of leaving jobs in Redis for a worker.
os.environ["PERCIVAL_MODEL_ROLES"] = json.dumps(SCRIPTED_MODEL_ROLES)
os.environ["PERCIVAL_EXTRACTION_AUTO_ENABLED"] = "false"
os.environ["PERCIVAL_NOTES_AUTO_ENABLED"] = "false"

import httpx  # noqa: E402
from arq.constants import default_queue_name, job_key_prefix  # noqa: E402

from percival.aimodels import load_catalog, resolve_asr, resolve_llm  # noqa: E402
from percival.app import create_app  # noqa: E402
from percival.config import get_settings  # noqa: E402
from percival.db.repository import TenantScopedRepository  # noqa: E402
from percival.db.session import get_engine, get_session_factory  # noqa: E402
from percival.extraction import jobs as extraction_jobs  # noqa: E402
from percival.extraction.schema import ClinicalExtraction, iter_facts  # noqa: E402
from percival.ingestion.storage import audio_exists, transient_audio_key  # noqa: E402
from percival.llm.base import LLMUsage, estimate_cost_usd  # noqa: E402
from percival.notes import jobs as note_jobs  # noqa: E402
from percival.platform.auth import issue_api_key  # noqa: E402
from percival.platform.models import Tenant  # noqa: E402
from percival.platform.queue import get_arq_pool  # noqa: E402
from percival.templates import jobs as output_jobs  # noqa: E402
from percival.templates.models import OutputTemplate  # noqa: E402
from percival.transcripts import jobs as transcription_jobs  # noqa: E402

BANNER = """\
> **SCRIPTED DEMO -- NOT MODEL OUTPUT.** The audio is silence, the transcript is
> written by hand, and the extraction, the note and the template field mapping are
> scripted answers from the fake LLM. No speech-recognition model and no LLM was
> called. This shows the pipeline's plumbing (API, storage, job chaining, audio
> deletion, provenance, review flags, sign-off, template outputs, usage metering),
> **not model quality**."""

SCOPES = ["sessions:write", "sessions:read", "templates:write", "audit:read", "usage:read"]
PROFESSIONAL = "dr-demo"
TEMPLATE_FILE = (
    Path(__file__).resolve().parent.parent
    / "docs"
    / "examples"
    / "informe-consulta-ambulatoria.template.json"
)


def _ctx(pool: Any, job_id: str | None = None) -> dict[str, Any]:
    ctx: dict[str, Any] = {"job_try": 1, "max_tries": 3, "redis": pool}
    if job_id is not None:
        ctx["job_id"] = job_id
    return ctx


def _check(response: httpx.Response, expected: int = 200) -> Any:
    if response.status_code != expected:
        raise SystemExit(
            f"Unexpected {response.status_code} from {response.request.method} "
            f"{response.request.url.path}: {response.text}"
        )
    return response.json()


def _transcript_section(transcript: dict[str, Any]) -> list[str]:
    lines = [
        "## 1. Transcript",
        "",
        f"Provider `{transcript['provider']}`, model `{transcript['model']}`, profile "
        f"`{transcript['profile_key']}`, timing_source `{transcript['timing_source']}`, "
        f"{transcript['duration_seconds']:.1f} s, locale pack `{transcript['locale_pack_used']}`.",
        "",
        "| # | start-end (s) | confidence | text |",
        "| --- | --- | --- | --- |",
    ]
    for s in transcript["segments"]:
        confidence = "-" if s["confidence"] is None else f"{s['confidence']:.2f}"
        if s["low_confidence"]:
            confidence += " **low**"
        lines.append(
            f"| {s['index']} | {s['start_seconds']:.1f}-{s['end_seconds']:.1f} | {confidence} "
            f"| {s['text']} |"
        )
    return lines


def _value_text(value: Any) -> str:
    if isinstance(value, dict):
        if "systolic" in value:
            return f"{value['systolic']:g}/{value['diastolic']:g} {value.get('unit', '')}".strip()
        if "value" in value:
            return f"{value['value']:g} {value.get('unit', '')}".strip()
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "sí" if value else "no"
    return str(value)


def _extraction_section(
    extraction: dict[str, Any], index_of: dict[str, int]
) -> tuple[list[str], int]:
    summary = extraction["summary"]
    provenance = extraction["provenance"]
    lines = [
        "## 2. Extraction",
        "",
        f"Version {extraction['version']} ({extraction['status']}), prompt "
        f"`{provenance['prompt_name']}@v{provenance['prompt_version']}`, "
        f"profile `{provenance['profile_key']}`: {summary['fact_count']} facts, "
        f"{summary['needs_review_count']} flagged needs_review, {summary['dropped_count']} dropped "
        "by the grounding check.",
        "",
        "| fact path | value | cites segments | confidence | flags |",
        "| --- | --- | --- | --- | --- |",
    ]
    clinical = ClinicalExtraction.model_validate(extraction["payload"] or {})
    spans_checked = 0
    for ref in iter_facts(clinical):
        cited = []
        for span in ref.spans:
            spans_checked += 1
            if span not in index_of:
                raise SystemExit(f"Fact {ref.path} cites {span}, which is not a transcript segment")
            cited.append(str(index_of[span]))
        value = ref.fact.model_dump(mode="json")["value"]
        lines.append(
            f"| `{ref.path}` | {_value_text(value)} | {', '.join(cited)} | "
            f"{ref.fact.confidence:.2f} | {', '.join(ref.fact.flags) or '-'} |"
        )
    if extraction["dropped_facts"]:
        lines += ["", "Dropped by the grounding check (path and reason only):"]
        lines += [f"- `{d['path']}`: {d['reason']}" for d in extraction["dropped_facts"]]
    return lines, spans_checked


async def _template_output(
    api: httpx.AsyncClient, headers: dict[str, str], pool: Any, tenant_id: str, session_id: str
) -> dict[str, Any]:
    """Registers the onboarding example template (docs/examples), requests
    its output (queued: it has mapper fields), runs the output job here with
    the scripted mapper and returns the stored output."""
    body = json.loads(TEMPLATE_FILE.read_text(encoding="utf-8"))
    registered = _check(await api.post("/v1/templates", json=body, headers=headers), 201)
    queued = _check(
        await api.post(
            f"/v1/sessions/{session_id}/outputs",
            json={"template": registered["name"]},
            headers=headers,
        ),
        202,
    )
    await pool.delete(job_key_prefix + queued["job_id"])
    await pool.zrem(default_queue_name, queued["job_id"])
    template = _check(await api.get(f"/v1/templates/{registered['name']}", headers=headers))
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, OutputTemplate)
        (row,) = await repo.list(where=OutputTemplate.name == template["name"])
    await output_jobs.generate_output(
        _ctx(pool, queued["job_id"]),
        tenant_id,
        session_id,
        queued["output_id"],
        registered["name"],
        row.id,
        queued["extraction_id"],
    )
    output: dict[str, Any] = _check(
        await api.get(f"/v1/outputs/{queued['output_id']}", headers=headers)
    )
    return output


def _template_section(output: dict[str, Any]) -> list[str]:
    lines = [
        f"## 4. Template output: `{output['template']}` v{output['template_version']}",
        "",
        "The clinic's own report format (docs/examples/informe-consulta-ambulatoria.template.json)"
        f", filled by `POST /v1/sessions/{{id}}/outputs` ({output['mode']}; "
        f"{output['usage']['llm_calls']} scripted mapper call(s)). The document validates against "
        "the template's JSON Schema.",
        "",
        "```json",
        json.dumps(output["document"], ensure_ascii=False, indent=2),
        "```",
        "",
        "Left empty, and why (`unmapped_fields`):",
    ]
    lines += [f"- `{u['path']}`: {u['reason']}" for u in output["unmapped_fields"]] or ["- none"]
    if output["review_fields"]:
        lines += ["", f"To review: {', '.join(f'`{p}`' for p in output['review_fields'])}."]
    return lines


def _usage_section(usage: dict[str, Any], hypothetical: list[str]) -> list[str]:
    lines = [
        "## 5. Usage of this consultation",
        "",
        f"_{usage['pricing']}_ The scripted profiles are priced at zero.",
        "",
        "| stage | runs | audio min | input tokens | output tokens | est. cost (USD) |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for name in ("transcription", "extraction", "notes", "templates"):
        t = usage["stages"][name]
        lines.append(
            f"| {name} | {t['runs']} | {t['audio_minutes']:.2f} | {t['input_tokens']} | "
            f"{t['output_tokens']} | {t['estimated_cost_usd']:.6f} |"
        )
    t = usage["total"]
    lines.append(
        f"| **total** | {t['runs']} | {t['audio_minutes']:.2f} | {t['input_tokens']} | "
        f"{t['output_tokens']} | {t['estimated_cost_usd']:.6f} |"
    )
    return lines + ["", *hypothetical]


def _hypothetical_cost(usage: dict[str, Any]) -> list[str]:
    """The same audio minutes and token counts priced with the roles of the
    packaged default catalog -- illustrative only."""
    # model_copy, not Settings(model_roles={}): pydantic-settings merges a
    # dict passed at init with the environment's (the scripted roles).
    default = load_catalog(get_settings().model_copy(update={"model_roles": {}}))
    asr = resolve_asr("asr.batch", default)
    extractor = resolve_llm("llm.extractor", default)
    notes = resolve_llm("llm.notes", default)
    stages = usage["stages"]

    def llm_cost(stage: dict[str, Any], profile: Any) -> float:
        return estimate_cost_usd(
            LLMUsage(
                input_tokens=stage["input_tokens"],
                output_tokens=stage["output_tokens"],
                cache_read_input_tokens=stage["cache_read_input_tokens"],
                cache_creation_input_tokens=stage["cache_creation_input_tokens"],
            ),
            profile,
        )

    asr_cost = stages["transcription"]["audio_minutes"] * asr.price_per_minute_usd
    extraction_cost = llm_cost(stages["extraction"], extractor)
    note_cost = llm_cost(stages["notes"], notes)
    return [
        "Illustrative only -- the same audio minutes and token counts priced with the "
        f"default catalog's roles (`{asr.key}`, `{extractor.key}`, `{notes.key}`): "
        f"transcription ${asr_cost:.4f} + extraction ${extraction_cost:.4f} + note "
        f"${note_cost:.4f} = **${asr_cost + extraction_cost + note_cost:.4f}**. The fake's "
        "token counts are a 4-characters-per-token estimate of the rendered prompts (without "
        "the JSON schema a real request also sends) and of its own short scripted answers; a "
        "real model's input, output and thinking tokens will be higher. Not a cost forecast.",
    ]


async def run() -> str:
    settings = get_settings()
    if settings.is_production:
        raise SystemExit("Refusing to run the scripted demo with PERCIVAL_ENV=prod.")

    async with get_session_factory()() as db:
        tenant = Tenant(name="pipeline-demo (scripted)")
        db.add(tenant)
        await db.flush()
        issued = await issue_api_key(db, tenant_id=tenant.id, scopes=SCOPES)
        await db.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}
    pool = await get_arq_pool()

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://demo") as api:
        session = _check(
            await api.post(
                "/v1/sessions",
                json={
                    "professional_ref": PROFESSIONAL,
                    "patient_ref": "pseudonym-demo",
                    "mode": "presential",
                    "locale": LOCALE,
                    "consent_attested": True,
                    "consent_method": "verbal",
                },
                headers=headers,
            ),
            201,
        )
        session_id = session["id"]
        _check(
            await api.post(
                f"/v1/sessions/{session_id}/audio",
                files={"file": ("consulta.wav", silent_wav(SCRIPT_DURATION_SECONDS), "audio/wav")},
                headers=headers,
            ),
            202,
        )
        # The upload queued the transcription for a worker; run it here
        # instead (and take it off the queue so no worker races us).
        transcribe_job = transcription_jobs.job_id_for(session_id)
        await pool.delete(job_key_prefix + transcribe_job)
        await pool.zrem(default_queue_name, transcribe_job)
        await transcription_jobs.transcribe_session_audio(_ctx(pool), tenant.id, session_id)
        status = _check(await api.get(f"/v1/sessions/{session_id}", headers=headers))["status"]
        if status != "completed":
            raise SystemExit(f"Transcription ended with session status {status!r}")
        audio_gone = not await audio_exists(transient_audio_key(tenant.id, session_id, "wav"))

        await extraction_jobs.extract_session(
            _ctx(pool, extraction_jobs.auto_job_id(session_id)), tenant.id, session_id
        )
        extraction = _check(await api.get(f"/v1/sessions/{session_id}/extraction", headers=headers))
        await note_jobs.generate_note(
            _ctx(pool, note_jobs.auto_job_id(session_id, extraction["id"])),
            tenant.id,
            session_id,
            extraction["id"],
            "soap",
            "auto",
        )
        transcript = _check(await api.get(f"/v1/sessions/{session_id}/transcript", headers=headers))
        (note,) = _check(await api.get(f"/v1/sessions/{session_id}/notes", headers=headers))[
            "notes"
        ]
        draft = _check(await api.get(f"/v1/notes/{note['id']}", headers=headers))
        _check(
            await api.post(
                f"/v1/notes/{note['id']}/sign",
                json={"professional_ref": PROFESSIONAL, "expected_version": draft["version"]},
                headers=headers,
            )
        )
        markdown = await api.get(f"/v1/notes/{note['id']}?format=markdown", headers=headers)
        output = await _template_output(api, headers, pool, tenant.id, session_id)
        usage = _check(await api.get(f"/v1/sessions/{session_id}/usage", headers=headers))
        audit = _check(await api.get("/v1/audit-events?limit=1000", headers=headers))

    index_of = {s["id"]: s["index"] for s in transcript["segments"]}
    extraction_lines, fact_spans = _extraction_section(extraction, index_of)
    section_spans = 0
    for section in draft["sections"]:
        for span in section["provenance_spans"]:
            section_spans += 1
            if span not in index_of:
                raise SystemExit(f"Section {section['key']} cites {span}, not a transcript segment")

    out = [
        "# Percival pipeline demo (scripted)",
        "",
        BANNER,
        "",
        f"Tenant `{tenant.id}`, session `{session_id}`, note `{note['id']}` "
        f"(dev database `{settings.database_url.rsplit('@', 1)[-1]}`).",
        "",
        "Checks run on this output:",
        f"- session `completed`; uploaded audio deleted from object storage: {audio_gone}",
        f"- all {fact_spans} fact spans and all {section_spans} note-section spans resolve to "
        f"segments of this transcript ({len(index_of)} segments)",
        f"- audit trail: {', '.join(sorted({e['action'] for e in audit}))}",
        "",
        *_transcript_section(transcript),
        "",
        *extraction_lines,
        "",
        "## 3. SOAP note (signed), as returned by `GET /v1/notes/{id}?format=markdown`",
        "",
        f"Review flags before signing: {draft['needs_review_count']} cited fact(s) need review "
        f"in sections {', '.join(draft['review_section_keys']) or '-'}.",
        "",
        "```markdown",
        markdown.text.strip(),
        "```",
        "",
        *_template_section(output),
        "",
        *_usage_section(usage, _hypothetical_cost(usage)),
        "",
        BANNER,
        "",
    ]
    await get_engine().dispose()
    await pool.aclose()
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the whole Percival pipeline on scripted content (no model is called)."
    )
    parser.add_argument("--out", type=Path, help="Also write the output (Markdown) to this file.")
    args = parser.parse_args()

    text = asyncio.run(run())
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(text)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(f"\n(written to {args.out})")


if __name__ == "__main__":
    main()
