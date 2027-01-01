"""Update, roll back, update again on SQLite: every migration that has not run
yet is applied, and a rollback leaves the mark of the newer version alone. A
crash or a second process starting at the same moment does not change that. A
database that cannot be completed refuses to start with its rows untouched."""

import asyncio
import errno
import fcntl
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from alembic.config import main as alembic
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from routstr.core import db
from routstr.core.settings import settings

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _in_the_project(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)


def _use(database: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "DATABASE_URL", f"sqlite+aiosqlite:///{database}")


def _read(database: Path, query: str) -> list[tuple]:
    with sqlite3.connect(database) as connection:
        return connection.execute(query).fetchall()


def _schema(database: Path) -> list[tuple]:
    return _read(
        database,
        "SELECT t.name, c.name, c.type FROM sqlite_master t"
        " JOIN pragma_table_info(t.name) c"
        " UNION SELECT tbl_name, name, type FROM sqlite_master WHERE type = 'index'"
        " ORDER BY 1, 2",
    )


def _start_process(database: Path, code: str) -> subprocess.Popen[bytes]:
    environment = {
        **os.environ,
        "DATABASE_URL": f"sqlite+aiosqlite:///{database}",
        "PYTHONPATH": str(ROOT),
    }
    return subprocess.Popen([sys.executable, "-c", code], env=environment)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("b4f7a1c9d2e3", "e5a6b7c8d9f0"),  # v0.4.5 and v0.4.7
        ("e5a6b7c8d9f0", "424bb59871d4"),  # v0.4.7 and v0.5.0
        ("424bb59871d4", "98cf337f18f4"),  # v0.5.0 and v0.5.1
    ],
)
def test_update_after_a_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str
) -> None:
    rolled_back, straight = tmp_path / "rolled_back.db", tmp_path / "straight.db"
    _use(rolled_back, monkeypatch)
    alembic(["upgrade", new])
    alembic(["stamp", old])  # what these releases do on a rollback
    db.run_migrations()

    _use(straight, monkeypatch)
    db.run_migrations()

    assert _schema(rolled_back) == _schema(straight)


def test_a_rollback_keeps_the_mark_of_the_newer_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    db.run_migrations()
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE alembic_version SET version_num = 'f00dfeed0001'")

    db.run_migrations()

    marks = _read(database, "SELECT version_num FROM alembic_version")
    assert marks == [("f00dfeed0001",)]


def test_a_database_without_a_mark_keeps_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    db.run_migrations()
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO upstream_providers"
            " (provider_type, base_url, api_key, enabled, provider_fee, provider_settings)"
            " VALUES ('custom', 'https://ai.example', 'key', 1, 1.01, '{}')"
        )
        connection.execute("DELETE FROM alembic_version")

    db.run_migrations()

    settings = _read(database, "SELECT provider_settings FROM upstream_providers")
    assert settings == [("{}",)]


@pytest.mark.parametrize(
    "last_statement",
    [
        "ALTER TABLE reservation_releases ADD COLUMN started_at",
        "CREATE TABLE cashu_swaps",
        "ALTER TABLE lightning_invoices ADD COLUMN mint_keyset_id",
    ],
)
def test_a_crash_inside_a_migration_loses_no_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last_statement: str
) -> None:
    crashed, straight = tmp_path / "crashed.db", tmp_path / "straight.db"
    _use(crashed, monkeypatch)
    alembic(["upgrade", "e5a6b7c8d9f0"])
    process = _start_process(
        crashed,
        f"""
import os
from sqlalchemy import event
from sqlalchemy.engine import Engine
from routstr.core import db

@event.listens_for(Engine, "after_cursor_execute")
def crash(conn, cursor, statement, *_):
    if statement.strip().startswith({last_statement!r}):
        os._exit(77)

db.run_migrations()
""",
    )
    assert process.wait(timeout=120) == 77

    db.run_migrations()

    _use(straight, monkeypatch)
    db.run_migrations()
    assert _schema(crashed) == _schema(straight)


