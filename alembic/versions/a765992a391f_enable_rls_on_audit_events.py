"""enable RLS on audit_events

Revision ID: a765992a391f
Revises: f1629c00a04c
Create Date: 2026-07-21 01:10:12.269278

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a765992a391f'
down_revision: Union[str, None] = 'f1629c00a04c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE audit_events ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_events FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY tenant_isolation ON audit_events
        USING (tenant_id = current_setting('percival.tenant_id', true))
        WITH CHECK (tenant_id = current_setting('percival.tenant_id', true))
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON audit_events")
    op.execute("ALTER TABLE audit_events NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_events DISABLE ROW LEVEL SECURITY")
