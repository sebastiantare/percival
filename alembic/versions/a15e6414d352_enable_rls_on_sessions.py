"""enable RLS on sessions

Revision ID: a15e6414d352
Revises: e711c4fb54ae
Create Date: 2026-07-21 01:23:51.730709

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a15e6414d352'
down_revision: Union[str, None] = 'e711c4fb54ae'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE sessions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE sessions FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY tenant_isolation ON sessions
        USING (tenant_id = current_setting('percival.tenant_id', true))
        WITH CHECK (tenant_id = current_setting('percival.tenant_id', true))
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON sessions")
    op.execute("ALTER TABLE sessions NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE sessions DISABLE ROW LEVEL SECURITY")
