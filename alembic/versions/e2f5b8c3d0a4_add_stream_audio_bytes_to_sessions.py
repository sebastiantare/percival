"""add stream_audio_bytes to sessions

Revision ID: e2f5b8c3d0a4
Revises: d1e4a7b2c9f3
Create Date: 2026-11-23 22:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e2f5b8c3d0a4'
down_revision: Union[str, None] = 'd1e4a7b2c9f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Streamed audio accepted so far, across reconnects (WP6): the realtime
    # bridge offsets a reconnect's segment timestamps by its duration so
    # they continue instead of restarting at 0.
    op.add_column(
        'sessions',
        sa.Column('stream_audio_bytes', sa.BigInteger(), nullable=False, server_default='0'),
    )


def downgrade() -> None:
    op.drop_column('sessions', 'stream_audio_bytes')
