"""Process-level X-Cashu restart tests for issue #876.

Runs a real Routstr process (uvicorn, SQLite file) against a real Cashu mint
and a slow fake upstream, kills or stops it while a paid request is in flight,
restarts it on the same database, and claims the refund the way a client does:
``POST /v1/balance/refund`` with the original ``X-Cashu`` token. The refund
token must then redeem at the mint.

A refund returns what the node was credited: the payment less the mint's input
fee for redeeming it. The assertions account for that fee, so they hold on a
fee-free mint and on one with input fees.

Needs a Nutshell mint with the FakeWallet backend, for example::

    docker run -d -p 3338:3338 -e MINT_BACKEND_BOLT11_SAT=FakeWallet \\
        -e MINT_LISTEN_HOST=0.0.0.0 -e MINT_LISTEN_PORT=3338 \\
        -e MINT_PRIVATE_KEY=e2e cashubtc/nutshell:0.20.0 python -m cashu.mint

The assertions are fee-aware, so they pass whether or not the mint charges
input fees (``MINT_INPUT_FEE_PPK``).

    E2E_MINT_URL=http://127.0.0.1:3338 pytest tests/e2e -m requires_real_mint
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from routstr.cashu_compat import install_cashu_httpx_shim

MINT_URL = os.environ.get("E2E_MINT_URL", "http://127.0.0.1:3338")
ROOT = Path(__file__).resolve().parents[2]
MODEL = "e2e-model"
ADMIN_PASSWORD = "e2e-admin-password"
LIFETIME = 20
CLEANUP = 5
# Recovery waits for the request lifetime, its cleanup window and a fixed
# margin, then runs on a 60 s interval.
RECOVERY_DEADLINE = LIFETIME + CLEANUP + 60 + 60 + 30

pytestmark = [pytest.mark.requires_real_mint, pytest.mark.slow]


def _mint_reachable() -> bool:
    try:
        return httpx.get(f"{MINT_URL}/v1/info", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


if not _mint_reachable():
    pytest.skip(f"no Cashu mint at {MINT_URL}", allow_module_level=True)

install_cashu_httpx_shim()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wallet(directory: str) -> Any:
    from cashu.wallet.wallet import Wallet

    wallet = await Wallet.with_db(
        MINT_URL, db=directory, load_all_keysets=True, unit="sat"
    )
    await wallet.load_mint()
    return wallet


async def mint_token(amount: int) -> str:
    with tempfile.TemporaryDirectory() as directory:
        wallet = await _wallet(directory)
        quote = await wallet.request_mint(amount)
        proofs = await wallet.mint(amount, quote_id=quote.quote)
        return str(await wallet.serialize_proofs(proofs))


async def _proofs(wallet: Any, token: str) -> Any:
    from cashu.wallet.helpers import deserialize_token_from_string

    proofs = deserialize_token_from_string(token).proofs
    # v4 tokens carry short keyset ids.
    await wallet._expand_short_keyset_ids(proofs)
    return proofs


class Stack:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.upstream_port = _free_port()
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.upstream_log = directory / "upstream.jsonl"
        self.upstream_log.touch()
        self.upstream = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "tests/e2e/fake_upstream.py"),
                str(self.upstream_port),
            ],
            env={
                "PATH": os.environ["PATH"],
                "FAKE_UPSTREAM_DELAY": "300",
                "FAKE_UPSTREAM_LOG": str(self.upstream_log),
            },
        )
        self.routstr: subprocess.Popen[bytes] | None = None
        self.workers: list[subprocess.Popen[bytes]] = []

    def start(
        self, graceful_timeout: int | None = None, *, refund_cooldown: bool = False
    ) -> None:
        self.routstr = self._start_worker(self.port, graceful_timeout, refund_cooldown)

    def start_peer(self) -> str:
        port = _free_port()
        self._start_worker(port)
        return f"http://127.0.0.1:{port}"

    def _start_worker(
        self,
        port: int,
        graceful_timeout: int | None = None,
        refund_cooldown: bool = False,
    ) -> subprocess.Popen[bytes]:
        # A clean environment: provider API keys in the caller's shell would
        # otherwise be seeded as live upstreams.
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(ROOT),
            "HOME": str(self.directory),
            "DATABASE_URL": f"sqlite+aiosqlite:///{self.directory}/routstr.db",
            "UPSTREAM_BASE_URL": f"http://127.0.0.1:{self.upstream_port}/v1",
            "UPSTREAM_API_KEY": "e2e-upstream-key",
            "CASHU_MINTS": MINT_URL,
            "ADMIN_PASSWORD": ADMIN_PASSWORD,
            "ROUTSTR_SECRET_KEY": "l_Tkp-7xmjcQ-IFhr6qhILrU8HPRbEmYMrfSbo_5srU=",
            "FIXED_PRICING": "true",
            "FIXED_COST_PER_REQUEST": "10",
            "FIXED_PER_1K_INPUT_TOKENS": "500",
            "FIXED_PER_1K_OUTPUT_TOKENS": "500",
            "MAX_REQUEST_LIFETIME_SECONDS": str(LIFETIME),
            "REQUEST_CLEANUP_TIMEOUT_SECONDS": str(CLEANUP),
        }
        command = [
            sys.executable,
            "-m",
            "uvicorn",
            "refund_cooldown_app:app" if refund_cooldown else "routstr.core.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ]
        if refund_cooldown:
            env["X_CASHU_RETRY_UNMINTED_REFUNDS"] = "true"
            command += ["--app-dir", str(ROOT / "tests/e2e")]
        if graceful_timeout is not None:
            command += ["--timeout-graceful-shutdown", str(graceful_timeout)]
        # The node wallet lives in the working directory; a shared one would
        # carry keysets of an earlier mint into this run. Alembic resolves its
        # script location against the working directory too.
        migrations = self.directory / "migrations"
        if not migrations.exists():
            migrations.symlink_to(ROOT / "migrations")
        with (self.directory / f"routstr-{len(self.workers) + 1}.log").open(
            "wb"
        ) as log:
            process = subprocess.Popen(
                command,
                cwd=self.directory,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        self.workers.append(process)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                url = f"http://127.0.0.1:{port}/v1/info"
                if httpx.get(url, timeout=2).status_code == 200:
                    return process
            except httpx.HTTPError:
                pass
            assert process.poll() is None, "routstr exited during startup"
            time.sleep(0.5)
        raise AssertionError("routstr did not start")

    def stop(self, sig: signal.Signals) -> int:
        assert self.routstr is not None
        self.routstr.send_signal(sig)
        return self.routstr.wait(timeout=60)

    def add_model(self) -> None:
        token = httpx.post(
            f"{self.url}/admin/api/login", json={"password": ADMIN_PASSWORD}
        ).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        providers = httpx.get(
            f"{self.url}/admin/api/upstream-providers", headers=headers
        ).json()
        [provider] = [p for p in providers if str(self.upstream_port) in p["base_url"]]
        response = httpx.post(
            f"{self.url}/admin/api/upstream-providers/{provider['id']}/models",
            headers=headers,
            json={
                "id": MODEL,
                "name": MODEL,
                "description": "e2e",
                "created": 1,
                "context_length": 8192,
                "architecture": {
                    "modality": "text->text",
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                    "tokenizer": "Other",
                },
                "pricing": {"prompt": "0", "completion": "0", "request": "0"},
            },
            timeout=30,
        )
        assert response.status_code < 300, response.text

    def upstream_requests(self) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for line in self.upstream_log.read_text().splitlines()
            if line.strip()
        ]

    def close(self) -> None:
        for process in (*self.workers, self.upstream):
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[Stack]:
    stack = Stack(tmp_path)
    try:
        stack.start()
        stack.add_model()
        yield stack
    finally:
        stack.close()


def claim(stack: Stack, token: str) -> httpx.Response:
    return httpx.post(
        f"{stack.url}/v1/balance/refund", headers={"X-Cashu": token}, timeout=30
    )


def pay_in_background(stack: Stack, token: str, path: str, body: dict) -> None:
    def send() -> None:
        try:
            httpx.post(
                f"{stack.url}{path}",
                headers={"X-Cashu": token},
                json=body,
                timeout=LIFETIME * 10,
            )
        except httpx.HTTPError:
            pass  # the server goes away mid-request

    threading.Thread(target=send, daemon=True).start()


def wait_for_upstream(stack: Stack, count: int) -> None:
    deadline = time.monotonic() + 30
    while len(stack.upstream_requests()) < count:
        assert time.monotonic() < deadline, "requests never reached the upstream"
        time.sleep(0.2)


SLOW_REQUESTS = [
    (
        "/v1/chat/completions",
        {
            "model": MODEL,
            "user": "slow",
            "max_tokens": 50,
            "messages": [{"role": "user", "content": "hi"}],
        },
    ),
    (
        "/v1/chat/completions",
        {
            "model": MODEL,
            "user": "slow",
            "max_tokens": 50,
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        },
    ),
    (
        "/v1/responses",
        {"model": MODEL, "user": "slow", "input": "hi", "max_output_tokens": 50},
    ),
]


async def _start_slow_requests(stack: Stack, amount: int) -> list[str]:
    tokens = [await mint_token(amount) for _ in SLOW_REQUESTS]
    for token, (path, body) in zip(tokens, SLOW_REQUESTS):
        pay_in_background(stack, token, path, body)
    wait_for_upstream(stack, len(SLOW_REQUESTS))
    for token in tokens:
        assert claim(stack, token).status_code == 425
    return tokens


async def _assert_refunded_in_full(
    token: str, refund: httpx.Response, amount: int
) -> None:
    assert refund.status_code == 200, refund.text
    body = refund.json()
    assert refund.headers["X-Cashu"] == body["token"]
    # One wallet for every check: the mint rate-limits each client.
    with tempfile.TemporaryDirectory() as directory:
        wallet = await _wallet(directory)
        paid = await _proofs(wallet, token)
        refunded = await _proofs(wallet, body["token"])
        assert body["sats"] == str(amount - wallet.get_fees_for_proofs(paid))
        await wallet.redeem(refunded)
        assert wallet.available_balance.amount == (
            int(body["sats"]) - wallet.get_fees_for_proofs(refunded)
        )
        with pytest.raises(Exception, match="(?i)spent"):
            await wallet.redeem(paid)


async def test_crash_mid_request_refunds_in_full_after_restart(stack: Stack) -> None:
    """The reporter's case: the process dies with paid requests in flight."""
    tokens = await _start_slow_requests(stack, 60)

    stack.stop(signal.SIGKILL)
    stack.start()

    answers: dict[str, httpx.Response] = {}
    deadline = time.monotonic() + RECOVERY_DEADLINE
    while len(answers) < len(tokens):
        assert time.monotonic() < deadline, "refunds were never recovered"
        for token in tokens:
            if token in answers:
                continue
            response = claim(stack, token)
            # Still owed: pending until recovery mints the refund, never terminal.
            assert response.status_code in (200, 425), response.text
            if response.status_code == 200:
                answers[token] = response
        time.sleep(2)

    for token in tokens:
        await _assert_refunded_in_full(token, answers[token], 60)


