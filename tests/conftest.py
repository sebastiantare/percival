"""Integration tests run against the real Postgres started by
scripts/devstack.ps1 -- see design.md D1 (no mocking the database layer)."""

from collections.abc import AsyncGenerator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from percival.db.session import get_session_factory
from percival.ingestion.storage import configure_transient_lifecycle, ensure_bucket_exists


@pytest.fixture(scope="session", autouse=True)
async def _s3_bucket() -> None:
    await ensure_bucket_exists()
    await configure_transient_lifecycle()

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
