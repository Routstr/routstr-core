"""add refund mint outputs to the swap journal

Revision ID: f5a6b7c8d9e0
Revises: e4f5a6b7c8d9
Create Date: 2026-12-23 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "f5a6b7c8d9e0"
down_revision = "e4f5a6b7c8d9"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("cashu_swaps")
    return any(column["name"] == "mint_outputs" for column in columns)


def upgrade() -> None:
    if not _has_column():
        with op.batch_alter_table("cashu_swaps") as batch_op:
            batch_op.add_column(sa.Column("mint_outputs", sa.Text(), nullable=True))


def downgrade() -> None:
    if _has_column():
        unfinished = op.get_bind().scalar(
            sa.text(
                "SELECT COUNT(*) FROM cashu_swaps WHERE direction = 'out' "
                "AND status IN ('melting', 'ambiguous', 'melted') "
                "AND mint_outputs IS NOT NULL"
            )
        )
        if unfinished:
            raise RuntimeError(
                f"{unfinished} paid refund(s) can only be finished with "
                "cashu_swaps.mint_outputs; let them settle before downgrading"
            )
        with op.batch_alter_table("cashu_swaps") as batch_op:
            batch_op.drop_column("mint_outputs")
