"""profile-time PII classification suggestions (#245)

Revision ID: 0016_pii_suggestions
Revises: 0015_api_read_indexes
Create Date: 2026-12-10 00:00:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0016_pii_suggestions"
down_revision: str | None = "0015_api_read_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # server_default backfills existing knowledge rows with "no suggestions yet".
    op.add_column(
        "table_knowledge",
        sa.Column("pii_suggestions", sa.JSON(), nullable=False, server_default="[]"),
    )


def downgrade() -> None:
    with op.batch_alter_table("table_knowledge") as batch:
        batch.drop_column("pii_suggestions")
