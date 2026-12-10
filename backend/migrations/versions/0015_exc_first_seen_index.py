"""index exception_records.first_seen_at for operations analytics

Revision ID: 0015_exc_first_seen_index
Revises: 0014_api_tokens
Create Date: 2026-12-10 11:20:00.000000

The ops noise funnel (#248) range-scans exception_records — the one millions-row
table — by ``first_seen_at >= cutoff``; without this index that is a full scan.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0015_exc_first_seen_index"
down_revision: str | None = "0014_api_tokens"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_exc_first_seen", "exception_records", ["first_seen_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_exc_first_seen", table_name="exception_records")
