"""add realtime_unavailable_code to sessions

Revision ID: c2d9e7b5a4f1
Revises: b8e2f4a6c1d3
Create Date: 2026-11-23 09:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c2d9e7b5a4f1'
down_revision: Union[str, None] = 'b8e2f4a6c1d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Why (part of) a stream was not transcribed live (WP4b): the error code
    # the session fails with at the end of the stream, kept on the row so a
    # reconnect or the idle-timeout watchdog reports the same cause.
    # Nullable: older flagged rows mean realtime_unavailable.
    op.add_column(
        'sessions',
        sa.Column('realtime_unavailable_code', sa.String(length=50), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('sessions', 'realtime_unavailable_code')
