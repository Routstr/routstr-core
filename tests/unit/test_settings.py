import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic.v1 import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import SQLModel, text
from sqlmodel.ext.asyncio.session import AsyncSession

from routstr.core import db  # noqa: F401  registers the app tables
from routstr.core.settings import (
    ENV_ONLY_FIELDS,
    Settings,
    SettingsService,
    bootstrap_secrets,
    derive_npub_from_nsec,
    settings,
)

NSEC_HEX = "1" * 64


async def _read_settings_blob(session: AsyncSession) -> dict:
    """Return the raw persisted settings JSON (id=1) as a dict."""
    row = await session.exec(text("SELECT data FROM settings WHERE id = 1"))  # type: ignore
    return json.loads(row.first()[0])


@pytest.mark.asyncio
async def test_settings_seed_from_env_and_persist() -> None:
    os.environ["UPSTREAM_BASE_URL"] = "https://api.test/v1"
    os.environ.pop("ONION_URL", None)
    os.environ.pop("ENABLE_ANALYTICS_SHARING", None)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        settings = await SettingsService.initialize(session)

        assert settings.upstream_base_url == "https://api.test/v1"
        # ONION_URL may be empty if not discoverable
        assert isinstance(settings.onion_url, str)
        assert settings.enable_analytics_sharing is True


@pytest.mark.asyncio
@pytest.mark.parametrize("env_npub", ["", derive_npub_from_nsec("2" * 64)])
async def test_first_boot_preserves_generated_npub(
    monkeypatch: pytest.MonkeyPatch, env_npub: str
) -> None:
    from routstr.core import vault
    from routstr.core.db import Secret
    from routstr.core.main import info

    monkeypatch.delenv("NSEC", raising=False)
    monkeypatch.setenv("NPUB", env_npub)
    monkeypatch.setenv("ADMIN_PASSWORD", "disposable-test-password")
    # Restore the singleton after the test, including fields initialization changes.
    for field, value in settings.dict().items():
        monkeypatch.setattr(settings, field, value)
    monkeypatch.setattr(settings, "nsec", "")
    monkeypatch.setattr(settings, "npub", "")
    monkeypatch.setattr(settings, "auto_generate_nsec", True)
    monkeypatch.setattr(SettingsService, "_current", None)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: Secret.__table__.create(c)  # type: ignore[attr-defined]
            )
            # Migrations create the table, but a fresh node has no settings row.
            await conn.execute(
                text(
                    "CREATE TABLE settings (id INTEGER PRIMARY KEY, data TEXT NOT NULL, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
                )
            )
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await bootstrap_secrets(session)
            generated_nsec, generated_npub = settings.nsec, settings.npub
            assert generated_npub == derive_npub_from_nsec(generated_nsec)
            assert generated_npub

            initialized = await SettingsService.initialize(session)
            assert initialized is settings
            assert settings.nsec == generated_nsec
            assert settings.npub == generated_npub
            assert (await info())["npub"] == generated_npub
            blob = await _read_settings_blob(session)
            assert blob["npub"] == generated_npub
            assert "nsec" not in blob
            secret = await session.get(Secret, 1)
            assert secret is not None and secret.encrypted_nsec is not None
            assert vault.decrypt(secret.encrypted_nsec) == generated_nsec

            # A subsequent boot keeps the same identity from the encrypted store.
            settings.nsec = ""
            settings.npub = ""
            await bootstrap_secrets(session)
            await SettingsService.initialize(session)
            assert settings.nsec == generated_nsec
            assert (await info())["npub"] == generated_npub
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_settings_db_precedence_over_env() -> None:
    os.environ["UPSTREAM_BASE_URL"] = "https://api.env/v1"
    os.environ["ENABLE_ANALYTICS_SHARING"] = "true"

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    # Saving a sharing opt-out also fences delivery, which lives in the app schema.
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        _ = await SettingsService.initialize(session)
        updated = await SettingsService.update(
            {"name": "DBName", "enable_analytics_sharing": False}, session
        )
        assert updated.name == "DBName"
        assert updated.enable_analytics_sharing is False

        # Change env and re-initialize; DB should still win
        os.environ["NAME"] = "EnvName"
        os.environ["ENABLE_ANALYTICS_SHARING"] = "true"
        again = await SettingsService.initialize(session)
        assert again.name == "DBName"
        assert again.enable_analytics_sharing is False


