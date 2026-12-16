"""add consent_required to tenants

Revision ID: a4b7d0e5f2c6
Revises: f3a6c9d4e1b5
Create Date: 2026-11-23 22:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a4b7d0e5f2c6'
down_revision: Union[str, None] = 'f3a6c9d4e1b5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # specs/compliance-security: Patient-consent tracking (task 6.1). When
    # true, audio is refused for sessions without a consent attestation.
    # Default false: every existing tenant keeps today's behaviour. tenants
    # is not tenant-scoped (no RLS), so no policy is needed.
    op.add_column(
        'tenants',
        sa.Column('consent_required', sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column('tenants', 'consent_required')
