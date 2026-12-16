"""Transcription pipeline stage -- design.md D1: event-driven, idempotent,
retryable stage runner (task 2.6/2.8 wiring: batch upload -> ASR -> persisted
transcript -> session completed -> audio discarded, task 2.10's trigger).

Enqueued from api/v1/session_audio.py with job_id=f"transcribe:{session_id}"
so a retried upload request (idempotency middleware already dedupes the
HTTP call, this is a second, independent safety net at the queue layer)
never double-enqueues the same unit of work.

Retries (platform/queue.py explains ARQ's rules): transient failures -- the
ASR provider rate limiting, timing out, dropping the connection or
answering 5xx; object storage or the database being unreachable; the
attempt running out of time -- raise arq.Retry until the last attempt.
Everything else (bad credentials, a provider 4xx, no audio, a result that
does not validate) is final at once. A final failure is never silent: the
session is marked `failed`, a `session.transcription_failed` audit event
and a `session.failed` webhook carry the error code, and a dead-letter
entry is written (transcripts/finalize.py::fail_session,
platform/queue.py::run_stage_with_dead_letter).

No speech: a provider answer without any segment (silence, noise) stores no
transcript and fails the session with `no_speech_detected` (audit event and
webhook as above) -- an outcome, not a job failure, so no retry and no
dead letter. Before WP4b it completed with an empty transcript.

Time limit: each attempt runs under asyncio.timeout(
Settings.transcription_timeout_seconds); the ARQ job timeout is set
JOB_TIMEOUT_MARGIN_SECONDS above it (platform/queue.py), so a slow attempt
ends as a TimeoutError inside the job -- retried, and recorded when final
-- instead of being cancelled by the worker, which skips every handler.

Nothing here logs or stores PHI: logs, audit details, webhook payloads and
dead-letter entries carry ids and error codes; errors whose text can quote
the data (SQLAlchemy, pydantic) are replaced by ones that do not.
"""

import asyncio
import logging
from typing import Any

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import ValidationError
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError

from percival.asr.base import ASRTransientError
from percival.asr.registry import get_asr_batch
from percival.config import get_settings
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_session_factory
from percival.errors import PercivalError
from percival.ingestion.models import FailureStage, Session
from percival.ingestion.storage import download_audio, transient_audio_key
from percival.platform.queue import run_stage_with_dead_letter
from percival.transcripts.finalize import NO_SPEECH_DETECTED, complete_session, fail_session
from percival.transcripts.service import persist_transcript

logger = logging.getLogger(__name__)

JOB_NAME = "transcribe_session_audio"
# Headroom above Settings.transcription_timeout_seconds for recording a
# final failure (database, webhooks with a 10 s timeout per endpoint).
JOB_TIMEOUT_MARGIN_SECONDS = 120.0
_RETRY_BASE_DELAY_SECONDS = 15.0


class TranscriptionError(PercivalError):
    """A failure of the transcription stage itself (not of the provider)."""

    code = "transcription_failed"


class TranscriptionInputError(TranscriptionError):
    code = "transcription_input_missing"


class TranscriptionStorageError(TranscriptionError):
    code = "transcription_storage_failed"


class TranscriptionStorageUnavailableError(TranscriptionError):
    """Object storage unreachable or answering 5xx: retried."""

    code = "transcription_storage_unavailable"


class TranscriptionResultError(TranscriptionError):
    code = "transcription_result_invalid"


class TranscriptionPersistenceError(TranscriptionError):
    code = "transcription_persistence_failed"


class TranscriptionStoreUnavailableError(TranscriptionError):
    """The database dropped the connection while storing: retried."""

    code = "transcription_store_unavailable"


def job_id_for(session_id: str) -> str:
    return f"transcribe:{session_id}"


def job_timeout_seconds() -> float:
    """The ARQ timeout for transcribe_session_audio (platform/queue.py)."""
    return get_settings().transcription_timeout_seconds + JOB_TIMEOUT_MARGIN_SECONDS


def _http_client() -> httpx.AsyncClient:
    # Seam for tests (webhook deliveries through a mock transport).
    return httpx.AsyncClient()


def error_code(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "transcription_timeout"
    if isinstance(exc, PercivalError):
        return exc.code
    return type(exc).__name__


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, ASRTransientError | TimeoutError | ConnectionError):
        return True
    return isinstance(
        exc,
        OperationalError
        | InterfaceError
        | TranscriptionStoreUnavailableError
        | TranscriptionStorageUnavailableError,
    )


