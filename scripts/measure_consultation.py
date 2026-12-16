"""Measure one consultation against a running Percival API: models, tokens,
estimated cost, latency and -- when there is a reference -- accuracy.

    python scripts/measure_consultation.py --audio recording.wav
    python scripts/measure_consultation.py --session latest
    python scripts/measure_consultation.py --session 01J... --reference none
    python scripts/measure_consultation.py --audio visit.m4a --reference visit.txt
    python scripts/measure_consultation.py --print-script

`--audio` uploads a file (the batch path: `asr.batch`); `--session` measures a
consultation that already exists, e.g. one streamed from the microphone in
web/consulta.html (the realtime path) -- `latest` picks the one started or
finished last. Measuring a session again makes no new model calls. Either way the
script waits for the
transcript, the extraction, the SOAP note and one template output, then
prints a Markdown report (`--out` also writes it to a file, `--dump` keeps
the raw API answers).

Accuracy needs to know what was said:

  --reference script   (default) the audio is somebody reading the bundled
                       synthetic consultation (percival.fakes.consultation;
                       `--print-script` prints the lines to read). The
                       transcript is scored against that text and the
                       extraction against the hand-written answer key the
                       scripted demo uses.
  --reference FILE     a UTF-8 text file with what was said: transcript
                       accuracy only.
  --reference none     cost, tokens and latency only.

THIS SPENDS MONEY when the API runs on real providers (`demo.ps1 up -Mode
real`): one consultation's worth of speech recognition and model calls.
Money figures are the API's own estimates from the model catalog's list
prices, not an invoice. Connection settings default to the local demo's
(web/demo.local.js); override with --api-base / --api-key or
PERCIVAL_API_BASE / PERCIVAL_API_KEY.
"""

import argparse
import array
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from percival.fakes.consultation import FULL_TEXT, SEGMENTS, build_extraction_draft

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_CONFIG = REPO_ROOT / "web" / "demo.local.js"
DEFAULT_TEMPLATE = "informe-consulta-ambulatoria"
POLL_SECONDS = 1.0
MATCH_THRESHOLD = 0.5

# The terms of the bundled consultation a clinician cannot afford to have
# misheard: drugs, doses, readings, findings, the diagnosis.
SCRIPT_KEY_TERMS = (
    "losartán",
    "50 mg",
    "hipertensa",
    "penicilina",
    "úlcera gástrica",
    "128/82",
    "76",
    "epigastrio",
    "irritación peritoneal",
    "gastritis aguda",
    "Helicobacter pylori",
    "omeprazol",
    "20 mg",
    "test de aire espirado",
)

# --------------------------------------------------------------------------
# Text normalisation and word error rate
# --------------------------------------------------------------------------

_TOKEN = re.compile(r"\d+(?:[.,]\d+)?|[^\W\d_]+")
# Spellings that are the same word said aloud; applied to both sides.
_EQUIVALENT = {
    "miligramos": "mg",
    "miligramo": "mg",
    "cero": "0",
    "dos": "2",
    "tres": "3",
    "cuatro": "4",
    "cinco": "5",
    "seis": "6",
    "siete": "7",
    "ocho": "8",
    "nueve": "9",
    "diez": "10",
}
_STOPWORDS = frozenset(
    {"a", "al", "con", "de", "del", "el", "en", "la", "las", "lo", "los", "o", "para", "por"}
    | {"que", "se", "si", "su", "un", "una", "y", "muy"}
)


def words(text: str, *, fold_accents: bool = False) -> list[str]:
    """Lower-cased words and numbers, punctuation dropped ("128/82" is two
    tokens), spoken-form equivalents unified. `fold_accents` also drops
    diacritics, keeping ñ."""
    text = unicodedata.normalize("NFC", text.lower())
    if fold_accents:
        text = text.replace("ñ", "\x00")
        text = "".join(
            char for char in unicodedata.normalize("NFD", text) if not unicodedata.combining(char)
        ).replace("\x00", "ñ")
    return [_EQUIVALENT.get(token, token) for token in _TOKEN.findall(text)]


