import json
from typing import Any

import pytest
from arq import Retry
from arq.connections import ArqRedis
from arq.worker import func
from ulid import ULID

from percival.config import get_settings
from percival.platform.queue import (
    DEAD_LETTER_KEY,
    DEFAULT_MAX_TRIES,
    INTERRUPTION_SPARE_TRIES,
    MAX_TRIES_KEY,
    WorkerSettings,
    enqueue_stage,
    get_arq_pool,
    is_final_attempt,
    record_dead_letter,
    register_stage,
    run_stage_with_dead_letter,
)


@pytest.fixture
async def arq_pool() -> ArqRedis:
    return await get_arq_pool()


async def test_enqueue_stage_dedups_same_job_id(arq_pool: ArqRedis) -> None:
    job_id = f"test-stage:{ULID()}"
    first = await enqueue_stage(arq_pool, "some_stage_function", "arg1", job_id=job_id)
    second = await enqueue_stage(arq_pool, "some_stage_function", "arg1", job_id=job_id)

    assert first is True
    assert second is False  # deduped -- same job_id already queued


async def test_enqueue_stage_different_job_ids_both_enqueue(arq_pool: ArqRedis) -> None:
    result_a = await enqueue_stage(
        arq_pool, "some_stage_function", job_id=f"test-stage:{ULID()}"
    )
    result_b = await enqueue_stage(
        arq_pool, "some_stage_function", job_id=f"test-stage:{ULID()}"
    )

    assert result_a is True
    assert result_b is True


async def test_is_final_attempt() -> None:
    assert is_final_attempt({"job_try": 3, "max_tries": 3}) is True
    assert is_final_attempt({"job_try": 1, "max_tries": 3}) is False
    assert is_final_attempt({"job_try": 5, "max_tries": 3}) is True
    # ARQ's real context has no max_tries: the worker-wide limit applies.
    assert is_final_attempt({"job_try": DEFAULT_MAX_TRIES}) is True
    assert is_final_attempt({"job_try": 1}) is False


async def test_register_stage_puts_its_limit_in_the_context_arq_never_provides() -> None:
    """ARQ 0.28 builds the job context from job_id, job_try, enqueue_time
    and score only (arq.worker.Worker.run_job). register_stage injects the
    stage's own limit, and gives ARQ one spare try so a final attempt
    cancelled by a worker shutdown still runs (and can record its failure)."""
    seen: list[dict[str, Any]] = []

    async def stage(ctx: dict[str, Any], arg: str) -> str:
        seen.append(dict(ctx))
        return arg

    registered = register_stage(stage, name="example_stage", timeout=12.0, max_tries=5)
    assert (registered.name, registered.timeout_s) == ("example_stage", 12.0)
    assert registered.max_tries == 5 + INTERRUPTION_SPARE_TRIES

    arq_context: dict[str, Any] = {"job_id": "j", "job_try": 4, "enqueue_time": 0, "score": 0}
    assert await registered.coroutine(arq_context, "x") == "x"
    assert seen[0][MAX_TRIES_KEY] == 5
    assert is_final_attempt(seen[0]) is False
    assert is_final_attempt({**seen[0], "job_try": 5}) is True


async def test_record_dead_letter_persists_entry(arq_pool: ArqRedis) -> None:
    await record_dead_letter(
        arq_pool,
        job_name="transcribe_session",
        args=("sess_123",),
        error="Deepgram timeout",
        tenant_id="tenant_abc",
    )

    raw = await arq_pool.lpop(DEAD_LETTER_KEY)  # type: ignore[misc]
    assert raw is not None
    entry = json.loads(raw)
    assert entry["job_name"] == "transcribe_session"
    assert entry["error"] == "Deepgram timeout"
    assert entry["tenant_id"] == "tenant_abc"


class _TransientError(Exception):
    pass


async def _example_stage(
    arq_pool: ArqRedis, job_try: int, exc: Exception, recorded: list[tuple[str, str]]
) -> None:
    async def failing() -> None:
        raise exc

    async def on_final_failure(error: BaseException, code: str) -> None:
        recorded.append((type(error).__name__, code))

    await run_stage_with_dead_letter(
        {"job_try": job_try, "redis": arq_pool},  # what ARQ passes: no max_tries
        job_name="example_stage",
        args=("tenant_x", "sess_x"),
        tenant_id="tenant_x",
        fn=failing,
        retryable=lambda e: isinstance(e, _TransientError),
        on_final_failure=on_final_failure,
        retry_base_delay_seconds=7,
    )


