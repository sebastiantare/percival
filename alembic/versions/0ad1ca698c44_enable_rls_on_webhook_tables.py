"""enable RLS on webhook tables

Revision ID: 0ad1ca698c44
Revises: 49a50ad3b16a
Create Date: 2026-07-21 01:15:52.185538

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0ad1ca698c44'
down_revision: Union[str, None] = '49a50ad3b16a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLES = ["webhook_endpoints", "webhook_deliveries"]


def upgrade() -> None:
    for table in _TABLES:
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
    for table in _TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
