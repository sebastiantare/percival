"""Builders for the extraction tests: model-facing drafts as plain dicts (what
a real model returns; FakeLLMProvider validates them against ExtractionDraft
exactly like a real reply), transcripts persisted through the real service,
and completed sessions created through the tenant-scoped repository (never
session.add() on an RLS table)."""

import json
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from percival.asr.models import TranscriptResult, TranscriptSegment
from percival.db.repository import TenantScopedRepository
from percival.ingestion.models import Session as ClinicalSession
from percival.ingestion.models import SessionStatus
from percival.platform.models import Tenant
from percival.platform.webhooks import register_endpoint
from percival.transcripts.models import Transcript
from percival.transcripts.service import persist_transcript


def fact(
    text: str, *cites: int, confidence: float = 0.9, uncertain: bool = False
) -> dict[str, Any]:
    return {"text": text, "cites": list(cites), "confidence": confidence, "uncertain": uncertain}


def statement(*cites: int, confidence: float = 0.9, uncertain: bool = False) -> dict[str, Any]:
    return {"cites": list(cites), "confidence": confidence, "uncertain": uncertain}


def measurement(
    value: float, unit: str, *cites: int, confidence: float = 0.9, uncertain: bool = False
) -> dict[str, Any]:
    return {
        "value": value,
        "unit": unit,
        "cites": list(cites),
        "confidence": confidence,
        "uncertain": uncertain,
    }


def blood_pressure(
    systolic: float, diastolic: float, *cites: int, confidence: float = 0.9
) -> dict[str, Any]:
    return {
        "systolic": systolic,
        "diastolic": diastolic,
        "cites": list(cites),
        "confidence": confidence,
        "uncertain": False,
    }


def medication(
    name: dict[str, Any],
    *,
    dose: dict[str, Any] | None = None,
    route: dict[str, Any] | None = None,
    frequency: dict[str, Any] | None = None,
    duration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "dose": [dose] if dose else [],
        "route": [route] if route else [],
        "frequency": [frequency] if frequency else [],
        "duration": [duration] if duration else [],
    }


def symptom(
    name: dict[str, Any],
    *,
    negated: bool = False,
    onset: dict[str, Any] | None = None,
    severity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "negated": negated,
        "onset": [onset] if onset else [],
        "severity": [severity] if severity else [],
    }


def allergy(substance: dict[str, Any], reaction: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"substance": substance, "reaction": [reaction] if reaction else []}


_EMPTY_VITALS = {
    "blood_pressure": [],
    "heart_rate": [],
    "respiratory_rate": [],
    "temperature": [],
    "oxygen_saturation": [],
    "weight": [],
    "height": [],
    "blood_glucose": [],
}
_EMPTY_PLAN = {
    "prescribed_medications": [],
    "tests_ordered": [],
    "non_pharmacological": [],
    "follow_up": [],
}


def draft(**sections: Any) -> dict[str, Any]:
    """A complete ExtractionDraft dict: every section the caller does not
    give is empty; `vital_signs` and `plan` may be given partially."""
    out: dict[str, Any] = {
        "chief_complaint": [],
        "history_of_present_illness": [],
        "symptoms": [],
        "vital_signs": dict(_EMPTY_VITALS),
        "current_medications": [],
        "allergies": [],
        "no_known_allergies": [],
        "personal_pathological_history": [],
        "family_history": [],
        "physical_examination": [],
        "assessment": [],
        "plan": dict(_EMPTY_PLAN),
        "patient_education": [],
    }
    for key, value in sections.items():
        if key == "vital_signs":
            out["vital_signs"] = {**_EMPTY_VITALS, **value}
        elif key == "plan":
            out["plan"] = {**_EMPTY_PLAN, **value}
        else:
            out[key] = value
    return out


def transcript_result(
    texts: list[str],
    *,
    low_confidence: set[int] | frozenset[int] = frozenset(),
    confidence: float | None = None,
) -> TranscriptResult:
    """One segment per text, indexed 0..n-1, two seconds each."""
    segments = [
        TranscriptSegment(
            index=i,
            text=text,
            start_seconds=2.0 * i,
            end_seconds=2.0 * i + 2.0,
            words=[],
            confidence=confidence,
            low_confidence=i in low_confidence,
        )
        for i, text in enumerate(texts)
    ]
    return TranscriptResult(
        text=" ".join(texts),
        language="es",
        duration_seconds=2.0 * len(texts),
        segments=segments,
        provider="test-asr",
        model="test-asr-model",
    )


async def make_tenant(db: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    db.add(tenant)
    await db.flush()
    return tenant


async def make_session(
    db: AsyncSession,
    tenant_id: str,
    *,
    status: SessionStatus = SessionStatus.COMPLETED,
    locale: str = "es-CL",
) -> ClinicalSession:
    repo = await TenantScopedRepository.create(db, tenant_id, ClinicalSession)
    clinical_session = ClinicalSession(
        tenant_id=tenant_id,
        professional_ref="dr-extraction-test",
        mode="presential",
        locale=locale,
        status=status.value,
    )
    repo.add(clinical_session)
    await db.flush()
    return clinical_session


async def make_transcript(
    db: AsyncSession, tenant_id: str, session_id: str, result: TranscriptResult
) -> Transcript:
    transcript = await persist_transcript(
        db, tenant_id=tenant_id, session_id=session_id, result=result
    )
    await db.commit()
    return transcript


async def purge_extraction_dead_letters(pool: Any) -> list[dict[str, Any]]:
    """Removes (and returns) the dead-letter entries written by the
    extraction stage -- tests/test_queue.py expects the list empty."""
    from percival.extraction.jobs import JOB_NAME
    from percival.platform.queue import DEAD_LETTER_KEY

    removed = []
    for raw in await pool.lrange(DEAD_LETTER_KEY, 0, -1):
        entry = json.loads(raw)
        if entry["job_name"] == JOB_NAME:
            removed.append(entry)
            await pool.lrem(DEAD_LETTER_KEY, 0, raw)
    return removed


class WebhookRecorder:
    """Registers a webhook endpoint for a tenant and captures what is sent to
    it through an httpx mock transport (no network)."""

    URL = "https://hooks.example.test/percival"

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def register(self, db: AsyncSession, tenant_id: str) -> None:
        await register_endpoint(db, tenant_id=tenant_id, url=self.URL)
        await db.commit()

    def _handler(self, request: httpx.Request) -> httpx.Response:
        self.events.append((request.headers["X-Percival-Event"], json.loads(request.content)))
        return httpx.Response(200)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handler))

    def of_type(self, event_type: str) -> list[dict[str, Any]]:
        return [payload for kind, payload in self.events if kind == event_type]