@dataclass
class Alignment:
    reference_words: int
    substitutions: list[tuple[str, str]] = field(default_factory=list)
    deletions: list[str] = field(default_factory=list)
    insertions: list[str] = field(default_factory=list)

    @property
    def errors(self) -> int:
        return len(self.substitutions) + len(self.deletions) + len(self.insertions)

    @property
    def wer(self) -> float:
        return self.errors / max(self.reference_words, 1)


def align(reference: list[str], hypothesis: list[str]) -> Alignment:
    """Minimum-edit word alignment (Levenshtein) with the edits it took."""
    rows = [array.array("I", range(len(hypothesis) + 1))]
    for i, ref_word in enumerate(reference, 1):
        previous = rows[-1]
        row = array.array("I", [i])
        for j, hyp_word in enumerate(hypothesis, 1):
            row.append(
                min(previous[j] + 1, row[j - 1] + 1, previous[j - 1] + (ref_word != hyp_word))
            )
        rows.append(row)

    result = Alignment(reference_words=len(reference))
    i, j = len(reference), len(hypothesis)
    while i > 0 or j > 0:
        if i > 0 and j > 0:
            differs = reference[i - 1] != hypothesis[j - 1]
            if rows[i][j] == rows[i - 1][j - 1] + differs:
                if differs:
                    result.substitutions.append((reference[i - 1], hypothesis[j - 1]))
                i, j = i - 1, j - 1
                continue
        if i > 0 and rows[i][j] == rows[i - 1][j] + 1:
            result.deletions.append(reference[i - 1])
            i -= 1
        else:
            result.insertions.append(hypothesis[j - 1])
            j -= 1
    result.substitutions.reverse()
    result.deletions.reverse()
    result.insertions.reverse()
    return result


def term_present(term: str, transcript_words: list[str], *, max_gap: int = 1) -> bool:
    """The term's words in order, allowing `max_gap` words between two of
    them ("128 sobre 82" contains "128/82")."""
    wanted = words(term, fold_accents=True)
    for start, word in enumerate(transcript_words):
        if word != wanted[0]:
            continue
        position, found = start, True
        for target in wanted[1:]:
            window = transcript_words[position + 1 : position + 2 + max_gap]
            if target not in window:
                found = False
                break
            position += 1 + window.index(target)
        if found:
            return True
    return False


# --------------------------------------------------------------------------
# Extraction against the answer key
# --------------------------------------------------------------------------


@dataclass
class Fact:
    path: str
    text: str
    negated: bool | None = None
    flags: tuple[str, ...] = ()

    @property
    def slot(self) -> str:
        """The path without list positions: "symptoms[1].onset" -> "symptoms.onset"."""
        return re.sub(r"\[\d+\]", "", self.path)


def _number(value: Any) -> str:
    return f"{value:g}" if isinstance(value, int | float) else str(value)


def _value_text(value: Any) -> str:
    if isinstance(value, dict) and "systolic" in value:
        return f"{_number(value['systolic'])}/{_number(value['diastolic'])}"
    if isinstance(value, dict) and "value" in value:
        return f"{_number(value['value'])} {value.get('unit', '')}".strip()
    if isinstance(value, bool):
        return "sí" if value else "no"
    return str(value)


def answer_key_facts() -> list[Fact]:
    """The scripted demo's hand-written extraction of the bundled
    consultation, flattened to one Fact per value."""
    facts: list[Fact] = []

    def walk(node: Any, path: str, negated: bool | None = None) -> None:
        if isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]", negated)
        elif isinstance(node, dict):
            if "text" in node:
                facts.append(Fact(path, node["text"], negated))
            elif "systolic" in node or "unit" in node:
                facts.append(Fact(path, _value_text(node)))
            else:
                for key, child in node.items():
                    child_negated = node.get("negated") if key == "name" else None
                    walk(child, f"{path}.{key}" if path else key, child_negated)

    walk(build_extraction_draft(lambda _quote: [1]), "")
    return facts