async def test_graceful_stop_refunds_before_exit(stack: Stack) -> None:
    stack.stop(signal.SIGTERM)
    stack.start(graceful_timeout=2)
    tokens = await _start_slow_requests(stack, 60)

    assert stack.stop(signal.SIGTERM) is not None
    stack.start()

    # Refunded during shutdown, so claimable at once without waiting for recovery.
    for token in tokens:
        await _assert_refunded_in_full(token, claim(stack, token), 60)


async def test_change_and_full_charge_are_terminal_across_restarts(
    stack: Stack,
) -> None:
    def ask(token: str, user: str) -> httpx.Response:
        response = httpx.post(
            f"{stack.url}/v1/chat/completions",
            headers={"X-Cashu": token},
            json={
                "model": MODEL,
                "user": user,
                "max_tokens": 50,
                "messages": [{"role": "user", "content": "hi"}],
            },
            timeout=60,
        )
        assert response.status_code == 200, response.text
        return response

    paid = await mint_token(60)
    change = ask(paid, "fast").headers["X-Cashu"]
    assert 0 < proofs_amount(change) < 60

    # Usage beyond the payment consumes all of it: nothing is owed back.
    exact = await mint_token(60)
    assert "X-Cashu" not in ask(exact, "greedy").headers

    stack.stop(signal.SIGKILL)
    stack.start()
    time.sleep(LIFETIME + CLEANUP + 60 + 5)  # past the recovery bound

    claimed = claim(stack, paid)
    assert claimed.status_code == 200
    assert claimed.json()["token"] == change

    charged = claim(stack, exact)
    assert charged.status_code == 409, charged.text
    error = charged.json()["detail"]["error"]
    assert error["type"] == "token_already_spent"
    assert error["code"] == "payment_fully_charged"


