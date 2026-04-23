"""Initial schema — failures and workflow_runs tables.

Revision ID: 001
Revises:
Create Date: 2025-01-01 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS failures (
            id          TEXT PRIMARY KEY,
            envelope    JSONB        NOT NULL,
            fingerprint TEXT         NOT NULL DEFAULT '',
            status      TEXT         NOT NULL DEFAULT 'queued',
            created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
            workflow_run_id TEXT
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS failures_status_created_at_idx
            ON failures (status, created_at ASC)
        """
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS workflow_runs (
            id           TEXT PRIMARY KEY,
            failure_id   TEXT         NOT NULL REFERENCES failures(id),
            stage        TEXT         NOT NULL DEFAULT 'unknown',
            test_case    JSONB,
            diagnosis    JSONB,
            fix_proposal JSONB,
            created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
            completed_at TIMESTAMPTZ
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS workflow_runs_failure_id_idx
            ON workflow_runs (failure_id)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS workflow_runs")
    op.execute("DROP TABLE IF EXISTS failures")
