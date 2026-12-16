"""make audit_events append-only (reject UPDATE, DELETE, TRUNCATE)

Revision ID: f3a6c9d4e1b5
Revises: e2f5b8c3d0a4
Create Date: 2026-11-23 22:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f3a6c9d4e1b5'
down_revision: Union[str, None] = 'e2f5b8c3d0a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # specs/compliance-security: Immutable audit log. compliance/audit.py
    # only ever inserts; these triggers refuse a change from anywhere else,
    # in the style of the extractions/notes/templates immutability triggers.
    # TRUNCATE is refused too: it skips row triggers (and RLS) and would
    # empty every tenant's log at once. A future retention job (spec: keep
    # >= 5 years, then delete) will need its own explicit path.
    op.execute(
        """
        CREATE FUNCTION percival_reject_audit_event_change() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events is append-only; % is not allowed', TG_OP
                USING ERRCODE = 'restrict_violation';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_append_only
        BEFORE UPDATE OR DELETE ON audit_events
        FOR EACH ROW EXECUTE FUNCTION percival_reject_audit_event_change()
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_no_truncate
        BEFORE TRUNCATE ON audit_events
        FOR EACH STATEMENT EXECUTE FUNCTION percival_reject_audit_event_change()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS audit_events_no_truncate ON audit_events")
    op.execute("DROP TRIGGER IF EXISTS audit_events_append_only ON audit_events")
    op.execute("DROP FUNCTION IF EXISTS percival_reject_audit_event_change()")
