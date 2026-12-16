"""Job queue infrastructure (ARQ on Redis) -- design.md D1: event-driven
pipeline stages, each independently retryable and re-runnable.

Idempotency: ARQ's `_job_id` on enqueue_job is the dedup primitive --
enqueuing with a `_job_id` that's already queued/running is a no-op
(returns None instead of a Job). Callers should pass a job_id derived from
the resource being processed (e.g. f"transcribe:{session_id}") so retries
after a timeout never double-enqueue the same unit of work.

Retries (ARQ 0.28, checked against arq.worker.Worker.run_job): a job runs
again only when it raises arq.Retry, or when a worker shutdown cancels it.
Any other exception fails the job on the spot -- there is no automatic
retry -- and so does a job that outlives its ARQ timeout (the worker
cancels it; the job's own except-blocks never see an Exception). So each
stage classifies its failures itself: transient ones raise Retry until the
last attempt, everything else is final at once, and a stage enforces its
own time limit inside the job (asyncio.timeout) below its ARQ timeout.
run_stage_with_dead_letter() packages that; extraction/jobs.py and
notes/jobs.py spell out the same rules inline.

ARQ's job context carries `job_try` but no `max_tries`. register_stage()
injects the stage's limit into the context (MAX_TRIES_KEY), so
is_final_attempt() reads the same number ARQ enforces; it gives ARQ one
spare try (INTERRUPTION_SPARE_TRIES) for the final attempt being cancelled
by a worker shutdown.

Dead-letter handling: ARQ has no built-in DLQ. record_dead_letter() keeps a
Redis list of final failures: job name, arguments (ids), an error *code*
and the time -- never an exception message, which can carry PHI.
"""

import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any, overload

from arq import Retry, create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.cron import CronJob
from arq.worker import Function, Worker, func

from percival.aimodels import get_catalog
from percival.config import get_settings
from percival.errors import PercivalError
from percival.llm.registry import validate_llm_roles

logger = logging.getLogger(__name__)

DEFAULT_MAX_TRIES = 3
# ARQ is allowed one try more than the stage's own limit. A worker shutdown
# cancels a running job and ARQ runs it again with job_try + 1; when that
# happens to the final attempt, ARQ would otherwise refuse the re-run
# before calling the stage ("max retries exceeded") and the stage could
# never record its failure. The spare run is a normal final attempt.
INTERRUPTION_SPARE_TRIES = 1
MAX_TRIES_KEY = "max_tries"
DEAD_LETTER_KEY = "percival:dead_letter"
DEFAULT_RETRY_BASE_DELAY_SECONDS = 15.0


def _redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(get_settings().redis_url)


_pool: ArqRedis | None = None


async def get_arq_pool() -> ArqRedis:
    """Cached like db.session's engine singleton -- one pool per process,
    reused across requests/jobs rather than opening a new Redis connection
    each call."""
    global _pool
    if _pool is None:
        _pool = await create_pool(_redis_settings())
    return _pool


async def enqueue_stage(
    pool: ArqRedis, function_name: str, *args: object, job_id: str
) -> bool:
    """Returns True if a new job was enqueued, False if job_id was already
    queued/running (the idempotent-retry case)."""
    job = await pool.enqueue_job(function_name, *args, _job_id=job_id)
    return job is not None


async def record_dead_letter(
    pool: ArqRedis,
    *,
    job_name: str,
    args: tuple[object, ...],
    error: str,
    tenant_id: str | None = None,
) -> None:
    """`error` is an error code or exception class name, never a message."""
    entry = {
        "job_name": job_name,
        "args": [repr(a) for a in args],
        "error": error,
        "tenant_id": tenant_id,
        "failed_at": datetime.now(UTC).isoformat(),
    }
    await pool.lpush(DEAD_LETTER_KEY, json.dumps(entry))  # type: ignore[misc]


