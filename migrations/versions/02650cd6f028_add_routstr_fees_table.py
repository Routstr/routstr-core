"""add routstr_fees table

Revision ID: 02650cd6f028
Revises: c3d4e5f6a7b8
Create Date: 2026-04-24 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "02650cd6f028"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "routstr_fees",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("accumulated_msats", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_paid_msats", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_paid_at", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    # Seed with a single row; it is there if an older version was started after this ran
    op.execute(
        "INSERT INTO routstr_fees (id, accumulated_msats, total_paid_msats)"
        " SELECT 1, 0, 0 WHERE NOT EXISTS (SELECT 1 FROM routstr_fees WHERE id = 1)"
    )


def downgrade() -> None:
    op.drop_table("routstr_fees")