def recover_change_after_cooldown(stack: Stack, paid: str) -> str:
    response = httpx.post(
        f"{stack.url}/v1/chat/completions",
        headers={"X-Cashu": paid},
        json={
            "model": MODEL,
            "max_tokens": 50,
            "messages": [{"role": "user", "content": "hi"}],
        },
        timeout=90,
    )
    assert response.status_code == 200
    assert response.headers["X-Routstr-Refund-Error"] == "refund_failed"
    assert claim(stack, paid).status_code == 425
    with sqlite3.connect(stack.directory / "routstr.db") as db:
        amount, owed = db.execute(
            "SELECT amount, refund_amount FROM cashu_transactions WHERE type='in' AND token=?",
            (paid,),
        ).fetchone()
    assert 0 < owed < amount
    stack.stop(signal.SIGTERM)
    # A reader with retry writes disabled must still drain existing change.
    stack.start()
    deadline = time.monotonic() + RECOVERY_DEADLINE
    while time.monotonic() < deadline:
        result = claim(stack, paid)
        if result.status_code == 200:
            change = str(result.json()["token"])
            assert proofs_amount(change) == owed
            assert claim(stack, paid).json()["token"] == change
            return change
        assert result.status_code == 425
        time.sleep(2)
    raise AssertionError("change was not recovered before deadline")


