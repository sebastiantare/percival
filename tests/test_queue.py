import json

import pytest
from arq.connections import ArqRedis
from ulid import ULID

from percival.platform.queue import (
    DEAD_LETTER_KEY,
    enqueue_stage,
    get_arq_pool,
    is_final_attempt,
    record_dead_letter,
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


async def test_run_stage_with_dead_letter_records_only_on_final_attempt(
    arq_pool: ArqRedis,
) -> None:
    async def failing() -> None:
        raise RuntimeError("boom")

    # Not the final attempt -> exception propagates, no dead-letter entry.
    with pytest.raises(RuntimeError):
        await run_stage_with_dead_letter(
            {"job_try": 1, "max_tries": 3, "redis": arq_pool},
            job_name="example_stage",
            args=(),
            tenant_id=None,
            fn=failing,
        )
    assert await arq_pool.llen(DEAD_LETTER_KEY) == 0  # type: ignore[misc]

    # Final attempt -> recorded before re-raising.
    with pytest.raises(RuntimeError):
        await run_stage_with_dead_letter(
            {"job_try": 3, "max_tries": 3, "redis": arq_pool},
            job_name="example_stage",
            args=(),
            tenant_id=None,
            fn=failing,
        )
    raw = await arq_pool.lpop(DEAD_LETTER_KEY)  # type: ignore[misc]
    assert raw is not None
    assert json.loads(raw)["job_name"] == "example_stage"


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