def extraction_facts(payload: dict[str, Any]) -> list[Fact]:
    """Every sourced fact of an extraction payload (GET .../extraction)."""
    facts: list[Fact] = []

    def walk(node: Any, path: str, negated: bool | None = None) -> None:
        if isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]", negated)
        elif isinstance(node, dict):
            if "value" in node and "spans" in node:
                flags = tuple(node.get("flags") or ())
                facts.append(Fact(path, _value_text(node["value"]), negated, flags))
                return
            for key, child in node.items():
                if key in ("normalization", "code_candidates"):
                    continue
                child_negated = bool(node.get("negated", False)) if key == "name" else None
                walk(child, f"{path}.{key}" if path else key, child_negated)

    walk(payload, "")
    return facts


def _content(text: str) -> set[str]:
    return {word for word in words(text, fold_accents=True) if word not in _STOPWORDS}


def _similarity(expected: Fact, actual: Fact) -> float:
    """1.0 for the same content words; vital signs must have the same numbers."""
    if expected.slot.startswith("vital_signs"):
        numbers = re.compile(r"\d+(?:[.,]\d+)?")
        return float(numbers.findall(expected.text) == numbers.findall(actual.text))
    wanted, got = _content(expected.text), _content(actual.text)
    if not wanted or not got:
        return 0.0
    return len(wanted & got) / min(len(wanted), len(got))


@dataclass
class FactComparison:
    matched: list[tuple[Fact, Fact]] = field(default_factory=list)
    misplaced: list[tuple[Fact, Fact]] = field(default_factory=list)
    missing: list[Fact] = field(default_factory=list)
    extra: list[Fact] = field(default_factory=list)
    negation_errors: list[tuple[Fact, Fact]] = field(default_factory=list)

    @property
    def expected_count(self) -> int:
        return len(self.matched) + len(self.misplaced) + len(self.missing)


def compare_facts(expected: list[Fact], actual: list[Fact]) -> FactComparison:
    """Greedy one-to-one pairing, same section first, then best word overlap."""
    candidates = []
    for e_index, e_fact in enumerate(expected):
        for a_index, a_fact in enumerate(actual):
            score = _similarity(e_fact, a_fact)
            if score >= MATCH_THRESHOLD:
                candidates.append((e_fact.slot == a_fact.slot, score, e_index, a_index))
    candidates.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))

    result = FactComparison()
    used_expected: set[int] = set()
    used_actual: set[int] = set()
    for same_slot, _score, e_index, a_index in candidates:
        if e_index in used_expected or a_index in used_actual:
            continue
        used_expected.add(e_index)
        used_actual.add(a_index)
        pair = (expected[e_index], actual[a_index])
        (result.matched if same_slot else result.misplaced).append(pair)
        negations = (pair[0].negated, pair[1].negated)
        if None not in negations and negations[0] != negations[1]:
            result.negation_errors.append(pair)
    result.missing = [fact for i, fact in enumerate(expected) if i not in used_expected]
    result.extra = [fact for i, fact in enumerate(actual) if i not in used_actual]
    return result


# --------------------------------------------------------------------------
# Driving the API
# --------------------------------------------------------------------------


class ApiError(Exception):
    pass


def demo_config() -> dict[str, Any]:
    if not DEMO_CONFIG.exists():
        return {}
    match = re.search(
        r"window\.PERCIVAL_DEMO\s*=\s*(\{.*\})\s*;", DEMO_CONFIG.read_text(encoding="utf-8"), re.S
    )
    return json.loads(match.group(1)) if match else {}


def _checked(response: httpx.Response, *expected: int) -> Any:
    if response.status_code not in (expected or (200,)):
        try:
            error = response.json().get("error", {})
            detail = f"{error.get('code')}: {error.get('message')}"
        except ValueError:
            detail = response.text[:200]
        raise ApiError(
            f"{response.request.method} {response.request.url.path} -> "
            f"{response.status_code} {detail}"
        )
    return response.json()