def test_processes_starting_at_once_all_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared, straight = tmp_path / "shared.db", tmp_path / "straight.db"
    _use(shared, monkeypatch)
    alembic(["upgrade", "e5a6b7c8d9f0"])
    go = tmp_path / "go"
    processes = [
        _start_process(
            shared,
            f"""
import pathlib, time
from routstr.core import db

pathlib.Path({str(tmp_path / f"ready{number}")!r}).touch()
while not pathlib.Path({str(go)!r}).exists():
    time.sleep(0.001)
db.run_migrations()
""",
        )
        for number in range(4)
    ]
    try:
        deadline = time.monotonic() + 120
        while len(list(tmp_path.glob("ready*"))) < len(processes):
            assert time.monotonic() < deadline, "the processes did not get ready"
            time.sleep(0.01)
        go.touch()
        assert [process.wait(timeout=120) for process in processes] == [0] * 4
    finally:
        for process in processes:
            process.kill()
            process.wait()

    _use(straight, monkeypatch)
    db.run_migrations()
    assert _schema(shared) == _schema(straight)


def _write(database: Path, *statements: str) -> None:
    with sqlite3.connect(database) as connection:
        for statement in statements:
            connection.execute(statement)


def _mark(database: Path) -> list[tuple]:
    return _read(database, "SELECT version_num FROM alembic_version")


def _straight_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    straight = tmp_path / "straight.db"
    _use(straight, monkeypatch)
    db.run_migrations()
    return _schema(straight)


ADD_KEY = (
    "INSERT INTO api_keys"
    " (hashed_key, balance, reserved_balance, total_spent, total_requests)"
    " VALUES ('key', 5000, 0, 0, 0)"
)
ADD_PROVIDER = (
    "INSERT INTO upstream_providers"
    " (provider_type, base_url, api_key, enabled, provider_fee)"
    " VALUES ('custom', 'https://ai.example', 'key', 1, 1.01)"
)


def test_an_empty_leftover_copy_does_not_hide_pending_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    complete = _straight_schema(tmp_path, monkeypatch)
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", "b9667ffc5701"])
    _write(database, ADD_KEY, "CREATE TABLE _alembic_tmp_api_keys (x)")

    db.run_migrations()

    assert _schema(database) == complete
    assert _read(database, "SELECT balance FROM api_keys") == [(5000,)]


@pytest.mark.parametrize("revision", ["b9667ffc5701", "head"])
def test_the_only_copy_of_the_balances_is_never_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revision: str
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", revision])
    _write(database, ADD_KEY, "ALTER TABLE api_keys RENAME TO _alembic_tmp_api_keys")
    mark = _mark(database)

    with pytest.raises(RuntimeError, match="may be the only copy.*Back up"):
        db.run_migrations()

    assert _read(database, "SELECT balance FROM _alembic_tmp_api_keys") == [(5000,)]
    assert _mark(database) == mark


def test_a_leftover_copy_with_rows_stops_the_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", "b9667ffc5701"])
    _write(
        database,
        ADD_KEY,
        "CREATE TABLE _alembic_tmp_api_keys AS SELECT * FROM api_keys",
    )

    with pytest.raises(
        RuntimeError, match="_alembic_tmp_api_keys already exists.*Back up"
    ):
        db.run_migrations()

    assert _read(database, "SELECT balance FROM _alembic_tmp_api_keys") == [(5000,)]
    assert _mark(database) == [("b9667ffc5701",)]


