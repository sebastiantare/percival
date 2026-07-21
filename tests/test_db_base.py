from sqlalchemy import Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from percival.db.base import Base, IdMixin, TenantScopedMixin, TimestampMixin, new_ulid


class _SampleTenantRow(Base, IdMixin, TimestampMixin, TenantScopedMixin):
    __tablename__ = "_sample_tenant_row"

    value: Mapped[int] = mapped_column(Integer, default=0)


def test_new_ulid_is_26_chars_crockford() -> None:
    value = new_ulid()
    assert len(value) == 26
    assert value == value.upper()


def test_new_ulid_is_unique() -> None:
    assert new_ulid() != new_ulid()


def test_id_mixin_column_type() -> None:
    col = _SampleTenantRow.__table__.c.id
    assert col.primary_key
    assert isinstance(col.type, String)


def test_tenant_scoped_mixin_adds_indexed_tenant_id() -> None:
    col = _SampleTenantRow.__table__.c.tenant_id
    assert col.nullable is False
    assert col.index is True


def test_timestamp_mixin_columns_present() -> None:
    cols = _SampleTenantRow.__table__.c
    assert "created_at" in cols
    assert "updated_at" in cols
