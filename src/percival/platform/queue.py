"""Job queue infrastructure (ARQ on Redis) -- design.md D1: event-driven
pipeline stages, each independently retryable and re-runnable.

Idempotency: ARQ's `_job_id` on enqueue_job is the dedup primitive --
enqueuing with a `_job_id` that's already queued/running is a no-op
(returns None instead of a Job). Callers should pass a job_id derived from
the resource being processed (e.g. f"transcribe:{session_id}") so retries
after a timeout never double-enqueue the same unit of work.

Dead-letter handling: ARQ has no built-in DLQ. record_dead_letter() below
is called from a job's except-block once retries are exhausted (ctx
provides job_try/max_tries so a job function can tell whether this was its
last attempt).
"""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.worker import Worker

from percival.config import get_settings

DEFAULT_MAX_TRIES = 3
DEAD_LETTER_KEY = "percival:dead_letter"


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
    entry = {
        "job_name": job_name,
        "args": [repr(a) for a in args],
        "error": error,
        "tenant_id": tenant_id,
        "failed_at": datetime.now(UTC).isoformat(),
    }
    await pool.lpush(DEAD_LETTER_KEY, json.dumps(entry))  # type: ignore[misc]


def is_final_attempt(ctx: dict[str, Any]) -> bool:
    return bool(ctx["job_try"] >= ctx.get("max_tries", DEFAULT_MAX_TRIES))


async def run_stage_with_dead_letter(
    ctx: dict[str, Any],
    *,
    job_name: str,
    args: tuple[object, ...],
    tenant_id: str | None,
    fn: Callable[[], Awaitable[None]],
) -> None:
    """Wraps a stage body: on failure, if this was the last allowed retry,
    records the failure to the dead-letter list before re-raising (ARQ still
    needs the exception to mark the job as failed in its own bookkeeping)."""
    try:
        await fn()
    except Exception as exc:
        if is_final_attempt(ctx):
            await record_dead_letter(
                ctx["redis"], job_name=job_name, args=args, error=str(exc), tenant_id=tenant_id
            )
        raise


def _stage_functions() -> list[Callable[..., Awaitable[object]]]:
    # Imported lazily (not at module load) to avoid a queue.py <-> jobs.py
    # import cycle -- jobs.py imports is_final_attempt/run_stage_with_dead_letter
    # from this module.
    from percival.transcripts.jobs import transcribe_session_audio

    return [transcribe_session_audio]


class WorkerSettings:
    """ARQ worker entrypoint. Real pipeline-stage functions are registered
    in `functions` from M1 onward (transcription, extraction, ...)."""

    redis_settings = _redis_settings()
    max_tries = DEFAULT_MAX_TRIES
    functions = _stage_functions()


async def run_worker() -> Worker:  # pragma: no cover -- process entrypoint, not unit-tested
    from arq.worker import run_worker as _run_worker

    return _run_worker(WorkerSettings)  # type: ignore[arg-type]