@pytest.mark.parametrize(
    ("revision", "applied"),
    [
        (
            "042f6b77d69d",  # v0.1.2
            "CREATE TABLE settings (id INTEGER NOT NULL PRIMARY KEY,"
            " data TEXT NOT NULL, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)",
        ),
        ("lightning_invoices", "ALTER TABLE models ADD COLUMN canonical_slug VARCHAR"),
    ],
)
def test_an_interrupted_early_step_is_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revision: str, applied: str
) -> None:
    complete = _straight_schema(tmp_path, monkeypatch)
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", revision])
    _write(database, ADD_KEY, applied)

    db.run_migrations()

    assert _schema(database) == complete
    assert _read(database, "SELECT balance FROM api_keys") == [(5000,)]


@pytest.mark.parametrize(
    ("revision", "leftover", "error"),
    [
        (
            "a1a1a1a1a1a1",
            "CREATE TABLE lightning_invoices (id)",
            "lightning_invoices exists without",
        ),
        (
            "lightning_invoices",
            "ALTER TABLE models ADD COLUMN canonical_slug VARCHAR;"
            "ALTER TABLE models ADD COLUMN image_pricing VARCHAR",
            "missing, such as",
        ),
        (
            "042f6b77d69d",
            "CREATE TABLE settings (id); CREATE TABLE lightning_invoices (id)",
            "settings already exists",
        ),
    ],
)
def test_an_early_database_that_cannot_be_completed_refuses_to_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revision: str,
    leftover: str,
    error: str,
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", revision])
    _write(database, ADD_KEY, *leftover.split(";"))

    with pytest.raises(RuntimeError, match=f"{error}.*Back up"):
        db.run_migrations()

    assert _mark(database) == [(revision,)]
    assert _read(database, "SELECT balance FROM api_keys") == [(5000,)]


@pytest.mark.parametrize(
    ("before", "step", "index"),
    [
        ("a3f1b6c204de", "3a0fbd387f10", "ux_refunds_open_per_key"),
        ("a3f1b6c204de", "424bb59871d4", "ix_cashu_swaps_token_hash"),
    ],
)
def test_a_table_without_its_indexes_gets_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str, step: str, index: str
) -> None:
    complete = _straight_schema(tmp_path, monkeypatch)
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", step])
    _write(
        database,
        f"DROP INDEX {index}",
        f"UPDATE alembic_version SET version_num = '{before}'",
    )

    db.run_migrations()

    assert _schema(database) == complete


def test_rows_that_break_a_missing_unique_index_refuse_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", "424bb59871d4"])
    columns = _read(
        database,
        "SELECT name, type FROM pragma_table_info('cashu_swaps')"
        " WHERE \"notnull\" AND dflt_value IS NULL AND name NOT IN ('id', 'token_hash')",
    )
    names = "".join(f", {name}" for name, _ in columns)
    values = ", 0" * len(columns)
    _write(
        database,
        "DROP INDEX ix_cashu_swaps_token_hash",
        *(
            f"INSERT INTO cashu_swaps (id, token_hash{names}) VALUES ({row}, 'same'{values})"
            for row in (1, 2)
        ),
        "UPDATE alembic_version SET version_num = 'a3f1b6c204de'",
    )

    with pytest.raises(RuntimeError, match="cashu_swaps.token_hash.*Back up"):
        db.run_migrations()

    assert _read(database, "SELECT count(*) FROM cashu_swaps") == [(2,)]
    assert _mark(database) != [("424bb59871d4",)]


