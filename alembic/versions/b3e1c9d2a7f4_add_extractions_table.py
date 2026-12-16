"""add extractions table

Revision ID: b3e1c9d2a7f4
Revises: f781b66c7aa1
Create Date: 2026-11-23 01:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b3e1c9d2a7f4'
down_revision: Union[str, None] = 'f781b66c7aa1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('extractions',
    sa.Column('session_id', sa.String(length=26), nullable=False),
    sa.Column('transcript_id', sa.String(length=26), nullable=True),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('trigger', sa.String(length=20), nullable=False),
    sa.Column('job_id', sa.String(length=120), nullable=True),
    sa.Column('payload', sa.JSON(), nullable=True),
    sa.Column('fact_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('needs_review_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('overall_confidence', sa.Float(), nullable=True),
    sa.Column('dropped_facts', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    sa.Column('error_code', sa.String(length=100), nullable=True),
    sa.Column('provider', sa.String(length=50), nullable=True),
    sa.Column('model', sa.String(length=100), nullable=True),
    sa.Column('requested_model', sa.String(length=100), nullable=True),
    sa.Column('profile_key', sa.String(length=100), nullable=True),
    sa.Column('prompt_name', sa.String(length=100), nullable=True),
    sa.Column('prompt_version', sa.Integer(), nullable=True),
    sa.Column('input_tokens', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('output_tokens', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('cache_read_input_tokens', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('cache_creation_input_tokens', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('cost_usd', sa.Float(), nullable=True),
    sa.Column('latency_seconds', sa.Float(), nullable=True),
    sa.Column('llm_attempts', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('tenant_id', sa.String(length=26), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.ForeignKeyConstraint(['session_id'], ['sessions.id'], ),
    sa.ForeignKeyConstraint(['transcript_id'], ['transcripts.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('session_id', 'version', name='uq_extractions_session_version'),
    sa.UniqueConstraint('session_id', 'job_id', name='uq_extractions_session_job')
    )
    op.create_index(op.f('ix_extractions_session_id'), 'extractions', ['session_id'], unique=False)
    op.create_index(op.f('ix_extractions_tenant_id'), 'extractions', ['tenant_id'], unique=False)

    # Extraction versions are immutable (specs/clinical-extraction:
    # Regenerable extraction): extraction/service.py only ever inserts, and
    # this trigger rejects an UPDATE from anywhere else. DELETE stays
    # possible for retention/erasure.
    op.execute(
        """
        CREATE FUNCTION percival_reject_extraction_update() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'extractions rows are immutable; create a new version instead'
                USING ERRCODE = 'restrict_violation';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER extractions_immutable
        BEFORE UPDATE ON extractions
        FOR EACH ROW EXECUTE FUNCTION percival_reject_extraction_update()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS extractions_immutable ON extractions")
    op.execute("DROP FUNCTION IF EXISTS percival_reject_extraction_update()")
    op.drop_index(op.f('ix_extractions_tenant_id'), table_name='extractions')
    op.drop_index(op.f('ix_extractions_session_id'), table_name='extractions')
    op.drop_table('extractions')
