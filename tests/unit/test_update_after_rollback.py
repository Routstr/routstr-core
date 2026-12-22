"""Update, roll back, update again on SQLite: every migration that has not run
yet is applied, and a rollback leaves the mark of the newer version alone."""

import sqlite3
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


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("b4f7a1c9d2e3", "e5a6b7c8d9f0"),  # v0.4.5 and v0.4.7
        ("e5a6b7c8d9f0", "424bb59871d4"),  # v0.4.7 and v0.5.0
        ("424bb59871d4", "e4f5a6b7c8d9"),  # v0.5.0 and v0.5.1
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

    columns = (
        "SELECT t.name, c.name, c.type FROM sqlite_master t"
        " JOIN pragma_table_info(t.name) c ORDER BY 1, 2"
    )
    assert _read(rolled_back, columns) == _read(straight, columns)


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