def test_an_up_to_date_node_starts_while_another_process_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    monkeypatch.setattr(settings, "database_busy_timeout", 0.1)
    db.run_migrations()
    writer = sqlite3.connect(database, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        db.run_migrations()
    finally:
        writer.close()


def test_a_pending_migration_waits_for_the_configured_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", "e5a6b7c8d9f0"])
    monkeypatch.setattr(settings, "database_busy_timeout", 0.1)
    writer = sqlite3.connect(database, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    try:
        with pytest.raises(OperationalError, match="locked"):
            db.run_migrations()
    finally:
        writer.close()
    assert time.monotonic() - started < 4  # the driver itself waits for 5 seconds


class _Killed(Exception):
    pass


def test_an_older_version_killed_at_any_write_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Older versions run each ALTER and CREATE outside a transaction."""
    complete = _straight_schema(tmp_path, monkeypatch)
    before = tmp_path / "before.db"
    _use(before, monkeypatch)
    alembic(["upgrade", "a1a1a1a1a1a1"])  # v0.2.0
    _write(before, ADD_KEY, ADD_PROVIDER)
    writes_left = 0

    def as_an_older_version(
        conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any
    ) -> tuple[str, Any]:
        if statement != "BEGIN IMMEDIATE":
            return statement, parameters
        conn.connection.dbapi_connection.isolation_level = ""  # the driver's default
        return "SELECT 1", parameters

    def kill(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        nonlocal writes_left
        if not statement.lstrip().upper().startswith(("SELECT", "PRAGMA", "BEGIN")):
            writes_left -= 1
            if writes_left == 0:
                raise _Killed

    kill_points = 0
    while True:
        killed = tmp_path / f"killed{kill_points}.db"
        shutil.copy(before, killed)
        _use(killed, monkeypatch)
        writes_left = kill_points + 1
        event.listen(Engine, "before_cursor_execute", as_an_older_version, retval=True)
        event.listen(Engine, "after_cursor_execute", kill)
        try:
            alembic(["upgrade", "head"])
            break
        except _Killed:
            kill_points += 1
        finally:
            event.remove(Engine, "before_cursor_execute", as_an_older_version)
            event.remove(Engine, "after_cursor_execute", kill)

        db.run_migrations()

        assert _schema(killed) == complete, f"killed after write {kill_points}"
        assert _read(killed, "SELECT balance FROM api_keys") == [(5000,)]
        providers = _read(killed, "SELECT base_url, api_key FROM upstream_providers")
        assert providers == [("https://ai.example", "key")]
    assert kill_points > 50


def test_a_refusal_inside_a_running_loop_keeps_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", "a1a1a1a1a1a1"])
    _write(database, "CREATE TABLE lightning_invoices (id)")

    async def start_node() -> None:
        db.run_migrations()

    with pytest.raises(RuntimeError, match="lightning_invoices exists without"):
        asyncio.run(start_node())


@pytest.mark.parametrize("new_id", [1, 3])
def test_providers_only_in_the_old_table_are_never_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new_id: int
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    alembic(["upgrade", "a86e5348850b"])
    add = (
        "INSERT INTO upstream_providers"
        " (id, provider_type, base_url, api_key, enabled, provider_fee)"
        " VALUES ({0}, 'custom', 'https://{0}{1}.example', 'key{0}{1}', 1, 1.01)"
    )
    _write(
        database,
        add.format(1, "old"),
        add.format(2, "old"),
        "ALTER TABLE upstream_providers RENAME TO upstream_providers_old",
        "CREATE TABLE upstream_providers AS SELECT * FROM upstream_providers_old LIMIT 0",
        add.format(new_id, "new"),
    )

    with pytest.raises(
        RuntimeError, match="upstream_providers_old holds .* upstream_providers;"
    ):
        db.run_migrations()

    old = _read(database, "SELECT api_key FROM upstream_providers_old ORDER BY id")
    assert old == [("key1old",), ("key2old",)]
    new = _read(database, "SELECT api_key FROM upstream_providers")
    assert new == [(f"key{new_id}new",)]


def test_a_lock_file_of_another_user_does_not_stop_the_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)
    db.run_migrations()
    (tmp_path / "keys.db.migrate.lock").chmod(0o444)

    db.run_migrations()


def test_a_database_on_nfs_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux NFS refuses an exclusive flock on a file opened read-only."""
    flock = fcntl.flock

    def nfs_flock(fd: int, operation: int) -> None:
        mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
        if operation & fcntl.LOCK_EX and mode == os.O_RDONLY:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", nfs_flock)
    database = tmp_path / "keys.db"
    _use(database, monkeypatch)

    db.run_migrations()

    assert _mark(database)