def test_payout_settings_have_sensible_defaults() -> None:
    s = Settings()
    assert s.min_payout_sat == 210
    assert s.payout_interval_seconds == 900


def test_cashu_import_cannot_override_operator_environment() -> None:
    env = dict(os.environ)
    env["CASHU_MINTS"] = "https://mint.operator.example"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, routstr; print(os.environ['CASHU_MINTS'])",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.stdout.splitlines()[-1] == "https://mint.operator.example"


def test_import_preserves_environment_added_by_dependencies() -> None:
    env = dict(os.environ)
    env.pop("TIKTOKEN_CACHE_DIR", None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, routstr; print(bool(os.environ.get('TIKTOKEN_CACHE_DIR')))",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.stdout.splitlines()[-1] == "True"


def test_database_pool_defaults_provide_concurrency_headroom() -> None:
    s = Settings()
    assert s.database_pool_size == 10
    assert s.database_max_overflow == 20
    assert s.database_pool_timeout == 30.0
    assert s.database_pool_recycle == 1800
    assert s.database_pool_pre_ping is False
    assert s.database_pool_hold_warn_seconds == 10.0


def test_postgres_deployment_persists_generated_password() -> None:
    root = Path(__file__).parents[2]
    postgres = (root / "compose.postgres.yml").read_text()

    assert 'if [ ! -s "$$f" ]; then' in postgres
    assert "pg_isready -h 127.0.0.1" in postgres
    assert "postgres-secret:/run/routstr-postgres" in postgres
    assert "SEED_PASSWORD: ${POSTGRES_PASSWORD:-}" in postgres
    assert "POSTGRES_PASSWORD_FILE: /run/routstr-postgres/password" in postgres
    for stack in ("compose.yml", "compose.node.yml"):
        text = (root / stack).read_text()
        assert "file: compose.postgres.yml" in text
        assert "postgres-secret:/run/routstr-postgres:ro" in text
        assert "BUNDLED_DATABASE_PASSWORD_FILE" in text


def test_env_only_settings_are_documented() -> None:
    env_example = Path(__file__).parents[2] / ".env.example"
    documented = {
        line.lstrip("# ").split("=", 1)[0]
        for line in env_example.read_text().splitlines()
        if "=" in line
    }
    aliases = {
        Settings.__fields__[field].field_info.extra["env"] for field in ENV_ONLY_FIELDS
    }

    assert aliases <= documented


def test_x_cashu_retry_unminted_refunds_is_env_only() -> None:
    assert "x_cashu_retry_unminted_refunds" in ENV_ONLY_FIELDS


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("database_pool_size", 0),
        ("database_max_overflow", -1),
        ("database_pool_timeout", 0),
        ("database_pool_recycle", -1),
        ("database_pool_hold_warn_seconds", 0),
    ],
)
def test_database_pool_settings_reject_invalid_values(
    field: str, bad_value: int
) -> None:
    with pytest.raises(ValidationError):
        Settings.parse_obj({field: bad_value})


@pytest.mark.asyncio
async def test_database_pool_fields_are_env_only_not_persisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB pool sizing is infrastructure the node needs *before* it can read the
    DB, so it can never be configured from the DB — it must never be written to
    the settings blob, and a stale/injected DB value must never shadow env.
    """
    monkeypatch.setenv("DATABASE_POOL_SIZE", "7")

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        s = await SettingsService.initialize(session)

        # The env value is live for runtime consumers...
        assert s.database_pool_size == 7
        # ...but pool sizing is never written to the settings blob.
        blob = await _read_settings_blob(session)
        for field in (
            "database_pool_size",
            "database_max_overflow",
            "database_pool_timeout",
            "database_pool_recycle",
            "database_pool_pre_ping",
            "database_pool_hold_warn_seconds",
        ):
            assert field not in blob

        # Even a stale blob that somehow carries a pool value must not win: env
        # stays authoritative on the next initialize.
        await session.exec(  # type: ignore
            text("UPDATE settings SET data = :d WHERE id = 1").bindparams(
                d=json.dumps({"database_pool_size": 99})
            )
        )
        await session.commit()
        again = await SettingsService.initialize(session)
        assert again.database_pool_size == 7


@pytest.mark.asyncio
async def test_update_does_not_apply_env_only_fields_to_live_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB pool sizing is env-only: a settings update must neither persist it nor
    mutate the live value. The engine pool is already built at boot from env, so
    a UI/API update carrying a pool value must not make the live setting diverge
    from the running pool.
    """
    monkeypatch.delenv("DATABASE_POOL_SIZE", raising=False)
    monkeypatch.setattr(settings, "database_pool_size", 10)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        await SettingsService.initialize(session)
        await SettingsService.update(
            {"database_pool_size": 99, "name": "PoolTweaker"}, session
        )

        # A non-env-only field still updates normally...
        assert settings.name == "PoolTweaker"
        # ...but the env-only pool size stays at the boot value.
        assert settings.database_pool_size == 10
        # ...and it is never written to the settings blob.
        blob = await _read_settings_blob(session)
        assert "database_pool_size" not in blob


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("min_payout_sat", 0),
        ("min_payout_sat", -1),
        ("payout_interval_seconds", 0),
        ("payout_interval_seconds", -10),
    ],
)
def test_payout_settings_reject_invalid_values(field: str, bad_value: int) -> None:
    kwargs: dict[str, object] = {field: bad_value}
    with pytest.raises(ValidationError):
        Settings(**kwargs)  # type: ignore[arg-type]