async def test_cooldown_change_is_recoverable_after_restart(tmp_path: Path) -> None:
    stack = Stack(tmp_path)
    try:
        stack.start(refund_cooldown=True)
        stack.add_model()
        recover_change_after_cooldown(stack, await mint_token(60))
    finally:
        stack.close()


async def _admin_headers(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.post("/admin/api/login", json={"password": ADMIN_PASSWORD})
    return {"Authorization": f"Bearer {response.raise_for_status().json()['token']}"}


async def _fund_customer_key(
    client: httpx.AsyncClient, amount: int
) -> tuple[dict[str, str], int]:
    response = await client.post(
        "/v1/balance/create", json={"initial_balance_token": await mint_token(amount)}
    )
    key = response.raise_for_status().json()
    return {"Authorization": f"Bearer {key['api_key']}"}, key["balance"] // 1000


async def _admin_sat_balance(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> dict[str, Any]:
    response = await client.get("/admin/api/balances", headers=headers)
    [row] = [
        row
        for row in response.raise_for_status().json()
        if row["mint_url"] == MINT_URL and row["unit"] == "sat"
    ]
    return row


async def test_customer_only_wallet_cannot_fund_admin_withdrawal(stack: Stack) -> None:
    async with httpx.AsyncClient(base_url=stack.url, timeout=30) as client:
        admin = await _admin_headers(client)
        customer, sats = await _fund_customer_key(client, 16)
        attempt = await client.post(
            "/admin/withdraw",
            json={"amount": sats, "mint_url": MINT_URL},
            headers=admin,
        )
        assert attempt.status_code == 400
        row = await _admin_sat_balance(client, admin)
        assert row["wallet_balance"] == sats and row["withdrawable_balance"] == 0
        refund = (
            (await client.post("/v1/balance/refund", headers=customer))
            .raise_for_status()
            .json()
        )
        assert proofs_amount(refund["token"]) == int(refund["sats"]) == sats


async def test_pending_x_cashu_payment_is_not_withdrawable(stack: Stack) -> None:
    token = await mint_token(40)
    pay_in_background(stack, token, *SLOW_REQUESTS[0])
    wait_for_upstream(stack, 1)
    async with httpx.AsyncClient(base_url=stack.url, timeout=30) as client:
        admin = await _admin_headers(client)
        row = await _admin_sat_balance(client, admin)
        assert row["wallet_balance"] > 0 and row["withdrawable_balance"] == 0
        attempt = await client.post(
            "/admin/withdraw", json={"amount": 5}, headers=admin
        )
        assert attempt.status_code == 400
        assert claim(stack, token).status_code == 425


async def test_two_workers_cannot_withdraw_the_same_owner_surplus(stack: Stack) -> None:
    async with httpx.AsyncClient(base_url=stack.url, timeout=30) as client:
        admin = await _admin_headers(client)
        customer, customer_sats = await _fund_customer_key(client, 64)
        paid = await client.post(
            "/v1/chat/completions",
            headers={"X-Cashu": await mint_token(60)},
            json={
                "model": MODEL,
                "user": "greedy",
                "max_tokens": 50,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert (
            "X-Cashu" not in paid.raise_for_status().headers
        )  # full charge, no liability
        peer_url = stack.start_peer()
        async with httpx.AsyncClient(base_url=peer_url, timeout=30) as peer:
            # Warm both wallets so the loser must refresh proofs, not rely on the UI read.
            for worker in (client, peer):
                row = await _admin_sat_balance(worker, admin)
                assert 36 <= row["withdrawable_balance"] < 72
            claims = await asyncio.gather(
                *(
                    worker.post("/admin/withdraw", headers=admin, json={"amount": 36})
                    for worker in (client, peer)
                )
            )
        assert sorted(result.status_code for result in claims) == [200, 400]
        [issued] = [result.json() for result in claims if result.is_success]
        assert proofs_amount(issued["token"]) == 36

        stack.stop(signal.SIGKILL)
        stack.start()
        history = await client.get(
            "/admin/api/transactions",
            headers=admin,
            params={"source": "admin", "type": "out", "status": "issued"},
        )
        [receipt] = history.raise_for_status().json()["transactions"]
        assert receipt["token"] == issued["token"]
        refunded = (
            (await client.post("/v1/balance/refund", headers=customer))
            .raise_for_status()
            .json()
        )
        assert proofs_amount(refunded["token"]) == customer_sats
        with tempfile.TemporaryDirectory() as directory:
            wallet = await _wallet(directory)
            for receipt in (issued, refunded):
                proofs = await _proofs(wallet, receipt["token"])
                before = wallet.available_balance.amount
                await wallet.redeem(proofs)
                assert wallet.available_balance.amount - before == (
                    sum(proof.amount for proof in proofs)
                    - wallet.get_fees_for_proofs(proofs)
                )


def proofs_amount(token: str) -> int:
    from cashu.wallet.helpers import deserialize_token_from_string

    return sum(p.amount for p in deserialize_token_from_string(token).proofs)