async def transcribe_session_audio(ctx: dict[str, Any], tenant_id: str, session_id: str) -> None:
    job_try = int(ctx.get("job_try", 1))

    async def record_failure(exc: BaseException, code: str) -> None:
        await _record_failure(tenant_id, session_id, code=code, job_try=job_try)

    await run_stage_with_dead_letter(
        ctx,
        job_name=JOB_NAME,
        args=(tenant_id, session_id),
        tenant_id=tenant_id,
        fn=lambda: _run(tenant_id, session_id),
        retryable=is_retryable,
        error_code=error_code,
        on_final_failure=record_failure,
        retry_base_delay_seconds=_RETRY_BASE_DELAY_SECONDS,
    )


async def _download(tenant_id: str, session_id: str, audio_format: str) -> bytes:
    try:
        return await download_audio(transient_audio_key(tenant_id, session_id, audio_format))
    except ClientError as exc:
        error = exc.response.get("Error", {}).get("Code", "")
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0
        if error in ("NoSuchKey", "NotFound", "404"):
            # E.g. the retention TTL removed it before a late retry.
            raise TranscriptionInputError(
                f"The audio of session {session_id} is not in storage."
            ) from None
        error_cls = (
            TranscriptionStorageUnavailableError if status >= 500 else TranscriptionStorageError
        )
        raise error_cls(
            f"Downloading the audio of session {session_id} failed ({error or status})."
        ) from None
    except BotoCoreError as exc:
        raise TranscriptionStorageUnavailableError(
            f"Downloading the audio of session {session_id} failed ({type(exc).__name__})."
        ) from None


async def _run(tenant_id: str, session_id: str) -> None:
    async with asyncio.timeout(get_settings().transcription_timeout_seconds):
        await _transcribe(tenant_id, session_id)


async def _transcribe(tenant_id: str, session_id: str) -> None:
    async with get_session_factory()() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Session)
        clinical_session = await repo.get(session_id)
        if clinical_session is None or clinical_session.is_terminal:
            # Already handled (a prior attempt succeeded or failed for good,
            # or the session was cancelled) or the session vanished --
            # nothing to do.
            logger.warning(
                "Transcription skipped for session %s: session is %s",
                session_id,
                "missing" if clinical_session is None else clinical_session.status,
            )
            return
        if clinical_session.audio_format is None:
            raise TranscriptionInputError(
                f"Session {session_id} has no audio_format set; nothing to transcribe."
            )
        audio_format = clinical_session.audio_format
        locale = clinical_session.locale
        # End the read transaction before the (long) provider call: no
        # connection is held idle in a transaction meanwhile. Forget the
        # loaded row so complete_session() reads the session afresh (it may
        # have been cancelled in the meantime).
        await db.commit()
        db.expunge_all()

        audio_bytes = await _download(tenant_id, session_id, audio_format)
        provider = get_asr_batch()
        language = locale.split("-")[0] if locale else None
        try:
            result = await provider.transcribe_file(
                audio_bytes,
                filename=f"audio.{audio_format}",
                language=language,
                locale=locale,
            )
        except ValidationError as exc:
            # A pydantic error's text quotes the offending input (transcript).
            raise TranscriptionResultError(
                f"The ASR result for session {session_id} did not validate "
                f"({exc.error_count()} error(s))."
            ) from None

        if not result.segments:
            # Nothing was recognised (silence, noise): no transcript is
            # stored and the session fails explicitly -- never `completed`
            # with an empty transcript. Not a stage failure: no retry, no
            # dead letter.
            async with _http_client() as http_client:
                await fail_session(
                    db,
                    http_client,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    error_code=NO_SPEECH_DETECTED,
                    stage=FailureStage.TRANSCRIPTION,
                    details={"provider": result.provider},
                )
            return

        try:
            await persist_transcript(db, tenant_id=tenant_id, session_id=session_id, result=result)
            async with _http_client() as http_client:
                await complete_session(
                    db,
                    http_client,
                    tenant_id=tenant_id,
                    session_id=session_id,
                    transcribed_details={
                        "provider": result.provider,
                        "segment_count": len(result.segments),
                    },
                )
            await db.commit()
        except SQLAlchemyError as exc:
            await db.rollback()
            # Even with hide_parameters on the engine, keep the error class
            # only: what reaches ARQ's log is this message.
            error_cls = (
                TranscriptionStoreUnavailableError
                if isinstance(exc, OperationalError | InterfaceError)
                else TranscriptionPersistenceError
            )
            raise error_cls(
                f"Storing the transcript of session {session_id} failed ({type(exc).__name__})."
            ) from None


async def _record_failure(tenant_id: str, session_id: str, *, code: str, job_try: int) -> None:
    async with get_session_factory()() as db, _http_client() as http_client:
        failed = await fail_session(
            db,
            http_client,
            tenant_id=tenant_id,
            session_id=session_id,
            error_code=code,
            stage=FailureStage.TRANSCRIPTION,
            details={"job_try": job_try},
        )
    if not failed:
        logger.warning(
            "Transcription failure (%s) of session %s not recorded: session missing or "
            "already terminal",
            code,
            session_id,
        )