def test_payout_settings_accept_custom_positive_values() -> None:
    s = Settings(min_payout_sat=500, payout_interval_seconds=60)
    assert s.min_payout_sat == 500
    assert s.payout_interval_seconds == 60


@pytest.mark.asyncio
async def test_payout_settings_persist_via_settings_service() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        await SettingsService.initialize(session)
        updated = await SettingsService.update(
            {"min_payout_sat": 1000, "payout_interval_seconds": 300}, session
        )
        assert updated.min_payout_sat == 1000
        assert updated.payout_interval_seconds == 300


@pytest.mark.asyncio
async def test_payout_settings_update_rejects_invalid() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        await SettingsService.initialize(session)
        with pytest.raises(ValidationError):
            await SettingsService.update({"min_payout_sat": 0}, session)


@pytest.mark.asyncio
async def test_settings_initialize_discards_unknown_keys() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        _ = await SettingsService.initialize(session)

        # Simulate older persisted key name and an unknown key.
        await session.exec(  # type: ignore
            text("UPDATE settings SET data = :data WHERE id = 1").bindparams(
                data='{"name":"LegacyNode","nostr_analytics_enabled":false,"unknown_key":123,"enable_analytics_v2":true,"enable_analytics_collection":true}'
            )
        )
        await session.commit()

        reloaded = await SettingsService.initialize(session)
        assert reloaded.name == "LegacyNode"
        assert reloaded.enable_analytics_sharing is True

        row = await session.exec(text("SELECT data FROM settings WHERE id = 1"))  # type: ignore
        stored_data = row.first()[0]
        assert '"enable_analytics_sharing": true' in stored_data
        assert "nostr_analytics_enabled" not in stored_data
        assert "unknown_key" not in stored_data
        assert "enable_analytics_v2" not in stored_data
        assert "enable_analytics_collection" not in stored_data


@pytest.mark.asyncio
async def test_a_removed_confidential_setting_in_the_db_is_ignored() -> None:
    """``confidential_evict_charge_from`` no longer exists: a node database
    that still holds it (with any value, also one the old field refused)
    starts, and the key is dropped from the stored blob."""
    assert "confidential_evict_charge_from" not in Settings.__fields__
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        _ = await SettingsService.initialize(session)
        await session.exec(  # type: ignore
            text("UPDATE settings SET data = :data WHERE id = 1").bindparams(
                data='{"name":"OldNode","confidential_evict_charge_from":1,"confidential_evict_unused_after_s":90}'
            )
        )
        await session.commit()
        reloaded = await SettingsService.initialize(session)
        assert reloaded.name == "OldNode"
        assert reloaded.confidential_evict_unused_after_s == 90
        assert not hasattr(reloaded, "confidential_evict_charge_from")
        await SettingsService.refresh(session, ("confidential_evict_charge_from",))
        await SettingsService.reload_from_db(session)
        row = await session.exec(text("SELECT data FROM settings WHERE id = 1"))  # type: ignore
        assert "confidential_evict_charge_from" not in row.first()[0]


# ── Secret fields are never written to the settings blob (issue #553) ────────


