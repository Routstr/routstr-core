"""Tests for admin password auth backed by the hashed Secret store (issue #553).

Login and password change verify against the one-way ``Secret.admin_password_hash``
(scrypt) instead of a plaintext settings field, which also closes the old ``!=``
timing-attack comparison. The first hash is written by ``bootstrap_secrets`` at
startup (generated, or migrated from a legacy password); here it is seeded
directly into the store, then login checks against it and a password change
re-hashes so the old password stops working and the new one starts.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import create_async_engine
from uvicorn import Config

from routstr.core import admin, db, vault
from routstr.core.db import create_session, set_admin_password
from routstr.core.login_limiter import LoginLimiter


@pytest.fixture(autouse=True)
def _isolate_login_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    monkeypatch.setattr(admin, "login_limiter", LoginLimiter())


async def _seed_password(password: str) -> None:
    # bootstrap_secrets owns first-password creation at startup; tests seed the
    # hash straight into the store the same way, then exercise login/change.
    async with create_session() as session:
        await set_admin_password(session, password)


async def _login(client: AsyncClient, password: str) -> Response:
    return await client.post("/admin/api/login", json={"password": password})


# --- login -----------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_login_500_when_no_password_configured(
    integration_client: AsyncClient,
) -> None:
    resp = await _login(integration_client, "anything")
    assert resp.status_code == 500


@pytest.mark.integration
@pytest.mark.asyncio
async def test_login_succeeds_with_correct_password(
    integration_client: AsyncClient,
) -> None:
    await _seed_password("correct horse")
    resp = await _login(integration_client, "correct horse")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert isinstance(body["token"], str) and body["token"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_login_rejects_wrong_password(
    integration_client: AsyncClient,
) -> None:
    await _seed_password("correct horse")
    resp = await _login(integration_client, "wrong horse")
    assert resp.status_code == 401


# --- login throttling ------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize(
    ("allow_ips", "forwarded", "expected"),
    [
        (None, None, 200),
        (None, "192.0.2.7", 200),
        ("", None, 429),
        ("127.0.0.1", None, 200),
        ("127.0.0.1", "192.0.2.7", 429),
    ],
)
async def test_login_cooldown_needs_an_explicit_source(
    integration_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    allow_ips: str | None,
    forwarded: str | None,
    expected: int,
) -> None:
    if allow_ips is not None:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", allow_ips)
    await _seed_password("correct horse")
    config = Config(integration_app, log_config=None)
    config.load()
    transport = ASGITransport(app=config.loaded_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        if forwarded:
            client.headers["X-Forwarded-For"] = forwarded
        for _ in range(5):
            assert (await _login(client, "wrong horse")).status_code == 401
        resp = await _login(client, "correct horse")
        assert resp.status_code == expected
        if forwarded and expected == 429:
            client.headers["X-Forwarded-For"] = "192.0.2.8"
            assert (await _login(client, "correct horse")).status_code == 200


@pytest.mark.integration
@pytest.mark.asyncio
async def test_login_works_again_after_lockout_expires(
    integration_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "")
    now = 1000.0
    monkeypatch.setattr(admin, "login_limiter", LoginLimiter(clock=lambda: now))
    await _seed_password("correct horse")
    for _ in range(5):
        await _login(integration_client, "wrong horse")
    resp = await _login(integration_client, "correct horse")
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "2"
    assert "2 seconds" in resp.json()["detail"]
    now += 2
    assert (await _login(integration_client, "correct horse")).status_code == 200
    # Success clears the address's failures.
    assert (await _login(integration_client, "wrong horse")).status_code == 401
    assert (await _login(integration_client, "correct horse")).status_code == 200


@pytest.mark.integration
@pytest.mark.asyncio
async def test_login_and_password_change_run_off_loop(
    integration_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_password("correct horse")
    loop_thread = threading.get_ident()
    real_verify = vault.verify_password
    real_hash = vault.hash_password

    def verify(password: str, stored: str) -> bool:
        assert threading.get_ident() != loop_thread
        return real_verify(password, stored)

    def hash_password(password: str) -> str:
        assert threading.get_ident() != loop_thread
        return real_hash(password)

    monkeypatch.setattr(vault, "verify_password", verify)
    monkeypatch.setattr(vault, "hash_password", hash_password)
    login = await _login(integration_client, "correct horse")
    assert login.status_code == 200
    changed = await integration_client.patch(
        "/admin/api/password",
        headers={"Authorization": f"Bearer {login.json()['token']}"},
        json={"current_password": "correct horse", "new_password": "new password"},
    )
    assert changed.status_code == 200


@pytest.mark.integration
@pytest.mark.asyncio
async def test_login_queues_until_pending_limit(
    integration_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_password("correct horse")
    release = threading.Event()
    started = threading.Semaphore(0)

    def blocking_verify(password: str, stored: str) -> bool:
        started.release()
        release.wait(timeout=10)
        return password == "correct horse"

    monkeypatch.setattr(vault, "verify_password", blocking_verify)
    busy = [
        asyncio.create_task(_login(integration_client, "wrong horse"))
        for _ in range(admin.MAX_PENDING_LOGINS - 1)
    ]
    busy.append(asyncio.create_task(_login(integration_client, "correct horse")))
    try:
        for _ in range(admin.MAX_CONCURRENT_LOGINS):
            assert await asyncio.to_thread(started.acquire, timeout=5)
        assert len(admin._login_checks) == admin.MAX_PENDING_LOGINS
        assert not started.acquire(blocking=False)
        busy[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await busy[0]
        resp = await _login(integration_client, "correct horse")
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "1"
    finally:
        release.set()
        await asyncio.gather(*busy, return_exceptions=True)
        await asyncio.gather(*admin._login_checks)
    assert all(task.result().status_code == 401 for task in busy[1:-1])
    assert busy[-1].result().status_code == 200
    assert (await _login(integration_client, "wrong horse")).status_code == 401


# --- password change -------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize("operation", ["verify_password", "hash_password"])
async def test_password_change_leaves_the_only_connection_free(
    integration_client: AsyncClient, test_database_url: str, operation: str
) -> None:
    await _seed_password("old password")
    login = await _login(integration_client, "old password")
    integration_client.headers["Authorization"] = f"Bearer {login.json()['token']}"
    loop = asyncio.get_running_loop()
    original = getattr(vault, operation)

    def check_during_work(*args: str) -> object:
        # The authenticated read must finish before this worker can continue.
        read = asyncio.run_coroutine_threadsafe(
            integration_client.get("/admin/api/settings"), loop
        )
        assert read.result(timeout=5).status_code == 200
        return original(*args)

    engine = create_async_engine(
        test_database_url, pool_size=1, max_overflow=0, pool_timeout=1
    )
    try:
        with (
            patch.object(db, "engine", engine),
            patch.object(vault, operation, check_during_work),
        ):
            changed = await integration_client.patch(
                "/admin/api/password",
                json={
                    "current_password": "old password",
                    "new_password": "new password",
                },
            )
        assert changed.status_code == 200
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_password_rehashes_so_only_new_works(
    integration_client: AsyncClient,
) -> None:
    await _seed_password("old password")
    login = await _login(integration_client, "old password")
    token = login.json()["token"]
    integration_client.headers["Authorization"] = f"Bearer {token}"

    resp = await integration_client.patch(
        "/admin/api/password",
        json={"current_password": "old password", "new_password": "new password"},
    )
    assert resp.status_code == 200, resp.text

    # Drop admin auth so the login calls aren't treated as authenticated noise.
    integration_client.headers.pop("Authorization", None)
    assert (await _login(integration_client, "old password")).status_code == 401
    assert (await _login(integration_client, "new password")).status_code == 200


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_password_rejects_wrong_current(
    integration_client: AsyncClient,
) -> None:
    await _seed_password("old password")
    login = await _login(integration_client, "old password")
    token = login.json()["token"]
    integration_client.headers["Authorization"] = f"Bearer {token}"

    resp = await integration_client.patch(
        "/admin/api/password",
        json={"current_password": "not the password", "new_password": "new password"},
    )
    assert resp.status_code == 401


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_password_rejects_short_new(
    integration_client: AsyncClient,
) -> None:
    await _seed_password("old password")
    login = await _login(integration_client, "old password")
    token = login.json()["token"]
    integration_client.headers["Authorization"] = f"Bearer {token}"

    resp = await integration_client.patch(
        "/admin/api/password",
        json={"current_password": "old password", "new_password": "x"},
    )
    assert resp.status_code == 400