async def _pop_example_dead_letter(arq_pool: ArqRedis) -> dict[str, Any] | None:
    raw = await arq_pool.lpop(DEAD_LETTER_KEY)  # type: ignore[misc]
    return json.loads(raw) if raw is not None else None


async def test_non_retryable_failure_is_final_on_the_first_attempt(arq_pool: ArqRedis) -> None:
    """ARQ fails a job that raises anything but Retry at once, so a
    non-retryable failure on attempt 1 must be recorded right then (before
    WP4a it was treated as "not the last attempt" and left no trace)."""
    recorded: list[tuple[str, str]] = []

    with pytest.raises(ValueError):
        await _example_stage(arq_pool, 1, ValueError("paciente con fiebre"), recorded)

    assert recorded == [("ValueError", "ValueError")]
    entry = await _pop_example_dead_letter(arq_pool)
    assert entry is not None
    assert (entry["job_name"], entry["tenant_id"], entry["error"]) == (
        "example_stage",
        "tenant_x",
        "ValueError",  # the class name, never the message
    )
    assert "fiebre" not in json.dumps(entry)


async def test_retryable_failure_raises_retry_until_the_last_attempt(arq_pool: ArqRedis) -> None:
    recorded: list[tuple[str, str]] = []
    before = await arq_pool.llen(DEAD_LETTER_KEY)  # type: ignore[misc]

    with pytest.raises(Retry) as raised:
        await _example_stage(arq_pool, 2, _TransientError("slow down"), recorded)
    assert raised.value.defer_score == 14_000  # 7 s x attempt 2, in ms
    assert recorded == []
    assert await arq_pool.llen(DEAD_LETTER_KEY) == before  # type: ignore[misc]

    # The last attempt never raises Retry (ARQ would refuse the next try
    # without calling the stage): it is a final failure.
    with pytest.raises(_TransientError):
        await _example_stage(arq_pool, DEFAULT_MAX_TRIES, _TransientError("slow down"), recorded)
    assert recorded == [("_TransientError", "_TransientError")]
    entry = await _pop_example_dead_letter(arq_pool)
    assert entry is not None and entry["error"] == "_TransientError"


async def test_a_failing_failure_handler_does_not_hide_the_error(arq_pool: ArqRedis) -> None:
    async def failing() -> None:
        raise ValueError("original")

    async def broken_handler(error: BaseException, code: str) -> None:
        raise RuntimeError("database down")

    with pytest.raises(ValueError, match="original"):
        await run_stage_with_dead_letter(
            {"job_try": 1, "redis": arq_pool},
            job_name="example_stage",
            args=(),
            tenant_id=None,
            fn=failing,
            on_final_failure=broken_handler,
        )
    entry = await _pop_example_dead_letter(arq_pool)
    assert entry is not None and entry["error"] == "ValueError"


async def test_run_stage_with_dead_letter_succeeds_silently_on_success(
    arq_pool: ArqRedis,
) -> None:
    ran = []

    async def ok() -> None:
        ran.append(1)

    await run_stage_with_dead_letter(
        {"job_try": 1, "max_tries": 3, "redis": arq_pool},
        job_name="example_stage",
        args=(),
        tenant_id=None,
        fn=ok,
    )
    assert ran == [1]


def test_worker_registers_every_stage_with_its_limits_and_the_webhook_jobs() -> None:
    settings = get_settings()
    functions = {f.name: f for f in map(func, WorkerSettings.functions)}
    assert set(functions) == {
        "transcribe_session_audio",
        "extract_session",
        "generate_note",
        "generate_output",
        "deliver_webhooks",
    }
    stage_limits = {
        "transcribe_session_audio": settings.transcription_timeout_seconds,
        "extract_session": settings.extraction_timeout_seconds,
        "generate_note": settings.notes_timeout_seconds,
        "generate_output": settings.templates_timeout_seconds,
    }
    for name, inner_limit in stage_limits.items():
        registered = functions[name]
        # The stage's own time limit fires first, inside the job.
        assert registered.timeout_s is not None and registered.timeout_s > inner_limit
        assert registered.max_tries == DEFAULT_MAX_TRIES + INTERRUPTION_SPARE_TRIES
    (sweep,) = list(WorkerSettings.cron_jobs)
    assert sweep.name == "retry_due_webhook_deliveries"
    assert sweep.unique and sweep.second == 0 and sweep.minute is None