def test_settings_model_drops_admin_password_field() -> None:
    # admin_password now lives only as a one-way hash in the Secret store; it is
    # no longer a settings field at all.
    assert "admin_password" not in Settings.__fields__
    # nsec remains a runtime value held in memory; upstream_api_key is ordinary
    # config that still lives in the persisted blob.
    assert "nsec" in Settings.__fields__
    assert "upstream_api_key" in Settings.__fields__


@pytest.mark.asyncio
async def test_secret_fields_kept_in_memory_but_not_persisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # bootstrap_secrets (which runs first at boot) owns the nsec and has already
    # decrypted it into memory; simulate that live value. initialize must keep it
    # in memory for runtime consumers yet never write it to the settings blob.
    monkeypatch.setattr(settings, "nsec", NSEC_HEX)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        s = await SettingsService.initialize(session)

        # Runtime consumers still see the live secret value.
        assert s.nsec == NSEC_HEX

        # ...but it is never written to the settings blob.
        blob = await _read_settings_blob(session)
        assert "nsec" not in blob
        assert "admin_password" not in blob
        # Non-secret derived/public values are still persisted.
        assert blob["npub"] == s.npub


@pytest.mark.asyncio
async def test_upstream_api_key_survives_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # upstream_api_key is provider-scoped config, not a vault secret: it has no
    # encrypted home yet, so it must stay in the settings blob. Stripping it
    # would load it once, rewrite the blob without it, and lose it on the next
    # restart. Guard the on-disk survival path: blob-only value, no env.
    monkeypatch.delenv("UPSTREAM_API_KEY", raising=False)
    monkeypatch.setattr(settings, "upstream_api_key", "")

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        await SettingsService.initialize(session)
        await session.exec(  # type: ignore
            text("UPDATE settings SET data = :d WHERE id = 1").bindparams(
                d=json.dumps(
                    {"name": "LegacyNode", "upstream_api_key": "sk-only-in-db"}
                )
            )
        )
        await session.commit()

        # A reload must not drop the key from the blob...
        await SettingsService.initialize(session)
        blob = await _read_settings_blob(session)
        assert blob["upstream_api_key"] == "sk-only-in-db"
        # ...and it stays live for the proxy hot path.
        assert settings.upstream_api_key == "sk-only-in-db"


@pytest.mark.asyncio
async def test_existing_blob_secrets_are_stripped_on_initialize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NSEC", raising=False)
    monkeypatch.delenv("UPSTREAM_API_KEY", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        await SettingsService.initialize(session)

        # Simulate a legacy row that still carries plaintext secrets in the blob.
        await session.exec(  # type: ignore
            text("UPDATE settings SET data = :d WHERE id = 1").bindparams(
                d=json.dumps(
                    {
                        "name": "LegacyNode",
                        "admin_password": "pw",
                        "nsec": NSEC_HEX,
                        "upstream_api_key": "sk-legacy",
                    }
                )
            )
        )
        await session.commit()

        await SettingsService.initialize(session)

        blob = await _read_settings_blob(session)
        assert "admin_password" not in blob
        assert "nsec" not in blob
        # Non-secret values survive the migration, including upstream_api_key,
        # which is not vaulted yet and so must stay in the blob.
        assert blob["name"] == "LegacyNode"
        assert blob["upstream_api_key"] == "sk-legacy"


@pytest.mark.asyncio
async def test_update_does_not_persist_secret_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NSEC", NSEC_HEX)
    monkeypatch.setattr(settings, "nsec", "")

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        await SettingsService.initialize(session)
        await SettingsService.update({"name": "Updated"}, session)

        blob = await _read_settings_blob(session)
        assert blob["name"] == "Updated"
        assert "nsec" not in blob
        assert "admin_password" not in blob


@pytest.fixture
async def hardened_settings_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncEngine]:
    # File-backed WAL with separate connections exercises the real CAS race.
    for field, value in settings.dict().items():
        monkeypatch.setattr(settings, field, value)
    monkeypatch.setattr(SettingsService, "_current", settings)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'settings.db'}")
    async with engine.begin() as connection:
        await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        await connection.exec_driver_sql(
            "CREATE TABLE settings (id INTEGER PRIMARY KEY, data TEXT NOT NULL, "
            "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        await connection.execute(
            text("INSERT INTO settings (id, data) VALUES (1, :data)"),
            {"data": json.dumps({"name": "before", "enable_analytics_sharing": True})},
        )
    try:
        yield engine
    finally:
        await engine.dispose()


