"""Noise controls (#61): exception snooze expiry + dataset maintenance windows."""

import sqlalchemy as sa
from alembic import op

revision = "0018_noise_controls"
down_revision = "0017_knowledge_upstream_tables"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("exception_records") as batch:
        batch.add_column(sa.Column("snoozed_until", sa.DateTime(), nullable=True))
    with op.batch_alter_table("table_knowledge") as batch:
        batch.add_column(sa.Column("maintenance_windows", sa.JSON(), nullable=True))


def downgrade():
    with op.batch_alter_table("table_knowledge") as batch:
        batch.drop_column("maintenance_windows")
    with op.batch_alter_table("exception_records") as batch:
        batch.drop_column("snoozed_until")
