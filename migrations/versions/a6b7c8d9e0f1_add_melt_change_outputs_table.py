"""add melt change outputs table

Revision ID: a6b7c8d9e0f1
Revises: f5a6b7c8d9e0
Create Date: 2026-12-19 00:00:00.000000

A melt sends blank outputs for its NUT-08 change. When the payment settles
after the melt call is gone, only the keyset and counter range of those outputs
can rebuild the change, so they are recorded before the melt is dispatched.
"""

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision = "a6b7c8d9e0f1"
down_revision = "f5a6b7c8d9e0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # An older node re-stamps an unknown head on SQLite and keeps the table.
    if sa.inspect(op.get_bind()).has_table("melt_change_outputs"):
        return
    op.create_table(
        "melt_change_outputs",
        sa.Column("mint_url", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("quote_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("unit", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("keyset_id", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("counter", sa.BigInteger(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("paid_seen_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("mint_url", "quote_id"),
    )


def downgrade() -> None:
    op.drop_table("melt_change_outputs")
