"""enable RLS on extractions

Revision ID: d8a4f0b6c2e1
Revises: b3e1c9d2a7f4
Create Date: 2026-11-23 01:31:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd8a4f0b6c2e1'
down_revision: Union[str, None] = 'b3e1c9d2a7f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for table in ("extractions",):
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
    for table in ("extractions",):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