def _poll(fetch: Any, timeout: float, what: str) -> tuple[Any, float | None]:
    """Calls `fetch` until it returns something other than None; (value,
    seconds waited) or (None, None) on timeout."""
    started = time.perf_counter()
    while time.perf_counter() - started < timeout:
        value = fetch()
        if value is not None:
            return value, time.perf_counter() - started
        time.sleep(POLL_SECONDS)
    print(f"  ! {what} not available after {timeout:.0f}s", file=sys.stderr)
    return None, None


def latest_session_id(api: httpx.Client) -> str:
    """The session that was started or got its transcript last, read from the
    audit log (newest first; the API has no session listing). A long
    consultation that began before a short one still wins once it ends.
    Needs the audit:read scope."""
    for event in _checked(api.get("/audit-events", params={"limit": 1000})):
        if event.get("action") in ("session.created", "session.transcribed"):
            return str(event["resource_id"])
    raise ApiError("no session among the latest 1000 audit events")


@dataclass
class Run:
    session: dict[str, Any]
    transcript: dict[str, Any] | None = None
    extraction: dict[str, Any] | None = None
    note: dict[str, Any] | None = None
    note_markdown: str | None = None
    output: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    # Seconds from the upload request (or from the start of this script, for
    # --session) until each artifact was first readable; polled every second.
    ready_after: dict[str, float] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def measure(api: httpx.Client, args: argparse.Namespace) -> Run:
    started = time.perf_counter()

    def elapsed() -> float:
        return time.perf_counter() - started

    def optional(path: str) -> Any:
        response = api.get(path)
        return None if response.status_code == 404 else _checked(response)

    if args.audio:
        audio = Path(args.audio)
        session = _checked(
            api.post(
                "/sessions",
                json={
                    "professional_ref": "measurement",
                    "mode": "presential",
                    "locale": args.locale,
                    "consent_attested": True,
                    "consent_method": "measurement-script",
                },
            ),
            201,
        )
        print(f"  session {session['id']}: uploading {audio.name}...", file=sys.stderr)
        started = time.perf_counter()
        with audio.open("rb") as handle:
            _checked(
                api.post(
                    f"/sessions/{session['id']}/audio",
                    files={"file": (audio.name, handle, "application/octet-stream")},
                    timeout=600,
                ),
                202,
            )
    else:
        wanted = latest_session_id(api) if args.session == "latest" else args.session
        session = _checked(api.get(f"/sessions/{wanted}"))
    session_id = session["id"]
    run = Run(session=session)

    def finished_session() -> Any:
        current = _checked(api.get(f"/sessions/{session_id}"))
        return current if current["status"] in ("completed", "failed", "cancelled") else None

    final, _ = _poll(finished_session, args.timeout, "final session status")
    run.session = final or run.session
    if run.session["status"] != "completed":
        run.problems.append(
            f"session ended `{run.session['status']}` "
            f"(error_code `{run.session.get('error_code')}`, "
            f"stage `{run.session.get('error_stage')}`): no transcript"
        )
        return run
    run.transcript = optional(f"/sessions/{session_id}/transcript")
    run.ready_after["transcript"] = elapsed()
    print("  transcript ready", file=sys.stderr)

    run.extraction, _ = _poll(
        lambda: optional(f"/sessions/{session_id}/extraction"), args.timeout, "extraction"
    )
    if run.extraction is None or run.extraction.get("status") != "completed":
        code = (run.extraction or {}).get("error_code", "not produced in time")
        run.problems.append(f"extraction failed: `{code}`; no note or template output")
    else:
        run.ready_after["extraction"] = elapsed()
        print("  extraction ready", file=sys.stderr)

        def first_note() -> Any:
            listing = _checked(api.get(f"/sessions/{session_id}/notes"))
            notes = listing.get("notes", []) if isinstance(listing, dict) else listing
            return notes[0] if notes else None

        note_ref, _ = _poll(first_note, args.timeout, "note")
        if note_ref is None:
            run.problems.append("no note was stored (see the worker log for note.failed)")
        else:
            run.ready_after["note"] = elapsed()
            run.note = _checked(api.get(f"/notes/{note_ref['id']}"))
            rendered = api.get(f"/notes/{note_ref['id']}", params={"format": "markdown"})
            run.note_markdown = rendered.text if rendered.status_code == 200 else None
            print("  note ready", file=sys.stderr)

        if args.template != "none":
            # A session measured again reuses the output it already has: asking
            # for another would run (and bill) the template model once more.
            listing = _checked(api.get(f"/sessions/{session_id}/outputs"))
            stored = listing.get("outputs", []) if isinstance(listing, dict) else listing
            existing = [item for item in stored if item.get("template") == args.template]
            if existing:
                run.output = _checked(api.get(f"/outputs/{existing[-1]['id']}"))
            else:
                requested = api.post(
                    f"/sessions/{session_id}/outputs", json={"template": args.template}
                )
                if requested.status_code == 201:
                    run.output = requested.json()
                elif requested.status_code == 202:
                    output_id = requested.json()["output_id"]
                    run.output, _ = _poll(
                        lambda: optional(f"/outputs/{output_id}"), args.timeout, "template output"
                    )
                    if run.output is None:
                        run.problems.append(
                            f"template `{args.template}` output not stored (see the worker log)"
                        )
                else:
                    try:
                        _checked(requested, 201, 202)
                    except ApiError as exc:
                        run.problems.append(f"template output refused: {exc}")
            if run.output is not None:
                run.ready_after["template output"] = elapsed()
                print("  template output ready", file=sys.stderr)

    usage = api.get(f"/sessions/{session_id}/usage")
    run.usage = usage.json() if usage.status_code == 200 else None
    if run.usage is None:
        run.problems.append(f"usage not readable (HTTP {usage.status_code}; needs usage:read)")
    if not args.audio:
        run.ready_after.clear()  # nothing was timed: the session already existed
    return run


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def _money(value: Any) -> str:
    return "-" if value is None else f"${float(value):.5f}"


