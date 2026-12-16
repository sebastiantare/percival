"""Integration tests run against the real Postgres started by
scripts/devstack.ps1 -- see design.md D1 (no mocking the database layer)."""

import os
from collections.abc import AsyncGenerator

from dotenv import dotenv_values

from percival.config import Settings, get_settings

# The suite asserts the packaged model catalog's defaults, but a developer's
# .env may point roles at other models (PERCIVAL_MODEL_ROLES) or at another
# catalog file (PERCIVAL_MODELS_FILE). pydantic-settings deep-merges dict
# settings across its sources, so a test cannot cancel a .env role with an
# environment variable. Read .env here instead, before any other percival
# module reads its settings: every value except those two overrides goes into
# the process environment (variables already set win, as they do in
# Settings), and Settings stops reading the file for the rest of the run.
_LOCAL_MODEL_OVERRIDES = {"PERCIVAL_MODEL_ROLES", "PERCIVAL_MODELS_FILE"}
for _name, _value in dotenv_values(".env").items():
    if _value is not None and _name.upper() not in _LOCAL_MODEL_OVERRIDES:
        os.environ.setdefault(_name, _value)
# The transcript review (extraction/transcript_review.py) is a second model
# call inside every extraction job, on the llm.classifier role. Tests of the
# extraction stage replace only llm.extractor, so with a real key for the
# classifier's provider in the environment each of them would make a paid
# call. Off for the suite; tests/test_transcript_review.py switches it on
# with a fake classifier.
os.environ.setdefault("PERCIVAL_TRANSCRIPT_REVIEW_ENABLED", "false")
Settings.model_config["env_file"] = None
get_settings.cache_clear()

import pytest  # noqa: E402
from arq.connections import ArqRedis  # noqa: E402
from arq.constants import default_queue_name, job_key_prefix  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from percival.db.session import get_session_factory  # noqa: E402
from percival.ingestion.storage import (  # noqa: E402
    configure_transient_lifecycle,
    ensure_bucket_exists,
)
from percival.platform.queue import get_arq_pool  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
async def _s3_bucket() -> None:
    await ensure_bucket_exists()
    await configure_transient_lifecycle()


async def _queued_note_jobs(pool: ArqRedis) -> set[str]:
    found = set()
    for prefix in ("note:", "webhooks:", "output:"):
        async for raw in pool.scan_iter(match=f"{job_key_prefix}{prefix}*"):
            key = raw.decode() if isinstance(raw, bytes) else str(raw)
            found.add(key.removeprefix(job_key_prefix))
    return found


@pytest.fixture(scope="session", autouse=True)
async def _purge_note_jobs_enqueued_by_tests() -> AsyncGenerator[None]:
    """Every completed extraction enqueues its automatic note job
    (extraction/jobs.py -> notes/jobs.py) into the real Redis, request
    paths queue webhook deliveries (platform/webhook_jobs.py) and template
    outputs (templates/jobs.py); no worker runs under test. Remove the note,
    output and webhook jobs this test session added, leaving any that were
    queued before it."""
    pool = await get_arq_pool()
    before = await _queued_note_jobs(pool)
    yield
    added = await _queued_note_jobs(pool) - before
    for job_id in added:
        await pool.delete(job_key_prefix + job_id)
    if added:
        await pool.zrem(default_queue_name, *added)

# percival.db.session caches a single global AsyncEngine (correct for
# production: one engine per process, uvicorn owns the loop). For that to be
# safe under pytest-asyncio, every test AND every async fixture must run on
# the same event loop, or the asyncpg pool ends up loop-bound to whichever
# ran first. Both scopes must be set -- see [tool.pytest.ini_options] in
# pyproject.toml (asyncio_default_fixture_loop_scope AND
# asyncio_default_test_loop_scope, both "session").


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession]:
    # NOTE: tests that call session.commit() persist real rows (no savepoint
    # wrapping yet). Acceptable for now since rows use random ULIDs/keys and
    # don't collide; proper per-test transactional isolation belongs with
    # the repository layer in task 1.5.
    async with get_session_factory()() as session:
        yield session
        await session.rollback()