def register_stage(
    coroutine: Callable[..., Awaitable[Any]],
    *,
    name: str,
    timeout: float | None = None,
    max_tries: int = DEFAULT_MAX_TRIES,
) -> Function:
    """The ARQ registration of a pipeline stage: its context carries
    MAX_TRIES_KEY = max_tries, and ARQ allows max_tries plus the spare."""

    async def run_stage(ctx: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        ctx[MAX_TRIES_KEY] = max_tries
        return await coroutine(ctx, *args, **kwargs)

    run_stage.__qualname__ = getattr(coroutine, "__qualname__", name)
    run_stage.__doc__ = coroutine.__doc__
    return func(
        run_stage, name=name, timeout=timeout, max_tries=max_tries + INTERRUPTION_SPARE_TRIES
    )


def is_final_attempt(ctx: dict[str, Any]) -> bool:
    """True on the stage's last allowed attempt, or later (the spare run
    after an interrupted final attempt). A context without MAX_TRIES_KEY
    (a function registered without register_stage, or a direct call)
    uses the worker-wide limit, WorkerSettings.max_tries."""
    max_tries = int(ctx.get(MAX_TRIES_KEY, DEFAULT_MAX_TRIES))
    return int(ctx.get("job_try", 1)) >= max_tries


def default_error_code(exc: BaseException) -> str:
    """A PHI-free name for a failure: the domain error code, or the
    exception class name."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, PercivalError):
        return exc.code
    return type(exc).__name__


def _never_retry(exc: BaseException) -> bool:
    return False


async def run_stage_with_dead_letter(
    ctx: dict[str, Any],
    *,
    job_name: str,
    args: tuple[object, ...],
    tenant_id: str | None,
    fn: Callable[[], Awaitable[None]],
    retryable: Callable[[BaseException], bool] = _never_retry,
    error_code: Callable[[BaseException], str] = default_error_code,
    on_final_failure: Callable[[BaseException, str], Awaitable[None]] | None = None,
    retry_base_delay_seconds: float = DEFAULT_RETRY_BASE_DELAY_SECONDS,
) -> None:
    """Runs one attempt of a stage body with ARQ's retry rules made explicit:

    - success: returns;
    - a retryable failure before the last attempt: raises arq.Retry,
      deferred by retry_base_delay_seconds x attempt -- the only exception
      ARQ retries;
    - anything else (a non-retryable failure on any attempt, a retryable one
      on the last attempt): final. on_final_failure(exc, code) runs (the
      stage marks its resource failed, audits, notifies), a dead-letter
      entry with the error code is written, and the exception is re-raised
      so ARQ records the job as failed. A failure while recording is
      logged, never raised in place of the original.

    Logs carry the job name, attempt and error code only."""
    try:
        await fn()
    except Exception as exc:
        code = error_code(exc)
        job_try = int(ctx.get("job_try", 1))
        if retryable(exc) and not is_final_attempt(ctx):
            delay = retry_base_delay_seconds * job_try
            logger.warning(
                "%s failed on attempt %d (%s); retrying in %.0f s", job_name, job_try, code, delay
            )
            raise Retry(defer=delay) from exc
        logger.warning("%s failed for good on attempt %d (%s)", job_name, job_try, code)
        if on_final_failure is not None:
            try:
                await on_final_failure(exc, code)
            except Exception as record_exc:
                logger.error(
                    "%s: could not record the final failure (%s while recording %s)",
                    job_name,
                    type(record_exc).__name__,
                    code,
                )
        try:
            await record_dead_letter(
                ctx["redis"], job_name=job_name, args=args, error=code, tenant_id=tenant_id
            )
        except Exception as dl_exc:
            logger.error(
                "%s: could not write the dead letter (%s)", job_name, type(dl_exc).__name__
            )
        raise


StageFunction = Callable[..., Awaitable[object]] | Function


def _stage_functions() -> list[StageFunction]:
    # Imported lazily (not at module load) to avoid a queue.py <-> jobs.py
    # import cycle -- every stage module imports helpers from this module.
    from percival.extraction.jobs import JOB_NAME as EXTRACT_JOB_NAME
    from percival.extraction.jobs import extract_session, job_timeout_seconds
    from percival.notes.jobs import JOB_NAME as NOTE_JOB_NAME
    from percival.notes.jobs import generate_note
    from percival.notes.jobs import job_timeout_seconds as note_job_timeout_seconds
    from percival.platform.webhook_jobs import JOB_NAME as WEBHOOK_JOB_NAME
    from percival.platform.webhook_jobs import deliver_webhooks
    from percival.platform.webhook_jobs import job_timeout_seconds as webhook_job_timeout_seconds
    from percival.templates.jobs import JOB_NAME as OUTPUT_JOB_NAME
    from percival.templates.jobs import generate_output
    from percival.templates.jobs import job_timeout_seconds as output_job_timeout_seconds
    from percival.transcripts.jobs import JOB_NAME as TRANSCRIBE_JOB_NAME
    from percival.transcripts.jobs import job_timeout_seconds as transcribe_job_timeout_seconds
    from percival.transcripts.jobs import transcribe_session_audio

    return [
        # Each stage enforces its own limit on the slow call inside the job
        # and gets an ARQ timeout above it (see the stage modules), so a slow
        # attempt fails where its failure is recorded instead of being
        # cancelled by the worker (ARQ's default is 300 s).
        register_stage(
            transcribe_session_audio,
            name=TRANSCRIBE_JOB_NAME,
            timeout=transcribe_job_timeout_seconds(),
        ),
        register_stage(extract_session, name=EXTRACT_JOB_NAME, timeout=job_timeout_seconds()),
        register_stage(generate_note, name=NOTE_JOB_NAME, timeout=note_job_timeout_seconds()),
        register_stage(
            generate_output, name=OUTPUT_JOB_NAME, timeout=output_job_timeout_seconds()
        ),
        # One try: a delivery that is not sent is picked up by the retry
        # sweep below anyway.
        func(
            deliver_webhooks,
            name=WEBHOOK_JOB_NAME,
            timeout=webhook_job_timeout_seconds(),
            max_tries=1,
        ),
    ]


def _cron_jobs() -> list[CronJob]:
    from percival.platform.webhook_jobs import retry_cron_job

    return [retry_cron_job()]


async def _on_worker_startup(ctx: dict[str, Any]) -> None:
    # Same check the API runs in create_app(): a broken model catalog (or an
    # LLM role whose provider has no adapter) fails the worker's boot with a
    # readable error instead of its first job, and near-retirement models log
    # a warning.
    validate_llm_roles(get_catalog())


class _LazySequence[T](Sequence[T]):
    """A WorkerSettings list resolved on first use -- the worker reads it
    once at start-up. Building the list while this module is being imported
    imports every stage module from here, and each stage module imports this
    one, so importing a stage module first in a fresh process (a test, a
    script) used to hit a half-initialized module."""

    def __init__(self, load: Callable[[], list[T]]) -> None:
        self._load_items = load
        self._items: list[T] | None = None

    def _load(self) -> list[T]:
        if self._items is None:
            self._items = self._load_items()
        return self._items

    @overload
    def __getitem__(self, index: int) -> T: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[T]: ...

    def __getitem__(self, index: int | slice) -> T | Sequence[T]:
        return self._load()[index]

    def __len__(self) -> int:
        return len(self._load())


class WorkerSettings:
    """ARQ worker entrypoint: the pipeline stages (transcription,
    extraction, notes, template outputs), webhook delivery, and the webhook
    retry sweep."""

    redis_settings = _redis_settings()
    max_tries = DEFAULT_MAX_TRIES
    functions: Sequence[StageFunction] = _LazySequence(_stage_functions)
    cron_jobs: Sequence[CronJob] = _LazySequence(_cron_jobs)
    on_startup = _on_worker_startup


async def run_worker() -> Worker:  # pragma: no cover -- process entrypoint, not unit-tested
    from arq.worker import run_worker as _run_worker

    return _run_worker(WorkerSettings)  # type: ignore[arg-type]
