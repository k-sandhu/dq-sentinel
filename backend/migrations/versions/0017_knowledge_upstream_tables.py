"""owner-declared upstream tables on table knowledge (#32)

Revision ID: 0017_knowledge_upstream_tables
Revises: 0016_pii_suggestions
Create Date: 2026-12-10 00:00:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0017_knowledge_upstream_tables"
down_revision: str | None = "0016_pii_suggestions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Nullable: existing rows read as "no declared upstreams" (the ORM defaults new
    # rows to []), and the RCA context treats NULL the same as an empty list.
    op.add_column("table_knowledge", sa.Column("upstream_tables", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("table_knowledge") as batch:
        batch.drop_column("upstream_tables")