async def test_settings_cas_reloads_an_intervening_committed_write(
    hardened_settings_db: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_exec = AsyncSession.exec
    reads = 0

    async def interleave(session: AsyncSession, statement: Any, **kwargs: Any) -> Any:
        nonlocal reads
        result = await original_exec(session, statement, **kwargs)
        if str(statement) == "SELECT data FROM settings WHERE id = 1":
            reads += 1
            if reads == 1:
                async with AsyncSession(hardened_settings_db) as other:
                    await other.execute(
                        text("UPDATE settings SET data = :data WHERE id = 1"),
                        {
                            "data": json.dumps(
                                {"name": "other", "enable_analytics_sharing": False}
                            )
                        },
                    )
                    await other.commit()
        return result

    monkeypatch.setattr(AsyncSession, "exec", interleave)
    async with AsyncSession(hardened_settings_db) as session:
        updated = await SettingsService.update({"name": "mine"}, session)
        assert updated.name == "mine"
        assert updated.enable_analytics_sharing is False
        assert reads == 2
        saved = await _read_settings_blob(session)
        assert saved["name"] == "mine"
        assert saved["enable_analytics_sharing"] is False


async def test_settings_update_missing_row_does_not_change_live_settings(
    hardened_settings_db: AsyncEngine,
) -> None:
    before = settings.name
    async with AsyncSession(hardened_settings_db) as session:
        await session.execute(text("DELETE FROM settings"))
        await session.commit()
        with pytest.raises(RuntimeError, match="Settings row missing"):
            await SettingsService.update({"name": "not persisted"}, session)
    assert settings.name == before


async def test_settings_cas_exhaustion_is_explicit_and_bounded(
    hardened_settings_db: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from routstr.core.settings import _SETTINGS_UPDATE_ATTEMPTS, SettingsConflictError

    original_exec = AsyncSession.exec
    writes = 0
    before = settings.name

    async def conflicting(session: AsyncSession, statement: Any, **kwargs: Any) -> Any:
        nonlocal writes
        if str(statement).startswith("UPDATE settings SET data"):
            writes += 1
            return SimpleNamespace(rowcount=0)
        return await original_exec(session, statement, **kwargs)

    monkeypatch.setattr(AsyncSession, "exec", conflicting)
    async with AsyncSession(hardened_settings_db) as session:
        with pytest.raises(SettingsConflictError, match="reload and retry"):
            await SettingsService.update({"name": "never saved"}, session)
        assert not session.in_transaction()
    assert writes == _SETTINGS_UPDATE_ATTEMPTS
    assert settings.name == before


@pytest.mark.parametrize("invalid", [False, True])
async def test_settings_refresh_validates_before_mutating_and_ignores_nonpersisted(
    hardened_settings_db: AsyncEngine, invalid: bool
) -> None:
    before = settings.dict()
    data = {
        "enable_analytics_sharing": "false",
        "relays": 42 if invalid else ["wss://relay.example"],
        "nsec": "stale-secret",
        "database_pool_size": 999,
        "refund_sweep_ttl_seconds": 1,
        "legacy_unknown": "ignored",
    }
    async with AsyncSession(hardened_settings_db) as session:
        await session.execute(
            text("UPDATE settings SET data = :data WHERE id = 1"),
            {"data": json.dumps(data)},
        )
        await session.commit()
        fields = tuple(data)
        if invalid:
            with pytest.raises(ValidationError):
                await SettingsService.refresh(session, fields)
            assert settings.dict() == before
        else:
            await SettingsService.refresh(session, fields)
            assert settings.enable_analytics_sharing is False
            assert settings.relays == ["wss://relay.example"]
            for key in ("nsec", "database_pool_size", "refund_sweep_ttl_seconds"):
                assert getattr(settings, key) == before[key]


async def test_settings_refresh_rejects_nonobject_without_mutation(
    hardened_settings_db: AsyncEngine,
) -> None:
    before = settings.dict()
    async with AsyncSession(hardened_settings_db) as session:
        await session.execute(text("UPDATE settings SET data = '[]' WHERE id = 1"))
        await session.commit()
        with pytest.raises(ValueError, match="must be an object"):
            await SettingsService.refresh(session, ("enable_analytics_sharing",))
    assert settings.dict() == before
