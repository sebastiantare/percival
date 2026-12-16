"""add notes, note_versions and note_addenda tables

Revision ID: c4f7a2e9d1b5
Revises: d8a4f0b6c2e1
Create Date: 2026-11-23 04:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c4f7a2e9d1b5'
down_revision: Union[str, None] = 'd8a4f0b6c2e1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('notes',
    sa.Column('session_id', sa.String(length=26), nullable=False),
    sa.Column('extraction_id', sa.String(length=26), nullable=False),
    sa.Column('extraction_version', sa.Integer(), nullable=False),
    sa.Column('lens', sa.String(length=50), nullable=False),
    sa.Column('lens_version', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False, server_default=sa.text("'draft'")),
    sa.Column('title', sa.String(length=300), nullable=False),
    sa.Column('current_version', sa.Integer(), nullable=False, server_default=sa.text('1')),
    sa.Column('needs_review_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('trigger', sa.String(length=20), nullable=False),
    sa.Column('job_id', sa.String(length=120), nullable=True),
    sa.Column('signed_by', sa.String(length=200), nullable=True),
    sa.Column('signed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('signed_version', sa.Integer(), nullable=True),
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('tenant_id', sa.String(length=26), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.ForeignKeyConstraint(['session_id'], ['sessions.id'], ),
    sa.ForeignKeyConstraint(['extraction_id'], ['extractions.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('session_id', 'job_id', name='uq_notes_session_job')
    )
    op.create_index(op.f('ix_notes_session_id'), 'notes', ['session_id'], unique=False)
    op.create_index(op.f('ix_notes_tenant_id'), 'notes', ['tenant_id'], unique=False)

    op.create_table('note_versions',
    sa.Column('note_id', sa.String(length=26), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('sections', sa.JSON(), nullable=False),
    sa.Column('author_type', sa.String(length=20), nullable=False),
    sa.Column('author_ref', sa.String(length=200), nullable=True),
    sa.Column('change_kind', sa.String(length=20), nullable=False),
    sa.Column('section_key', sa.String(length=50), nullable=True),
    sa.Column('discarded_citations', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    sa.Column('uncited_facts', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    sa.Column('needs_review_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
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
    sa.ForeignKeyConstraint(['note_id'], ['notes.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('note_id', 'version', name='uq_note_versions_note_version')
    )
    op.create_index(op.f('ix_note_versions_note_id'), 'note_versions', ['note_id'], unique=False)
    op.create_index(op.f('ix_note_versions_tenant_id'), 'note_versions', ['tenant_id'], unique=False)

    op.create_table('note_addenda',
    sa.Column('note_id', sa.String(length=26), nullable=False),
    sa.Column('sequence', sa.Integer(), nullable=False),
    sa.Column('content', sa.Text(), nullable=False),
    sa.Column('author_ref', sa.String(length=200), nullable=False),
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('tenant_id', sa.String(length=26), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.ForeignKeyConstraint(['note_id'], ['notes.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('note_id', 'sequence', name='uq_note_addenda_note_sequence')
    )
    op.create_index(op.f('ix_note_addenda_note_id'), 'note_addenda', ['note_id'], unique=False)
    op.create_index(op.f('ix_note_addenda_tenant_id'), 'note_addenda', ['tenant_id'], unique=False)

    # specs/note-generation: Sign-off state machine -- a signed note is
    # immutable. notes/service.py refuses changes to a signed note; these
    # triggers refuse them from anywhere else. DELETE stays possible for
    # retention/erasure.
    op.execute(
        """
        CREATE FUNCTION percival_reject_signed_note_update() RETURNS trigger AS $$
        BEGIN
            IF OLD.status = 'signed' THEN
                RAISE EXCEPTION 'notes row % is signed and immutable; add an addendum instead', OLD.id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER notes_frozen_when_signed
        BEFORE UPDATE ON notes
        FOR EACH ROW EXECUTE FUNCTION percival_reject_signed_note_update()
        """
    )
    # Note versions and addenda are immutable once written.
    op.execute(
        """
        CREATE FUNCTION percival_reject_note_artifact_update() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION '% rows are immutable; create a new version instead', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    for table in ("note_versions", "note_addenda"):
        op.execute(
            f"""
            CREATE TRIGGER {table}_immutable
            BEFORE UPDATE ON {table}
            FOR EACH ROW EXECUTE FUNCTION percival_reject_note_artifact_update()
            """
        )
    # No new version of a signed note (corrections are addenda).
    op.execute(
        """
        CREATE FUNCTION percival_reject_version_of_signed_note() RETURNS trigger AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM notes WHERE id = NEW.note_id AND status = 'signed') THEN
                RAISE EXCEPTION 'note % is signed; add an addendum instead', NEW.note_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER note_versions_not_after_signing
        BEFORE INSERT ON note_versions
        FOR EACH ROW EXECUTE FUNCTION percival_reject_version_of_signed_note()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS note_versions_not_after_signing ON note_versions")
    op.execute("DROP FUNCTION IF EXISTS percival_reject_version_of_signed_note()")
    for table in ("note_versions", "note_addenda"):
        op.execute(f"DROP TRIGGER IF EXISTS {table}_immutable ON {table}")
    op.execute("DROP FUNCTION IF EXISTS percival_reject_note_artifact_update()")
    op.execute("DROP TRIGGER IF EXISTS notes_frozen_when_signed ON notes")
    op.execute("DROP FUNCTION IF EXISTS percival_reject_signed_note_update()")
    op.drop_index(op.f('ix_note_addenda_tenant_id'), table_name='note_addenda')
    op.drop_index(op.f('ix_note_addenda_note_id'), table_name='note_addenda')
    op.drop_table('note_addenda')
    op.drop_index(op.f('ix_note_versions_tenant_id'), table_name='note_versions')
    op.drop_index(op.f('ix_note_versions_note_id'), table_name='note_versions')
    op.drop_table('note_versions')
    op.drop_index(op.f('ix_notes_tenant_id'), table_name='notes')
    op.drop_index(op.f('ix_notes_session_id'), table_name='notes')
    op.drop_table('notes')
