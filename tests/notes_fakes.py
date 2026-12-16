"""Builders for the note tests: a realistic consultation persisted through the
real transcript service, its extraction produced by running the real
extraction stage with the fake extractor, model-facing note drafts as plain
dicts (FakeLLMProvider validates them against the lens schema exactly like a
real reply), and a runner for the note stage."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from arq.connections import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from percival.db.session import get_session_factory
from percival.extraction.jobs import extract_session, rerun_job_id
from percival.extraction.models import Extraction
from percival.extraction.service import get_latest_extraction
from percival.llm.fake_provider import FakeLLMProvider
from percival.llm.registry import override_llm
from percival.notes.jobs import auto_job_id, generate_note, request_job_id
from percival.notes.lenses import get_lens
from percival.transcripts.service import list_segments
from tests.extraction_fakes import (
    allergy,
    blood_pressure,
    draft,
    fact,
    make_session,
    make_tenant,
    make_transcript,
    medication,
    transcript_result,
)

NOTE_PROMPT_NAME = "clinical.note"
EXTRACT_PROMPT_NAME = "clinical.extract"

# A short consultation. Segment 0 carries no clinical fact: it must never
# reach the note model, which sees facts only.
CONSULTATION = [
    "Buenos días, ¿qué lo trae por acá?",
    "Me duele la cabeza hace tres días.",
    "¿Es alérgico a algún medicamento?",
    "Sí, a la penicilina, me da ronchas.",
    "Su presión es 128/84.",
    "Le voy a indicar paracetamol 500 mg cada ocho horas por cinco días.",
    "Mi impresión es una cefalea tensional.",
    "Control en dos semanas.",
]


def consultation_draft(*, reaction_confidence: float = 0.9) -> dict[str, Any]:
    """The extraction of CONSULTATION. With reaction_confidence below the
    review threshold (0.7) the allergy reaction is flagged needs_review."""
    return draft(
        chief_complaint=[fact("me duele la cabeza", 1)],
        history_of_present_illness=[fact("me duele la cabeza hace tres días", 1)],
        allergies=[
            allergy(
                fact("penicilina", 3),
                fact("ronchas", 3, confidence=reaction_confidence),
            )
        ],
        vital_signs={"blood_pressure": [blood_pressure(128, 84, 4)]},
        assessment=[{"description": fact("cefalea tensional", 6)}],
        plan={
            "prescribed_medications": [
                medication(
                    fact("paracetamol", 5),
                    dose=fact("500 mg", 5),
                    frequency=fact("cada ocho horas", 5),
                    duration=fact("por cinco días", 5),
                )
            ],
            "follow_up": [fact("control en dos semanas", 7)],
        },
    )


def section(content: str = "", *facts: str) -> dict[str, Any]:
    return {"content": content, "facts": list(facts)}


def note_draft(
    lens: str = "soap",
    *,
    title: str = "",
    title_facts: Sequence[str] = (),
    **sections: dict[str, Any],
) -> dict[str, Any]:
    """A complete reply for `lens`: sections not given are empty."""
    keys = [s.key for s in get_lens(lens).sections]
    unknown = sorted(set(sections) - set(keys))
    assert not unknown, f"not sections of lens {lens}: {unknown}"
    return {
        "title": title,
        "title_facts": list(title_facts),
        "sections": {key: sections.get(key, section()) for key in keys},
    }


SOAP_SUBJETIVO = (
    "Consulta por dolor de cabeza de 3 días de evolución. Alergia a penicilina, con ronchas."
)
SOAP_PLAN = "Paracetamol 500 mg cada 8 horas por 5 días. Control en 2 semanas."


def soap_draft() -> dict[str, Any]:
    """The note model's reply for the consultation, SOAP lens."""
    return note_draft(
        "soap",
        title="Cefalea tensional",
        title_facts=["assessment[0].description"],
        subjetivo=section(
            SOAP_SUBJETIVO,
            "chief_complaint",
            "history_of_present_illness[0]",
            "allergies[0].substance",
            "allergies[0].reaction",
        ),
        objetivo=section("Presión arterial 128/84 mmHg.", "vital_signs.blood_pressure[0]"),
        analisis=section("Cefalea tensional.", "assessment[0].description"),
        plan=section(SOAP_PLAN, "plan.prescribed_medications[0]", "plan.follow_up[0]"),
    )


