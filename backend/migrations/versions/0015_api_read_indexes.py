"""indexes for analyst read paths (perf pass 1)

Revision ID: 0015_api_read_indexes
Revises: 0014_api_tokens
Create Date: 2026-12-10 11:15:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0015_api_read_indexes"
down_revision: str | None = "0014_api_tokens"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Pure additive indexes: no data change, safe to roll back. Measured with
    # backend/scripts/perf_api.py (150k exception records / 40k runs).
    op.create_index("ix_exc_status_dataset", "exception_records", ["status", "dataset_id"])
    op.create_index("ix_exc_first_seen", "exception_records", ["first_seen_at"])
    op.create_index("ix_exc_status_marked", "exception_records", ["status", "marked_at"])
    op.create_index("ix_runs_started", "check_runs", ["started_at"])


def downgrade() -> None:
    op.drop_index("ix_runs_started", table_name="check_runs")
    op.drop_index("ix_exc_status_marked", table_name="exception_records")
    op.drop_index("ix_exc_first_seen", table_name="exception_records")
    op.drop_index("ix_exc_status_dataset", table_name="exception_records")
