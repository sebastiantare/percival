"""Builders for the template tests: the onboarding example template (the same
file docs/templates-onboarding.md shows), a stored consultation made of the
bundled synthetic Spanish consultation (fakes/consultation.py) run through
the real extraction stage with the scripted extractor, mapper answers as
plain dicts (FakeLLMProvider validates them against FieldAnswers exactly
like a real reply), and runners for the output stage."""

import copy
import json
from pathlib import Path
from typing import Any

from arq.connections import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from percival.fakes.consultation import SEGMENTS
from percival.fakes.llm_scripts import scripted_extraction, scripted_note
from percival.llm.fake_provider import FakeLLMProvider
from percival.llm.registry import override_llm
from percival.platform.queue import DEAD_LETTER_KEY
from percival.templates.jobs import JOB_NAME, generate_output, job_id_for
from percival.transcripts.service import list_segments
from tests.extraction_fakes import make_session, make_tenant, make_transcript, transcript_result
from tests.notes_fakes import Consultation, run_extraction, run_note

ROOT = Path(__file__).resolve().parent.parent
ONBOARDING_FILE = ROOT / "docs" / "examples" / "informe-consulta-ambulatoria.template.json"
MAP_PROMPT_NAME = "templates.map_fields"
CORRECT_PROMPT_NAME = "templates.correct_fields"
NOTE_PROMPT_NAME = "clinical.note"

# Segment 3 of the synthetic consultation is the mumbled one (low ASR
# confidence): the facts citing it are flagged needs_review.
LOW_CONFIDENCE_SEGMENTS = frozenset({3})


def onboarding_request() -> dict[str, Any]:
    """The registration body of the onboarding example (a fresh copy)."""
    return copy.deepcopy(json.loads(ONBOARDING_FILE.read_text(encoding="utf-8")))


def onboarding_schema() -> dict[str, Any]:
    schema: dict[str, Any] = onboarding_request()["schema"]
    return schema


def answer(path: str, value: Any = None, *cites: str, status: str = "filled") -> dict[str, Any]:
    """One FieldAnswer. `value` is JSON-encoded here, as the mapper must do."""
    if status != "filled":
        return {"field_path": path, "status": status, "value_json": "", "cited_fact_paths": []}
    return {
        "field_path": path,
        "status": "filled",
        "value_json": json.dumps(value, ensure_ascii=False),
        "cited_fact_paths": list(cites),
    }


def answers(*entries: dict[str, Any]) -> dict[str, Any]:
    return {"fields": list(entries)}


def onboarding_answers() -> dict[str, Any]:
    """What a careful mapper answers for the onboarding template's six
    unbound fields on the synthetic consultation."""
    return answers(
        answer(
            "anamnesis",
            "Dolor de guata de 4 días de evolución, sobre todo después de comer. Niega fiebre. "
            "Refiere náuseas matinales.",
            "history_of_present_illness[0]",
            "symptoms[1].name",
            "symptoms[2]",
        ),
        answer(
            "examen_fisico.hallazgos",
            "Abdomen blando, doloroso a la palpación en epigastrio, sin signos de irritación "
            "peritoneal.",
            "physical_examination[0]",
            "physical_examination[1]",
        ),
        answer("diagnostico.principal", "Gastritis aguda", "assessment[0].description"),
        answer(
            "diagnostico.otros",
            ["Sospecha de infección por Helicobacter pylori"],
            "assessment[1].description",
        ),
        answer("antecedentes_familiares_diabetes", status="not_mentioned"),
        answer("proximo_control", "1_mes", "plan.follow_up[0]"),
    )


async def make_synthetic_consultation(
    db: AsyncSession, pool: ArqRedis, name: str, *, tenant_id: str | None = None
) -> Consultation:
    """A tenant (unless given), a completed session whose transcript is the
    synthetic consultation, and its extraction made by the real stage with
    the scripted extractor."""
    if tenant_id is None:
        tenant_id = (await make_tenant(db, name)).id
    clinical_session = await make_session(db, tenant_id)
    await db.commit()
    texts = [segment.text for segment in SEGMENTS]
    transcript = await make_transcript(
        db,
        tenant_id,
        clinical_session.id,
        transcript_result(texts, low_confidence=LOW_CONFIDENCE_SEGMENTS),
    )
    segments = await list_segments(db, tenant_id=tenant_id, transcript_id=transcript.id)
    await db.commit()
    # The scripted extractor is a callable script entry: it cites the
    # segments of this transcript that contain each fact's quote.
    row = await run_extraction(pool, tenant_id, clinical_session.id, scripted_extraction)
    return Consultation(
        tenant_id=tenant_id,
        session_id=clinical_session.id,
        segment_ids=[s.id for s in segments],
        extraction_id=row.id,
    )


async def make_soap_note(pool: ArqRedis, consultation: Consultation) -> None:
    """The session's SOAP note, by the real note stage with the scripted note."""
    fake = FakeLLMProvider().script(NOTE_PROMPT_NAME, scripted_note)
    with override_llm(fake, "llm.notes"):
        await run_note(pool, consultation)


async def run_output_job(
    pool: ArqRedis,
    *,
    tenant_id: str,
    session_id: str,
    output_id: str,
    template_name: str,
    template_id: str | None,
    extraction_id: str,
    note_id: str | None = None,
    job_try: int = 1,
) -> None:
    await generate_output(
        {
            "job_try": job_try,
            "max_tries": 3,
            "redis": pool,
            "job_id": job_id_for(session_id, output_id),
        },
        tenant_id,
        session_id,
        output_id,
        template_name,
        template_id,
        extraction_id,
        note_id,
    )


async def purge_output_dead_letters(pool: Any) -> list[dict[str, Any]]:
    """Removes (and returns) the dead-letter entries written by the output
    stage -- tests/test_queue.py expects the list empty."""
    removed = []
    for raw in await pool.lrange(DEAD_LETTER_KEY, 0, -1):
        entry = json.loads(raw)
        if entry["job_name"] == JOB_NAME:
            removed.append(entry)
            await pool.lrem(DEAD_LETTER_KEY, 0, raw)
    return removed
