"""add output_templates and template_outputs tables

Revision ID: e3a7c1f5b9d2
Revises: c2d9e7b5a4f1
Create Date: 2026-11-23 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e3a7c1f5b9d2'
down_revision: Union[str, None] = 'c2d9e7b5a4f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('output_templates',
    sa.Column('name', sa.String(length=64), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('locale', sa.String(length=10), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('json_schema', sa.JSON(), nullable=False),
    sa.Column('accept_low_confidence', sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column('content_hash', sa.String(length=64), nullable=False),
    sa.Column('warnings', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    sa.Column('field_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('bound_field_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('created_by', sa.String(length=26), nullable=True),
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('tenant_id', sa.String(length=26), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'name', 'version', name='uq_output_templates_tenant_name_version')
    )
    op.create_index(op.f('ix_output_templates_name'), 'output_templates', ['name'], unique=False)
    op.create_index(op.f('ix_output_templates_tenant_id'), 'output_templates', ['tenant_id'], unique=False)

    op.create_table('template_outputs',
    sa.Column('session_id', sa.String(length=26), nullable=False),
    sa.Column('template_id', sa.String(length=26), nullable=True),
    sa.Column('template_name', sa.String(length=64), nullable=False),
    sa.Column('template_version', sa.Integer(), nullable=False),
    sa.Column('template_builtin', sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column('extraction_id', sa.String(length=26), nullable=False),
    sa.Column('extraction_version', sa.Integer(), nullable=False),
    sa.Column('note_id', sa.String(length=26), nullable=True),
    sa.Column('note_version', sa.Integer(), nullable=True),
    sa.Column('mode', sa.String(length=20), nullable=False),
    sa.Column('job_id', sa.String(length=120), nullable=True),
    sa.Column('document', sa.JSON(), nullable=False),
    sa.Column('unmapped_fields', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    sa.Column('field_provenance', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    sa.Column('discarded_citations', sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    sa.Column('filled_field_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('unmapped_field_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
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
    sa.Column('llm_calls', sa.Integer(), nullable=False, server_default=sa.text('0')),
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('tenant_id', sa.String(length=26), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.ForeignKeyConstraint(['session_id'], ['sessions.id'], ),
    sa.ForeignKeyConstraint(['template_id'], ['output_templates.id'], ),
    sa.ForeignKeyConstraint(['extraction_id'], ['extractions.id'], ),
    sa.ForeignKeyConstraint(['note_id'], ['notes.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('session_id', 'job_id', name='uq_template_outputs_session_job')
    )
    op.create_index(op.f('ix_template_outputs_session_id'), 'template_outputs', ['session_id'], unique=False)
    op.create_index(op.f('ix_template_outputs_template_id'), 'template_outputs', ['template_id'], unique=False)
    op.create_index(op.f('ix_template_outputs_tenant_id'), 'template_outputs', ['tenant_id'], unique=False)

    # specs/output-templates: Template versioning -- templates are immutable
    # (changes create new versions) and outputs are immutable artifacts.
    # templates/service.py only ever inserts; these triggers refuse an
    # UPDATE from anywhere else. DELETE stays possible (retention/erasure);
    # the foreign key from template_outputs keeps a used version in place.
    op.execute(
        """
        CREATE FUNCTION percival_reject_template_artifact_update() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION '% rows are immutable; register a new version instead', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    for table in ("output_templates", "template_outputs"):
        op.execute(
            f"""
            CREATE TRIGGER {table}_immutable
            BEFORE UPDATE ON {table}
            FOR EACH ROW EXECUTE FUNCTION percival_reject_template_artifact_update()
            """
        )


def downgrade() -> None:
    for table in ("output_templates", "template_outputs"):
        op.execute(f"DROP TRIGGER IF EXISTS {table}_immutable ON {table}")
    op.execute("DROP FUNCTION IF EXISTS percival_reject_template_artifact_update()")
    op.drop_index(op.f('ix_template_outputs_tenant_id'), table_name='template_outputs')
    op.drop_index(op.f('ix_template_outputs_template_id'), table_name='template_outputs')
    op.drop_index(op.f('ix_template_outputs_session_id'), table_name='template_outputs')
    op.drop_table('template_outputs')
    op.drop_index(op.f('ix_output_templates_tenant_id'), table_name='output_templates')
    op.drop_index(op.f('ix_output_templates_name'), table_name='output_templates')
    op.drop_table('output_templates')
