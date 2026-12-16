"""add realtime_unavailable to sessions

Revision ID: a3f1d7c9e2b4
Revises: e9b3d6a1f4c8
Create Date: 2026-11-23 06:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a3f1d7c9e2b4'
down_revision: Union[str, None] = 'e9b3d6a1f4c8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Live transcription was lost for part of a streamed session (WP4a):
    # the session ends failed rather than completed. NOT NULL on a table
    # with rows needs a server_default.
    op.add_column(
        'sessions',
        sa.Column(
            'realtime_unavailable',
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column('sessions', 'realtime_unavailable')