def _count(value: Any) -> str:
    return "-" if value is None else f"{int(value):,}"


def _seconds(value: Any) -> str:
    return "-" if value is None else f"{float(value):.1f} s"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _fact_cell(fact: Fact) -> str:
    return _cell(fact.text) + (" *(negated)*" if fact.negated else "")


def _model_latencies(run: Run) -> dict[str, Any]:
    """artifact id -> the model call's own latency, where the artifact records
    it; "<extraction id>:transcript_review" for the review stored with it."""
    latencies: dict[str, Any] = {}
    for artifact in (run.extraction, run.note, run.output):
        if artifact and isinstance(artifact.get("usage"), dict):
            latencies[artifact["id"]] = artifact["usage"].get("latency_seconds")
    review = (run.extraction or {}).get("transcript_review")
    if review and run.extraction:
        key = f"{run.extraction['id']}:transcript_review"
        latencies[key] = (review.get("usage") or {}).get("latency_seconds")
    return latencies


def usage_section(run: Run) -> list[str]:
    usage = run.usage
    if usage is None:
        return []
    latencies = _model_latencies(run)
    lines = [
        "## Cost and tokens",
        "",
        "| Stage | Model | Audio | Input tokens | Cached input | Output tokens | Model latency "
        "| Est. cost |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for stage in ("transcription", "extraction", "notes", "templates"):
        for row in usage.get(stage) or []:
            artifact_id = row.get("artifact_id") or row.get("transcript_id")
            step = row.get("step")
            label = f"{stage} ({step.replace('_', ' ')})" if step else stage
            if step:
                artifact_id = f"{artifact_id}:{step}"
            audio = row.get("audio_seconds")
            priced = row.get("priced", True)
            lines.append(
                f"| {label} | {row.get('profile_key') or row.get('model') or '-'} "
                f"| {_seconds(audio)} | {_count(row.get('input_tokens'))} "
                f"| {_count(row.get('cache_read_input_tokens'))} "
                f"| {_count(row.get('output_tokens'))} | {_seconds(latencies.get(artifact_id))} "
                f"| {_money(row.get('estimated_cost_usd')) if priced else 'unpriced'} |"
            )
    total = usage.get("total") or {}
    lines.append(
        f"| **total** | | {_seconds(total.get('audio_seconds'))} "
        f"| {_count(total.get('input_tokens'))} | {_count(total.get('cache_read_input_tokens'))} "
        f"| {_count(total.get('output_tokens'))} | "
        f"| **{_money(total.get('estimated_cost_usd'))}** |"
    )
    lines += [
        "",
        "Estimates from the model catalog's list prices, not an invoice. Cached input is the "
        "part of a prompt the provider had seen minutes earlier and bills at a discount: a "
        "first consultation after a quiet spell has none and costs more.",
        "",
    ]
    if run.ready_after:
        lines += ["## Time until each result was readable", ""]
        lines += [f"- {name}: {seconds:.0f} s" for name, seconds in run.ready_after.items()]
        lines += ["", "Counted from the upload request, polled once a second.", ""]
    return lines


def transcript_section(run: Run, reference: str | None, key_terms: tuple[str, ...]) -> list[str]:
    transcript = run.transcript
    if transcript is None:
        return []
    segments = transcript.get("segments", [])
    low = sum(1 for segment in segments if segment.get("low_confidence"))
    lines = [
        "## Transcript",
        "",
        f"{len(segments)} segments, {transcript.get('duration_seconds', 0):.1f} s of audio, "
        f"model `{transcript.get('profile_key') or transcript.get('model')}`, timing "
        f"`{transcript.get('timing_source')}`, {low} low-confidence segment(s).",
        "",
    ]
    if reference is not None:
        strict = align(words(reference), words(transcript["text"]))
        folded = align(
            words(reference, fold_accents=True), words(transcript["text"], fold_accents=True)
        )
        lines += [
            f"- **Word error rate: {strict.wer:.1%}** ({strict.errors} errors in "
            f"{strict.reference_words} reference words: {len(strict.substitutions)} substituted, "
            f"{len(strict.deletions)} missed, {len(strict.insertions)} added).",
            f"- Ignoring accents: {folded.wer:.1%}.",
        ]
        if strict.substitutions:
            pairs = ", ".join(f"{said} → {heard}" for said, heard in strict.substitutions[:40])
            lines.append(f"- Substitutions (said → transcribed): {pairs}")
        if strict.deletions:
            lines.append(f"- Missed words: {', '.join(strict.deletions[:40])}")
        if strict.insertions:
            lines.append(f"- Added words: {', '.join(strict.insertions[:40])}")
        if key_terms:
            heard = words(transcript["text"], fold_accents=True)
            absent = [term for term in key_terms if not term_present(term, heard)]
            lines.append(
                f"- Key clinical terms transcribed: {len(key_terms) - len(absent)} of "
                f"{len(key_terms)}" + (f" (not found: {', '.join(absent)})." if absent else ".")
            )
        lines += [
            "",
            "Compared after lower-casing and dropping punctuation; spelled-out numbers up to "
            "ten and «miligramos» count as their written forms.",
        ]
    lines += ["", "```text"]
    lines += [f"[{segment.get('index')}] {segment.get('text')}" for segment in segments]
    lines += ["```", ""]
    return lines + review_lines(run, segments)


def review_lines(run: Run, segments: list[dict[str, Any]]) -> list[str]:
    """The passages the API asks a professional to confirm (the transcript
    review stored with the extraction), each with the model's confidence."""
    review = (run.extraction or {}).get("transcript_review")
    if not review:
        return []
    if review.get("status") != "completed":
        return [f"Transcript review not available (`{review.get('error_code')}`).", ""]
    index_of = {segment.get("id"): segment.get("index") for segment in segments}
    issues = review.get("issues") or []
    provenance = review.get("provenance") or {}
    lines = [
        f"**{len(issues)} passage(s) to confirm** (model `{provenance.get('profile_key')}`; "
        f"confidence threshold {float(review.get('confidence_threshold') or 0):.0%}, "
        f"{review.get('suppressed_count', 0)} below it not shown):",
        "",
    ]
    for issue in issues:
        refs = ", ".join(f"[{index_of.get(sid, '?')}]" for sid in issue.get("segment_ids", []))
        lines.append(
            f"- {refs} {issue.get('kind')} ({float(issue.get('confidence') or 0):.0%}): "
            f"{issue.get('message')}"
        )
    return [*lines, ""]


def extraction_section(run: Run, with_answer_key: bool) -> list[str]:
    extraction = run.extraction
    if extraction is None or extraction.get("status") != "completed":
        return []
    summary = extraction.get("summary") or {}
    provenance = extraction.get("provenance") or {}
    actual = extraction_facts(extraction.get("payload") or {})
    lines = [
        "## Extraction",
        "",
        f"{summary.get('fact_count', len(actual))} facts, {summary.get('needs_review_count', 0)} "
        f"flagged for review, {summary.get('dropped_count', 0)} dropped by the grounding check; "
        f"model `{provenance.get('profile_key') or provenance.get('model')}`, prompt "
        f"`{provenance.get('prompt_name')}` v{provenance.get('prompt_version')}.",
        "",
    ]
    for dropped in extraction.get("dropped_facts") or []:
        lines.append(f"- dropped: `{dropped.get('path')}` ({dropped.get('reason')})")
    if not with_answer_key:
        lines += ["| Fact | Value | Flags |", "| --- | --- | --- |"]
        lines += [
            f"| `{fact.path}` | {_fact_cell(fact)} | {', '.join(fact.flags)} |" for fact in actual
        ]
        return [*lines, ""]

    result = compare_facts(answer_key_facts(), actual)
    found = len(result.matched)
    lines += [
        f"- **Answer-key facts found: {found} of {result.expected_count}** "
        f"({found / max(result.expected_count, 1):.0%}); {len(result.misplaced)} more found in a "
        f"different section; {len(result.missing)} missing.",
        f"- Facts not in the answer key: {len(result.extra)} (read them: each is either a "
        "legitimate extra detail or something that was not said).",
        f"- Negation errors: {len(result.negation_errors)}.",
        "",
        "Pairing is by section and shared content words (at least half of the shorter value); "
        "the answer key is one hand-written reading of the consultation, so check the pairs.",
        "",
        "| Answer key | Extracted | Where | Flags |",
        "| --- | --- | --- | --- |",
    ]
    for expected, got in result.matched:
        lines.append(
            f"| {_fact_cell(expected)} | {_fact_cell(got)} | `{got.path}` "
            f"| {', '.join(got.flags)} |"
        )
    for expected, got in result.misplaced:
        lines.append(
            f"| {_fact_cell(expected)} | {_fact_cell(got)} | `{got.path}` "
            f"(expected under `{expected.slot}`) | {', '.join(got.flags)} |"
        )
    for expected in result.missing:
        lines.append(f"| {_fact_cell(expected)} | **missing** | `{expected.slot}` | |")
    for got in result.extra:
        lines.append(
            f"| *(not in the answer key)* | {_fact_cell(got)} | `{got.path}` "
            f"| {', '.join(got.flags)} |"
        )
    for expected, got in result.negation_errors:
        lines.append(
            f"\nNegation error at `{got.path}`: expected negated={expected.negated}, "
            f"got negated={got.negated}."
        )
    return [*lines, ""]


def note_section(run: Run) -> list[str]:
    note = run.note
    if note is None:
        return []
    provenance = note.get("provenance") or {}
    lines = [
        "## Note",
        "",
        f"Lens `{note.get('lens')}`, model "
        f"`{provenance.get('profile_key') or provenance.get('model')}`; sections to review "
        f"before signing: {', '.join(note.get('review_section_keys') or []) or 'none'}; "
        f"{len(note.get('uncited_facts') or [])} extraction fact(s) left out; "
        f"{len(note.get('discarded_citations') or [])} uncited passage(s) discarded.",
        "",
    ]
    if run.note_markdown:
        lines += ["````markdown", run.note_markdown.strip(), "````", ""]
    return lines


def output_section(run: Run) -> list[str]:
    output = run.output
    if output is None:
        return []
    unmapped = output.get("unmapped_fields") or []
    lines = [
        "## Template output",
        "",
        f"Template `{output.get('template')}` v{output.get('template_version')}: "
        f"{len(unmapped)} field(s) left empty, "
        f"{len(output.get('review_fields') or [])} filled field(s) to review.",
        "",
    ]
    for item in unmapped:
        lines.append(f"- empty: `{item.get('path')}` ({item.get('reason')})")
    document = json.dumps(output.get("document"), ensure_ascii=False, indent=2)
    return [*lines, "", "```json", document, "```", ""]


def render(run: Run, reference: str | None, with_answer_key: bool) -> str:
    key_terms = SCRIPT_KEY_TERMS if with_answer_key else ()
    lines = [
        f"# Consultation measurement — session {run.session['id']}",
        "",
        f"Session status `{run.session['status']}`, locale `{run.session.get('locale')}`.",
        "",
    ]
    if run.problems:
        lines += ["## Problems", "", *[f"- {problem}" for problem in run.problems], ""]
    lines += usage_section(run)
    lines += transcript_section(run, reference, key_terms)
    lines += extraction_section(run, with_answer_key)
    lines += note_section(run)
    lines += output_section(run)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure one consultation: cost, tokens, latency, accuracy."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--audio", help="audio file to upload (WAV, MP3, M4A, OGG, WebM)")
    source.add_argument("--session", help="id of a consultation that already exists, or 'latest'")
    source.add_argument(
        "--print-script", action="store_true", help="print the bundled consultation to read aloud"
    )
    parser.add_argument(
        "--reference",
        default="script",
        help="'script' (default), 'none', or a UTF-8 text file with what was said",
    )
    parser.add_argument(
        "--template", default=None, help="template to fill, or 'none' (default: the demo's)"
    )
    parser.add_argument("--locale", default="es-CL")
    parser.add_argument("--timeout", type=float, default=600.0, help="seconds to wait per stage")
    parser.add_argument("--out", help="also write the report to this file")
    parser.add_argument("--dump", help="directory for the raw API answers (JSON)")
    parser.add_argument("--api-base", default=None)
    parser.add_argument("--api-key", default=None)
    args = parser.parse_args(argv)

    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    if args.print_script:
        print("\n".join(segment.text for segment in SEGMENTS))
        return 0

    config = demo_config()
    api_base = args.api_base or os.environ.get("PERCIVAL_API_BASE") or config.get("apiBase")
    api_key = args.api_key or os.environ.get("PERCIVAL_API_KEY") or config.get("apiKey")
    if not api_base or not api_key:
        print(
            "No API base/key: start the demo (scripts\\demo.ps1 up) or pass --api-base/--api-key.",
            file=sys.stderr,
        )
        return 2
    args.template = args.template or config.get("templateId") or DEFAULT_TEMPLATE

    with_answer_key = args.reference == "script"
    if with_answer_key:
        reference: str | None = FULL_TEXT
    elif args.reference == "none":
        reference = None
    else:
        reference = Path(args.reference).read_text(encoding="utf-8")

    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        with httpx.Client(base_url=f"{api_base}/v1", headers=headers, timeout=60) as api:
            run = measure(api, args)
    except (ApiError, httpx.HTTPError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1

    if args.dump:
        dump = Path(args.dump)
        dump.mkdir(parents=True, exist_ok=True)
        for name in ("session", "transcript", "extraction", "note", "output", "usage"):
            value = getattr(run, name)
            if value is not None:
                (dump / f"{name}.json").write_text(
                    json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
                )
    report = render(run, reference, with_answer_key)
    if args.out:
        Path(args.out).write_text(report + "\n", encoding="utf-8")
    print(report)
    return 1 if run.problems else 0


if __name__ == "__main__":
    sys.exit(main())
