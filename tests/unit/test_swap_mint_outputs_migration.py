import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def _migration() -> ModuleType:
    path = next(Path("migrations/versions").glob("f5a6b7c8d9e0_*.py"))
    spec = importlib.util.spec_from_file_location("swap_mint_outputs", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_column_is_added_and_kept_while_a_refund_needs_it() -> None:
    migration = _migration()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            sa.text("CREATE TABLE cashu_swaps (id TEXT, direction TEXT, status TEXT)")
        )
        connection.execute(
            sa.text("INSERT INTO cashu_swaps VALUES ('a', 'out', 'melted')")
        )

        def columns() -> set[str]:
            inspector = sa.inspect(connection)
            return {c["name"] for c in inspector.get_columns("cashu_swaps")}

        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
            assert "mint_outputs" in columns()
            connection.execute(sa.text("UPDATE cashu_swaps SET mint_outputs = '{}'"))
            with pytest.raises(RuntimeError, match="1 paid refund"):
                migration.downgrade()
            assert "mint_outputs" in columns()
            connection.execute(sa.text("UPDATE cashu_swaps SET mint_outputs = NULL"))
            migration.downgrade()
            assert "mint_outputs" not in columns()
