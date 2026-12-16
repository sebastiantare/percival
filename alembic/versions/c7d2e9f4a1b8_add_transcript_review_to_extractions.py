"""add transcript_review to extractions

Revision ID: c7d2e9f4a1b8
Revises: a4b7d0e5f2c6
Create Date: 2026-11-26 22:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c7d2e9f4a1b8'
down_revision: Union[str, None] = 'a4b7d0e5f2c6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The transcript passages a professional should confirm, found by the
    # llm.classifier model alongside the extraction and stored with the
    # version (extraction/transcript_review.py). Nullable: null when no
    # review was attempted and on every existing row (extractions are
    # immutable, so nothing is backfilled).
    op.add_column('extractions', sa.Column('transcript_review', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('extractions', 'transcript_review')
