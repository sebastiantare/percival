"""enable RLS on transcripts

Revision ID: 325b7e606848
Revises: f26f95e7f3fa
Create Date: 2026-07-21 19:42:09.236265

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '325b7e606848'
down_revision: Union[str, None] = 'f26f95e7f3fa'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for table in ("transcripts", "transcript_segments"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation ON {table}
            USING (tenant_id = current_setting('percival.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('percival.tenant_id', true))
            """
        )


def downgrade() -> None:
    for table in ("transcript_segments", "transcripts"):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
