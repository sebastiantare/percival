"""Shared session wrap-up -- runs once a session's transcription has an
outcome, whichever path produced it (the batch ASR job, transcripts/jobs.py,
or the realtime streaming bridge, api/v1/session_stream.py), so both paths
do it identically rather than drifting apart.

complete_session(): a transcript exists. Mark the session completed,
discard its audio per the zero-retention default (task 2.10), audit-log
both steps, notify webhooks (`transcript.ready`, `session.completed`) and
start the next pipeline stage (clinical extraction, plan 2026-11-22 WP2).
A session whose transcription recognised no speech at all (no transcript,
or one without segments -- e.g. a stream of silence) is not completed
empty: it is failed with error code `no_speech_detected` instead (WP4b).

fail_session(): transcription cannot produce a transcript (terminal error,
retries exhausted, live transcription lost). Mark the session failed with
its error code and stage (stored on the row: GET /v1/sessions/{id} returns
them, WP6), audit it, notify `session.failed` (which carries both). The
audio is left to the retention TTL backstop
(storage.configure_transient_lifecycle).

Webhooks: with an http_client the deliveries are attempted inline (the
worker); with http_client=None they are recorded in the same commit as the
status change and handed to the worker (platform/webhook_jobs.py) -- what
the WebSocket handler uses, so a client waiting for its final message never
waits on a tenant's endpoint.

Commits: the outcome is committed *before* webhooks go out and before the
extraction job is enqueued, so a webhook receiver (or the extraction
worker) that reads the session or transcript right away sees them (before
2026-11-23 the webhooks went out ahead of the callers' commit). The callers'
own commit afterwards is a harmless no-op, kept for the early-return path."""

import logging

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.audit import record_event
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.extraction.jobs import enqueue_extraction
from percival.ingestion.models import FailureStage, Session, SessionStatus
from percival.ingestion.storage import delete_session_audio
from percival.platform.webhook_jobs import schedule_deliveries
from percival.platform.webhooks import dispatch_event, enqueue_event
from percival.transcripts.service import count_segments, get_transcript_by_session

logger = logging.getLogger(__name__)

TRANSCRIPTION_FAILED_ACTION = "session.transcription_failed"
# The transcription ran but recognised no speech: nothing to transcribe,
# extract or cite, so the session fails explicitly rather than completing
# with an empty transcript.
NO_SPEECH_DETECTED = "no_speech_detected"


async def complete_session(
    db: AsyncSession,
    http_client: httpx.AsyncClient | None,
    *,
    tenant_id: str,
    session_id: str,
    transcribed_details: dict[str, object] | None = None,
    stage: FailureStage = FailureStage.TRANSCRIPTION,
) -> int:
    """Returns the number of audio objects deleted. No-op (returns 0) if
    the session is missing or already terminal -- callers may race (e.g.
    the realtime bridge finalizing both on a clean 'end' and, redundantly,
    a lagging idle-timeout watchdog). Commits the caller's transaction.
    http_client=None queues the webhooks instead of sending them inline.

    No transcript, or a transcript without segments: the session is failed
    with NO_SPEECH_DETECTED at `stage` (the caller's: the batch job or the
    realtime bridge; fail_session: audit event, session.failed webhook) and
    0 is returned. Callers that report the outcome read the session's
    status afterwards."""
    repo = await TenantScopedRepository.create(db, tenant_id, Session)
    clinical_session = await repo.get(session_id)
    if clinical_session is None or clinical_session.is_terminal:
        return 0

    transcript = await get_transcript_by_session(db, tenant_id=tenant_id, session_id=session_id)
    segment_count = (
        await count_segments(db, tenant_id=tenant_id, transcript_id=transcript.id)
        if transcript is not None
        else 0
    )
    if transcript is None or segment_count == 0:
        logger.warning(
            "Session %s recognised no speech; failing it (%s) instead of completing it empty",
            session_id,
            NO_SPEECH_DETECTED,
        )
        await fail_session(
            db,
            http_client,
            tenant_id=tenant_id,
            session_id=session_id,
            error_code=NO_SPEECH_DETECTED,
            stage=stage,
            details={**(transcribed_details or {}), "segment_count": 0},
        )
        return 0

    clinical_session.transition(SessionStatus.COMPLETED)
    await record_event(
        db,
        tenant_id=tenant_id,
        action="session.transcribed",
        resource_type="session",
        resource_id=session_id,
        details=transcribed_details,
    )

    deleted_count = await delete_session_audio(tenant_id, session_id)
    await record_event(
        db,
        tenant_id=tenant_id,
        action="session.audio_discarded",
        resource_type="session",
        resource_id=session_id,
        details={"deleted_count": deleted_count},
    )

    # specs/api-platform webhooks: the finalized transcript is readable.
    events: list[tuple[str, dict[str, object]]] = [
        (
            "transcript.ready",
            {
                "session_id": session_id,
                "transcript_id": transcript.id,
                "segment_count": segment_count,
            },
        ),
        ("session.completed", {"session_id": session_id}),
    ]
    await _commit_and_notify(db, http_client, tenant_id=tenant_id, events=events)

    if get_settings().extraction_auto_enabled:
        await _start_extraction(db, tenant_id=tenant_id, session_id=session_id)

    return deleted_count


