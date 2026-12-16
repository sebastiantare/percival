"""add asr profile and price to transcripts

Revision ID: b8e2f4a6c1d3
Revises: a3f1d7c9e2b4
Create Date: 2026-11-23 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8e2f4a6c1d3'
down_revision: Union[str, None] = 'a3f1d7c9e2b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Usage metering (WP4b): the catalog profile that transcribed the audio
    # and its list price per minute at that moment, so a transcript can be
    # priced later without guessing from provider/model names. Nullable, no
    # backfill: older rows are reported as unpriced.
    op.add_column(
        'transcripts', sa.Column('profile_key', sa.String(length=100), nullable=True)
    )
    op.add_column(
        'transcripts', sa.Column('price_per_minute_usd', sa.Float(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column('transcripts', 'price_per_minute_usd')
    op.drop_column('transcripts', 'profile_key')
