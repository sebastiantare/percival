"""add timing_source to transcripts

Revision ID: f781b66c7aa1
Revises: c5cb9d0b32b1
Create Date: 2026-11-22 23:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f781b66c7aa1'
down_revision: Union[str, None] = 'c5cb9d0b32b1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Where segment start/end came from: provider | audio_clock | estimated.
    # NOT NULL on a table with rows needs a server_default.
    op.add_column(
        'transcripts',
        sa.Column(
            'timing_source',
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'provider'"),
        ),
    )
    # Transcripts written by the realtime bridge before this column existed
    # were timed by our own audio clock, not by the provider. transcripts has
    # FORCE ROW LEVEL SECURITY (325b7e606848) and no tenant GUC is set here,
    # so the UPDATE would silently match nothing; the migrating role owns the
    # table, and owners bypass RLS only without FORCE -- lift it for this one
    # statement (same transaction, so it cannot stay lifted on failure).
    op.execute("ALTER TABLE transcripts NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "UPDATE transcripts SET timing_source = 'audio_clock' "
        "WHERE provider = 'openai-realtime'"
    )
    op.execute("ALTER TABLE transcripts FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_column('transcripts', 'timing_source')