async def fail_session(
    db: AsyncSession,
    http_client: httpx.AsyncClient | None,
    *,
    tenant_id: str,
    session_id: str,
    error_code: str,
    stage: FailureStage,
    details: dict[str, object] | None = None,
) -> bool:
    """Marks a non-terminal session failed with `error_code` and `stage`
    (stored on the row), writes the `session.transcription_failed` audit
    event (code, stage and `details`: ids, counts and class names only,
    never exception text) and notifies `session.failed` with the same code
    and stage. Returns False -- and changes nothing -- when the session is
    missing or already terminal (a completed session is never downgraded).
    Commits the caller's transaction."""
    repo = await TenantScopedRepository.create(db, tenant_id, Session)
    clinical_session = await repo.get(session_id)
    if clinical_session is None or clinical_session.is_terminal:
        return False

    clinical_session.transition(SessionStatus.FAILED)
    clinical_session.error_code = error_code
    clinical_session.error_stage = stage.value
    await record_event(
        db,
        tenant_id=tenant_id,
        action=TRANSCRIPTION_FAILED_ACTION,
        actor_type="system",
        resource_type="session",
        resource_id=session_id,
        details={"error_code": error_code, "stage": stage.value, **(details or {})},
    )
    await _commit_and_notify(
        db,
        http_client,
        tenant_id=tenant_id,
        events=[
            (
                "session.failed",
                {
                    "session_id": session_id,
                    "status": "failed",
                    "error_code": error_code,
                    "error_stage": stage.value,
                },
            )
        ],
    )
    return True


async def _commit_and_notify(
    db: AsyncSession,
    http_client: httpx.AsyncClient | None,
    *,
    tenant_id: str,
    events: list[tuple[str, dict[str, object]]],
) -> None:
    if http_client is None:
        delivery_ids: list[str] = []
        for event_type, payload in events:
            delivery_ids += await enqueue_event(
                db, tenant_id=tenant_id, event_type=event_type, payload=payload
            )
        await db.commit()
        await schedule_deliveries(tenant_id, delivery_ids)
        return

    await db.commit()
    for event_type, payload in events:
        await dispatch_event(
            db, http_client, tenant_id=tenant_id, event_type=event_type, payload=payload
        )
    await db.commit()


async def _start_extraction(db: AsyncSession, *, tenant_id: str, session_id: str) -> None:
    """Enqueues the extraction stage. A queue failure must not undo or fail
    the completion (already committed): it is logged and audited, and
    POST /v1/sessions/{id}/extraction/rerun starts the stage by hand."""
    try:
        await enqueue_extraction(tenant_id, session_id, trigger="auto")
    except Exception as exc:
        logger.warning(
            "Could not enqueue extraction for session %s (%s); use the rerun endpoint",
            session_id,
            type(exc).__name__,
        )
        await record_event(
            db,
            tenant_id=tenant_id,
            action="extraction.enqueue_failed",
            actor_type="system",
            resource_type="session",
            resource_id=session_id,
            details={"error": type(exc).__name__},
        )
        await db.commit()