def gastro_draft() -> dict[str, Any]:
    return note_draft(
        "gastroenterology",
        title="Cefalea tensional en control",
        title_facts=["assessment[0].description"],
        motivo_consulta=section("Dolor de cabeza.", "chief_complaint"),
        anamnesis=section("Dolor de cabeza de 3 días.", "history_of_present_illness[0]"),
        antecedentes=section(
            "Alergia a penicilina (ronchas).", "allergies[0].substance", "allergies[0].reaction"
        ),
        examen_fisico=section("PA 128/84 mmHg.", "vital_signs.blood_pressure[0]"),
        impresion_diagnostica=section("Cefalea tensional.", "assessment[0].description"),
        plan=section(SOAP_PLAN, "plan.prescribed_medications[0]", "plan.follow_up[0]"),
    )


@dataclass(frozen=True)
class Consultation:
    tenant_id: str
    session_id: str
    segment_ids: list[str]
    extraction_id: str


async def make_consultation(
    db: AsyncSession,
    pool: ArqRedis,
    name: str,
    *,
    texts: Sequence[str] = CONSULTATION,
    extraction: dict[str, Any] | None = None,
    tenant_id: str | None = None,
) -> Consultation:
    """A tenant (unless given), a completed session with a transcript, and
    a completed extraction made by the real stage with a fake extractor."""
    if tenant_id is None:
        tenant_id = (await make_tenant(db, name)).id
    clinical_session = await make_session(db, tenant_id)
    await db.commit()
    transcript = await make_transcript(
        db, tenant_id, clinical_session.id, transcript_result(list(texts))
    )
    segments = await list_segments(db, tenant_id=tenant_id, transcript_id=transcript.id)
    await db.commit()
    row = await run_extraction(
        pool,
        tenant_id,
        clinical_session.id,
        extraction if extraction is not None else consultation_draft(),
    )
    return Consultation(
        tenant_id=tenant_id,
        session_id=clinical_session.id,
        segment_ids=[s.id for s in segments],
        extraction_id=row.id,
    )


async def run_extraction(
    pool: ArqRedis, tenant_id: str, session_id: str, extraction: dict[str, Any]
) -> Extraction:
    fake = FakeLLMProvider().script(EXTRACT_PROMPT_NAME, extraction)
    with override_llm(fake, "llm.extractor"):
        await extract_session(
            {"job_try": 1, "max_tries": 3, "redis": pool, "job_id": rerun_job_id(session_id)},
            tenant_id,
            session_id,
            "rerun",
        )
    async with get_session_factory()() as db:
        row = await get_latest_extraction(db, tenant_id=tenant_id, session_id=session_id)
    assert row is not None and row.status == "completed"
    return row


async def run_note(
    pool: ArqRedis,
    consultation: Consultation,
    *,
    lens: str = "soap",
    trigger: str = "request",
    job_id: str | None = None,
    job_try: int = 1,
    extraction_id: str | None = None,
) -> str:
    """Runs the note stage once; returns the job id used."""
    if job_id is None:
        job_id = (
            auto_job_id(consultation.session_id, consultation.extraction_id)
            if trigger == "auto"
            else request_job_id(consultation.session_id)
        )
    await generate_note(
        {"job_try": job_try, "max_tries": 3, "redis": pool, "job_id": job_id},
        consultation.tenant_id,
        consultation.session_id,
        extraction_id or consultation.extraction_id,
        lens,
        trigger,  # type: ignore[arg-type]
    )
    return job_id


async def purge_note_dead_letters(pool: Any) -> list[dict[str, Any]]:
    """Removes (and returns) the dead-letter entries written by the note
    stage -- tests/test_queue.py expects the list empty."""
    from percival.notes.jobs import JOB_NAME
    from percival.platform.queue import DEAD_LETTER_KEY

    removed = []
    for raw in await pool.lrange(DEAD_LETTER_KEY, 0, -1):
        entry = json.loads(raw)
        if entry["job_name"] == JOB_NAME:
            removed.append(entry)
            await pool.lrem(DEAD_LETTER_KEY, 0, raw)
    return removed
