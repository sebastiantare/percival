"""Transcription pipeline stage -- design.md D1: event-driven, idempotent,
retryable stage runner (task 2.6/2.8 wiring: batch upload -> ASR -> persisted
transcript -> session completed -> audio discarded, task 2.10's trigger).

Enqueued from api/v1/session_audio.py with job_id=f"transcribe:{session_id}"
so a retried upload request (idempotency middleware already dedupes the
HTTP call, this is a second, independent safety net at the queue layer)
never double-enqueues the same unit of work.
"""

import httpx

from percival.asr.openai_provider import OpenAIBatchASRProvider
from percival.compliance.audit import record_event
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.ingestion.models import Session, SessionStatus
from percival.ingestion.storage import delete_session_audio, download_audio, transient_audio_key
from percival.platform.queue import is_final_attempt, run_stage_with_dead_letter
from percival.platform.webhooks import dispatch_event
from percival.transcripts.service import persist_transcript

JOB_NAME = "transcribe_session_audio"


def job_id_for(session_id: str) -> str:
    return f"transcribe:{session_id}"


async def transcribe_session_audio(ctx: dict[str, object], tenant_id: str, session_id: str) -> None:
    await run_stage_with_dead_letter(
        ctx,
        job_name=JOB_NAME,
        args=(tenant_id, session_id),
        tenant_id=tenant_id,
        fn=lambda: _run(ctx, tenant_id, session_id),
    )


async def _run(ctx: dict[str, object], tenant_id: str, session_id: str) -> None:
    session_factory = get_session_factory()
    async with session_factory() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        clinical_session = await repo.get(session_id)
        if clinical_session is None or clinical_session.is_terminal:
            # Already handled (a prior attempt succeeded/failed terminally)
            # or the session vanished -- nothing to do. Not an error: ARQ
            # retries call this function again after a transient failure,
            # and by then the session may already be COMPLETED.
            return

        if clinical_session.audio_format is None:
            raise ValueError(
                f"Session {session_id} has no audio_format set; nothing to transcribe."
            )

        try:
            key = transient_audio_key(tenant_id, session_id, clinical_session.audio_format)
            audio_bytes = await download_audio(key)

            provider = OpenAIBatchASRProvider()
            language = clinical_session.locale.split("-")[0] if clinical_session.locale else None
            result = await provider.transcribe_file(
                audio_bytes,
                filename=f"audio.{clinical_session.audio_format}",
                language=language,
                locale=clinical_session.locale,
            )

            await persist_transcript(
                db, tenant_id=tenant_id, session_id=session_id, result=result
            )
            clinical_session.transition(SessionStatus.COMPLETED)
            await record_event(
                db,
                tenant_id=tenant_id,
                action="session.transcribed",
                resource_type="session",
                resource_id=session_id,
                details={"provider": result.provider, "segment_count": len(result.segments)},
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

            async with httpx.AsyncClient() as http_client:
                await dispatch_event(
                    db,
                    http_client,
                    tenant_id=tenant_id,
                    event_type="session.completed",
                    payload={"session_id": session_id},
                )

            await db.commit()
        except Exception as exc:
            await db.rollback()
            if is_final_attempt(ctx):
                # Reload in this fresh transaction -- the object's identity
                # map state from the rolled-back transaction isn't trusted.
                fail_repo = await TenantScopedRepository.create(db, tenant_id, Session)
                failed_session = await fail_repo.get(session_id)
                if failed_session is not None and not failed_session.is_terminal:
                    failed_session.transition(SessionStatus.FAILED)
                    await record_event(
                        db,
                        tenant_id=tenant_id,
                        action="session.transcription_failed",
                        resource_type="session",
                        resource_id=session_id,
                        details={"error": str(exc)},
                    )
                    await db.commit()
            raise
