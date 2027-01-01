import asyncio
import pathlib
import sqlite3
import sys
from typing import Any

# from logging.config import fileConfig
from alembic import context
from sqlalchemy import event, pool, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.schema import CreateTable
from sqlmodel import SQLModel

from routstr.core.db import DATABASE_URL as NODE_DATABASE_URL
from routstr.core.settings import settings

# Add the parent directory to the Python path so we can import routstr modules
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

config = context.config
if config.config_file_name is None:
    raise ValueError("config_file_name is None")

# Skip loading alembic's logging configuration to preserve our custom logging
# fileConfig(config.config_file_name)

# The SQLite import migrates databases other than the node's own (its snapshot,
# its target) and passes them in here.
DATABASE_URL = config.attributes.get("database_url", NODE_DATABASE_URL)

# configparser interpolates "%", which %-encoded passwords and socket paths contain.
config.set_main_option("sqlalchemy.url", DATABASE_URL.replace("%", "%%"))

target_metadata = SQLModel.metadata

# Every uvicorn worker and replica runs migrations on startup. PostgreSQL lets
# them race on an empty database (duplicate ``alembic_version``), so they queue
# on this transaction-scoped advisory lock; later ones then find head applied.
MIGRATION_LOCK_KEY = 0x726F757473747221


def run_migrations_offline() -> None:
    context.configure(
        url=DATABASE_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection, target_metadata=target_metadata, compare_type=True
    )

    with context.begin_transaction():
        if connection.dialect.name == "postgresql":
            connection.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
            )
        context.run_migrations()


def _make_sqlite_migrations_atomic(connectable: AsyncEngine) -> None:
    """Run each migration in one transaction, together with its mark.

    The sqlite3 driver opens a transaction only for INSERT, UPDATE and DELETE, so
    a process killed between two ALTER TABLE left half a migration behind.
    IMMEDIATE waits for a running writer instead of failing on the first write.
    """

    @event.listens_for(connectable.sync_engine, "connect")
    def leave_transactions_to_us(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.isolation_level = None

    @event.listens_for(connectable.sync_engine, "begin")
    def begin(connection: Connection) -> None:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _keep_what_exists(connectable: AsyncEngine) -> None:
    """Repeat steps that ran before: pass over what is there, create the rest."""

    @event.listens_for(connectable.sync_engine, "do_execute")
    def execute(cursor: Any, statement: str, parameters: Any, context: Any) -> bool:
        try:
            cursor.execute(statement, parameters)
        except sqlite3.OperationalError as e:
            exists = "duplicate column name" in str(e) or "already exists" in str(e)
            # A leftover copy of a table is not the table; see run_migrations().
            if not exists or "_alembic_tmp_" in str(e):
                raise
            ddl = context.compiled.statement if context.compiled else None
            if isinstance(ddl, CreateTable):
                table = ddl.element.name
                cursor.execute("SELECT name FROM pragma_table_info(?)", (table,))
                present = {row[0] for row in cursor.fetchall()}
                if missing := {column.name for column in ddl.element.columns} - present:
                    raise RuntimeError(
                        f"Table {table} exists without {', '.join(sorted(missing))}"
                    ) from e
        return True


async def run_migrations_online() -> None:
    sqlite = make_url(DATABASE_URL).get_backend_name() == "sqlite"
    connectable = create_async_engine(
        DATABASE_URL,
        poolclass=pool.NullPool,
        connect_args={"timeout": settings.database_busy_timeout} if sqlite else {},
    )
    if sqlite:
        _make_sqlite_migrations_atomic(connectable)
        if config.attributes.get("keep_existing"):
            _keep_what_exists(connectable)

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    # Check if we're already in an event loop (e.g., being called from FastAPI)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # No event loop running, we can use asyncio.run directly
        asyncio.run(run_migrations_online())
    else:
        # If we're in an existing loop, create a new thread to run migrations
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor() as executor:
            future = executor.submit(asyncio.run, run_migrations_online())
            future.result()
