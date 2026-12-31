"""Update, roll back, update again on SQLite: every migration that has not run
yet is applied, and a rollback leaves the mark of the newer version alone. A
crash or a second process starting at the same moment does not change that."""

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from alembic.config import main as alembic

from routstr.core import db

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
