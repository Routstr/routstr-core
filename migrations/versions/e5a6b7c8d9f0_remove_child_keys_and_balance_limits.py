"""Remove child keys and balance limits.

Removes the child-key feature (parent_key_hash) and the balance-limit
machinery (balance_limit, balance_limit_reset, balance_limit_reset_date)
from api_keys, plus the balance_limit/balance_limit_reset pass-through on
lightning_invoices.

Data preservation: before dropping the columns, every child key is
converted into a standalone key by clearing parent_key_hash. Child keys
never hold their own balance (they always spent from their parent), so no
funds are lost: the parent keeps its full balance, and the former child
rows are preserved with their total_spent/total_requests history intact.
"""

import sqlalchemy as sa
from alembic import op

revision = "e5a6b7c8d9f0"
down_revision = "b4f7a1c9d2e3"
branch_labels = None
depends_on = None


def _drop_present_columns(table: str, names: list[str]) -> None:
    # Some or all are gone if an older version was started after this had run.
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
    with op.batch_alter_table(table) as batch_op:
        for name in names:
            if name in columns:
                batch_op.drop_column(name)


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("api_keys")}
    if "parent_key_hash" in columns:
        # Convert child keys into standalone keys before dropping the link.
        # Their balance is always 0 (they spent from the parent), so this
        # cannot strand any funds.
        op.execute("UPDATE api_keys SET parent_key_hash = NULL")
        op.drop_index("ix_api_keys_parent_key_hash", table_name="api_keys")

    _drop_present_columns(
        "api_keys",
        [
            "parent_key_hash",
            "balance_limit",
            "balance_limit_reset",
            "balance_limit_reset_date",
        ],
    )
    _drop_present_columns(
        "lightning_invoices", ["balance_limit", "balance_limit_reset"]
    )


def downgrade() -> None:
    with op.batch_alter_table("lightning_invoices") as batch_op:
        batch_op.add_column(sa.Column("balance_limit", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("balance_limit_reset", sa.String(), nullable=True)
        )

    with op.batch_alter_table("api_keys") as batch_op:
        batch_op.add_column(
            sa.Column("balance_limit_reset_date", sa.Integer(), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "balance_limit_reset",
                sa.String(),
                nullable=True,
            )
        )
        batch_op.add_column(sa.Column("balance_limit", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "parent_key_hash",
                sa.String(),
                nullable=True,
            )
        )
        batch_op.create_foreign_key(
            "fk_api_keys_parent_key_hash",
            "api_keys",
            ["parent_key_hash"],
            ["hashed_key"],
        )
        batch_op.create_index(
            "ix_api_keys_parent_key_hash", ["parent_key_hash"], unique=False
        )
