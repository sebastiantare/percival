"""Tenant-scoped repository base -- specs/api-platform: Multi-tenant isolation.

Every query for a tenant-owned resource must go through a repository built
by `TenantScopedRepository.create()`, which sets the Postgres RLS GUC
(percival.tenant_id) for the session's transaction *before* returning. This
gives two independent layers of enforcement:

  1. Application-level: every query below also filters by tenant_id explicitly.
  2. Database-level (defense-in-depth): Postgres row-level security policies
     (see alembic/versions/03adca186ce3_*) deny any row whose tenant_id
     doesn't match the GUC, even if application-level filtering is ever
     missed or bypassed via raw SQL.

Foreign resources resolve as None, not a permission error -- callers should
raise NotFoundError (404), never reveal that the row exists for another
tenant. See specs/api-platform: Foreign resource invisible.
"""

from sqlalchemy import ColumnExpressionArgument, UnaryExpression, select, text
from sqlalchemy import delete as sa_delete
from sqlalchemy.ext.asyncio import AsyncSession

from percival.db.base import TenantScopedModel

_OrderBy = ColumnExpressionArgument[object] | UnaryExpression[object]


class TenantScopedRepository[ModelT: TenantScopedModel]:
    def __init__(self, session: AsyncSession, tenant_id: str, model: type[ModelT]) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._model = model

    @classmethod
    async def create(
        cls, session: AsyncSession, tenant_id: str, model: type[ModelT]
    ) -> "TenantScopedRepository[ModelT]":
        # set_config(..., is_local=true) is SET LOCAL's parameterizable form
        # -- plain `SET LOCAL x = :param` is rejected by Postgres (SET
        # doesn't accept bind parameters). Scoped to the current transaction
        # only; never leaks to another request that reuses this connection
        # from the pool.
        await session.execute(
            text("SELECT set_config('percival.tenant_id', :tid, true)"), {"tid": tenant_id}
        )
        return cls(session, tenant_id, model)

    async def get(self, entity_id: str) -> ModelT | None:
        stmt = select(self._model).where(
            self._model.id == entity_id, self._model.tenant_id == self._tenant_id
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list(
        self,
        *,
        where: ColumnExpressionArgument[bool] | None = None,
        order_by: _OrderBy | tuple[_OrderBy, ...] | None = None,
        limit: int | None = None,
    ) -> list[ModelT]:
        """`where` adds an extra filter (e.g. a parent foreign key, for the
        common "list children of a resource" pattern) -- tenant_id is always
        applied regardless, so this can never widen a query past the
        repository's own tenant scope. `order_by` is one ordering or a
        tuple of them (e.g. a tie-breaker)."""
        stmt = select(self._model).where(self._model.tenant_id == self._tenant_id)
        if where is not None:
            stmt = stmt.where(where)
        if isinstance(order_by, tuple):
            stmt = stmt.order_by(*order_by)
        elif order_by is not None:
            stmt = stmt.order_by(order_by)
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    def add(self, entity: ModelT) -> None:
        if entity.tenant_id != self._tenant_id:
            raise ValueError(
                f"Refusing to add entity with tenant_id={entity.tenant_id!r} via a "
                f"repository scoped to tenant_id={self._tenant_id!r}."
            )
        self._session.add(entity)

    async def delete(self, entity_id: str) -> bool:
        stmt = (
            sa_delete(self._model)
            .where(self._model.id == entity_id, self._model.tenant_id == self._tenant_id)
            .returning(self._model.id)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None
