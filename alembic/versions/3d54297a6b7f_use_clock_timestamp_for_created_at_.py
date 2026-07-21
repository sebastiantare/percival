"""use clock_timestamp for created_at/updated_at defaults

Revision ID: 3d54297a6b7f
Revises: a765992a391f
Create Date: 2026-07-21 01:11:18.809185

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '3d54297a6b7f'
down_revision: Union[str, None] = 'a765992a391f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLES = ["tenants", "api_keys", "audit_events"]


def upgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN created_at SET DEFAULT clock_timestamp()")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN updated_at SET DEFAULT clock_timestamp()")


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN created_at SET DEFAULT now()")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN updated_at SET DEFAULT now()")
