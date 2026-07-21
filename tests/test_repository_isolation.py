"""Cross-tenant isolation -- specs/api-platform: Foreign resource invisible.

Proved against a throwaway tenant-owned demo table (not ApiKey -- see the
docstring on percival.platform.models.ApiKey for why that table is
deliberately exempt from RLS). This demo table has the exact shape any real
business resource (sessions, transcripts, notes, ...) will have from M1
onward: IdMixin + TimestampMixin + TenantScopedMixin, RLS enabled + forced,
same policy pattern as db/repository.py documents.

Two layers are tested independently:
  1. TenantScopedRepository (application-level filtering)
  2. Raw SQL with the RLS GUC set/unset (proves DB-level enforcement holds
     even if application code forgets to filter)
"""

from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import String, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, IdMixin, TenantScopedMixin, TimestampMixin
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_engine


class _DemoResource(Base, IdMixin, TimestampMixin, TenantScopedMixin):
    """Test-only stand-in for a real tenant-owned business resource. Not
    imported by alembic/env.py -- never appears in real migrations."""

    __tablename__ = "_demo_resource"

    label: Mapped[str] = mapped_column(String(100), default="")


@pytest.fixture(scope="session", autouse=True)
async def _demo_resource_table() -> AsyncGenerator[None]:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(_DemoResource.__table__.create, checkfirst=True)
        await conn.execute(text("ALTER TABLE _demo_resource ENABLE ROW LEVEL SECURITY"))
        await conn.execute(text("ALTER TABLE _demo_resource FORCE ROW LEVEL SECURITY"))
        await conn.execute(
            text(
                """
                CREATE POLICY tenant_isolation ON _demo_resource
                USING (tenant_id = current_setting('percival.tenant_id', true))
                WITH CHECK (tenant_id = current_setting('percival.tenant_id', true))
                """
            )
        )
    yield
    async with engine.begin() as conn:
        await conn.run_sync(_DemoResource.__table__.drop, checkfirst=True)


async def _make_tenant_row(session: AsyncSession, tenant_id: str, label: str) -> _DemoResource:
    repo = await TenantScopedRepository.create(session, tenant_id, _DemoResource)
    row = _DemoResource(tenant_id=tenant_id, label=label)
    repo.add(row)
    await session.flush()
    return row


async def test_repository_get_hides_other_tenants_row(db_session: AsyncSession) -> None:
    row_b = await _make_tenant_row(db_session, "tenant-a-fake-b-target", "b-row")
    await db_session.commit()

    repo_a = await TenantScopedRepository.create(db_session, "tenant-a-fake", _DemoResource)
    assert await repo_a.get(row_b.id) is None

    repo_owner = await TenantScopedRepository.create(
        db_session, "tenant-a-fake-b-target", _DemoResource
    )
    found = await repo_owner.get(row_b.id)
    assert found is not None
    assert found.id == row_b.id


async def test_repository_list_only_returns_own_tenant(db_session: AsyncSession) -> None:
    await _make_tenant_row(db_session, "tenant-list-a", "a1")
    await _make_tenant_row(db_session, "tenant-list-b", "b1")
    await _make_tenant_row(db_session, "tenant-list-b", "b2")
    await db_session.commit()

    repo_a = await TenantScopedRepository.create(db_session, "tenant-list-a", _DemoResource)
    rows_a = await repo_a.list()
    assert all(row.tenant_id == "tenant-list-a" for row in rows_a)
    assert len(rows_a) == 1

    repo_b = await TenantScopedRepository.create(db_session, "tenant-list-b", _DemoResource)
    rows_b = await repo_b.list()
    assert len(rows_b) == 2
    assert all(row.tenant_id == "tenant-list-b" for row in rows_b)


async def test_repository_add_refuses_wrong_tenant_entity(db_session: AsyncSession) -> None:
    repo_a = await TenantScopedRepository.create(db_session, "tenant-add-a", _DemoResource)
    rogue = _DemoResource(tenant_id="tenant-add-b", label="rogue")
    with pytest.raises(ValueError, match="Refusing to add"):
        repo_a.add(rogue)


async def test_repository_delete_cannot_remove_other_tenants_row(db_session: AsyncSession) -> None:
    row_b = await _make_tenant_row(db_session, "tenant-del-b", "b-row")
    await db_session.commit()

    repo_a = await TenantScopedRepository.create(db_session, "tenant-del-a", _DemoResource)
    assert await repo_a.delete(row_b.id) is False

    repo_b = await TenantScopedRepository.create(db_session, "tenant-del-b", _DemoResource)
    assert await repo_b.get(row_b.id) is not None


async def test_raw_sql_rls_denies_rows_without_matching_guc(db_session: AsyncSession) -> None:
    """Bypasses TenantScopedRepository entirely -- proves the database
    itself, not just application code, enforces isolation."""
    row_b = await _make_tenant_row(db_session, "tenant-rls-b", "b-row")
    await db_session.commit()

    await db_session.execute(
        text("SELECT set_config('percival.tenant_id', :tid, true)"), {"tid": "tenant-rls-a"}
    )
    result = await db_session.execute(
        text("SELECT id FROM _demo_resource WHERE id = :rid"), {"rid": row_b.id}
    )
    assert result.scalar_one_or_none() is None


async def test_raw_sql_rls_denies_all_rows_when_guc_unset(db_session: AsyncSession) -> None:
    """current_setting(..., true) is NULL when unset -> NULL = tenant_id is
    NULL, never TRUE -> fail closed, not fail open."""
    await _make_tenant_row(db_session, "tenant-rls-unset", "row")
    await db_session.commit()

    # Deliberately do not SET LOCAL percival.tenant_id here.
    result = await db_session.execute(text("SELECT count(*) FROM _demo_resource"))
    assert result.scalar_one() == 0


async def test_raw_sql_rls_allows_matching_tenant(db_session: AsyncSession) -> None:
    row = await _make_tenant_row(db_session, "tenant-rls-match", "row")
    await db_session.commit()

    await db_session.execute(
        text("SELECT set_config('percival.tenant_id', :tid, true)"), {"tid": "tenant-rls-match"}
    )
    result = await db_session.execute(
        text("SELECT id FROM _demo_resource WHERE id = :rid"), {"rid": row.id}
    )
    assert result.scalar_one_or_none() == row.id
