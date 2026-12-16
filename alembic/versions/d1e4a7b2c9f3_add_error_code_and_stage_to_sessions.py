"""add error_code and error_stage to sessions

Revision ID: d1e4a7b2c9f3
Revises: f5c9e3b7d1a4
Create Date: 2026-11-23 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd1e4a7b2c9f3'
down_revision: Union[str, None] = 'f5c9e3b7d1a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Why a `failed` session failed (WP6): the code and pipeline stage that
    # transcripts/finalize.py::fail_session records, returned by
    # GET /v1/sessions/{id}. Nullable: null on every other status. Existing
    # failed rows are not backfilled (sessions has FORCE ROW LEVEL SECURITY,
    # so a migration UPDATE without a tenant GUC would match nothing); the
    # API falls back to realtime_unavailable_code for them
    # (Session.failure_reason).
    op.add_column('sessions', sa.Column('error_code', sa.String(length=50), nullable=True))
    op.add_column('sessions', sa.Column('error_stage', sa.String(length=30), nullable=True))


def downgrade() -> None:
    op.drop_column('sessions', 'error_stage')
    op.drop_column('sessions', 'error_code')
