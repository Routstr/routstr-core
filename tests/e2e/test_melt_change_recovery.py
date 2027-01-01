"""NUT-08 change survives a payout that settles outside ``wallet.melt``.

A payout melts its largest proofs first and relies on the mint's blank-output
change for everything above the invoice and fees. cashu builds that change only
when ``Wallet.melt`` itself returns ``paid``. Here the melt request times out
on our side while the mint is still paying, and the payment is later learned as
paid from the melt quote. The change the mint signed must still end up in the
wallet.

Needs a Nutshell mint with the FakeWallet backend and its default 3 s outgoing
payment delay, for example::

    docker run -d -p 3338:3338 -e MINT_BACKEND_BOLT11_SAT=FakeWallet \\
        -e MINT_LISTEN_HOST=0.0.0.0 -e MINT_LISTEN_PORT=3338 \\
        -e MINT_PRIVATE_KEY=e2e cashubtc/nutshell:0.20.0 python -m cashu.mint

    E2E_MINT_URL=http://127.0.0.1:3338 pytest tests/e2e -m requires_real_mint
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from bolt11 import Bolt11, MilliSatoshi, TagChar, Tags, encode
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel

from routstr import wallet as routstr_wallet
from routstr.cashu_compat import install_cashu_httpx_shim
from routstr.core.settings import settings
from routstr.melt_change_sweep import recover_settled_melts
from routstr.mint import MintRateGuard
from routstr.payment.lnurl import MeltOutcomeAmbiguousError, raw_send_to_lnurl

MINT_URL = os.environ.get("E2E_MINT_URL", "http://127.0.0.1:3338")
FUNDED = 1024
PAYOUT = 100

pytestmark = [pytest.mark.requires_real_mint, pytest.mark.slow]


def _mint_reachable() -> bool:
    try:
        return httpx.get(f"{MINT_URL}/v1/info", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


if not _mint_reachable():
    pytest.skip(f"no Cashu mint at {MINT_URL}", allow_module_level=True)

install_cashu_httpx_shim()


async def _external_invoice(
    _callback: str, amount_msat: int
) -> tuple[str, dict[str, Any]]:
    """An invoice the mint did not issue, so it pays through its backend."""
    tags = Tags()
    tags.add(TagChar.payment_hash, os.urandom(32).hex())
    tags.add(TagChar.payment_secret, os.urandom(32).hex())
    tags.add(TagChar.description, "melt change e2e")
    tags.add(TagChar.expire_time, 3600)
    invoice = Bolt11(
        currency="bc",
        amount_msat=MilliSatoshi(amount_msat),
        date=int(time.time()),
        tags=tags,
    )
    return encode(invoice, os.urandom(32).hex()), {}


def _forget_cached_wallets() -> None:
    """Drop every in-memory wallet, as a process restart would."""
    routstr_wallet._wallets.clear()
    routstr_wallet._wallet_last_load.clear()
    routstr_wallet._wallet_last_mint_load.clear()
    routstr_wallet._wallet_mint_load_errors.clear()
    routstr_wallet._wallet_load_locks.clear()
    MintRateGuard._guards.clear()


@pytest.fixture(autouse=True)
def node_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The wallet database and the operation lock live under the cwd."""
    monkeypatch.chdir(tmp_path)
    _forget_cached_wallets()
    yield
    _forget_cached_wallets()


@pytest_asyncio.fixture(autouse=True)
async def node_database(tmp_path: Path) -> AsyncIterator[None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/routstr.db")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    with patch("routstr.core.db.engine", engine):
        yield
    await engine.dispose()


async def _spendable(wallet: Any) -> int:
    """Unreserved wallet value the mint still accepts."""
    await wallet.load_proofs(reload=True)
    proofs = [proof for proof in wallet.proofs if not proof.reserved]
    if not proofs:
        return 0
    states = await wallet.check_proof_state(proofs)
    assert all(state.unspent for state in states.states)
    return sum(proof.amount for proof in proofs)


async def _dispatch_payout_that_outlives_the_melt_call() -> str:
    """Fund one large proof and pay a small invoice the melt call times out on.

    Returns the melt quote id. The mint keeps paying after the request is gone.
    """
    wallet = await routstr_wallet.get_wallet(MINT_URL, "sat")
    quote = await wallet.request_mint(FUNDED)
    await wallet.mint(FUNDED, quote_id=quote.quote, split=[FUNDED])
    assert [proof.amount for proof in wallet.proofs] == [FUNDED]

    quote_ids: list[str] = []

    async def remember_quote(
        quote_id: str, _bolt11: str, _sent: int, _cost: int
    ) -> None:
        quote_ids.append(quote_id)

    melt = wallet.melt
    melt_returned = False

    async def observed_melt(*args: Any, **kwargs: Any) -> Any:
        nonlocal melt_returned
        response = await melt(*args, **kwargs)
        melt_returned = True
        return response

    with (
        patch.object(settings, "mint_operation_timeout_seconds", 1),
        patch.object(wallet, "melt", observed_melt),
        patch(
            "routstr.payment.lnurl.get_lnurl_data",
            AsyncMock(
                return_value={
                    "callback_url": "https://ln.test/cb",
                    "min_sendable": 1000,
                    "max_sendable": 10**12,
                }
            ),
        ),
        patch("routstr.payment.lnurl.get_lnurl_invoice", _external_invoice),
    ):
        async with routstr_wallet.wallet_operation_guard():
            try:
                await raw_send_to_lnurl(
                    wallet,
                    list(wallet.proofs),
                    "owner@ln.test",
                    "sat",
                    amount=PAYOUT,
                    on_melt_quote=remember_quote,
                )
            except MeltOutcomeAmbiguousError:
                pass

    assert not melt_returned, (
        "the mint answered the melt in time; this test needs the FakeWallet "
        "outgoing payment delay (FAKEWALLET_DELAY_OUTGOING_PAYMENT, default 3)"
    )
    assert len(quote_ids) == 1
    return quote_ids[0]


async def _reconcile_until_final(quote_id: str) -> str:
    state = "unknown"
    for _ in range(20):
        state = await routstr_wallet.check_bolt11_payment_status(
            MINT_URL, "sat", quote_id
        )
        if state in ("paid", "unpaid"):
            break
        await asyncio.sleep(1)
    return state


async def _mint_melt_quote(quote_id: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(f"{MINT_URL}/v1/melt/quote/bolt11/{quote_id}")
    response.raise_for_status()
    return dict(response.json())


async def test_change_is_recovered_when_payout_settles_after_melt_timeout() -> None:
    quote_id = await _dispatch_payout_that_outlives_the_melt_call()

    # The reconcile runs in a fresh process: nothing of the melt is in memory.
    _forget_cached_wallets()
    assert await _reconcile_until_final(quote_id) == "paid"

    mint_quote = await _mint_melt_quote(quote_id)
    signed_change = sum(int(item["amount"]) for item in mint_quote["change"])
    # 1024 in, 100 paid: all but the Lightning fee and the input fee comes back.
    assert signed_change >= FUNDED - PAYOUT - int(mint_quote["fee_reserve"]) - 1

    wallet = await routstr_wallet.get_wallet(MINT_URL, "sat", force_reload=True)
    assert await _spendable(wallet) == signed_change
    # The spent input is gone instead of lingering as a reserved row.
    assert sum(proof.amount for proof in wallet.proofs) == signed_change

    # A second reconcile, as after a retry or from another worker, adds nothing.
    assert await _reconcile_until_final(quote_id) == "paid"
    wallet = await routstr_wallet.get_wallet(MINT_URL, "sat", force_reload=True)
    assert await _spendable(wallet) == signed_change


async def _dispatch_payout_and_die() -> None:
    """Body of the child process: exit without cleanup while the mint pays."""
    from routstr.core import db

    async with db.engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    wallet = await routstr_wallet.get_wallet(MINT_URL, "sat")
    quote = await wallet.request_mint(FUNDED)
    await wallet.mint(FUNDED, quote_id=quote.quote, split=[FUNDED])

    async def die_soon(quote_id: str, _bolt11: str, _sent: int, _cost: int) -> None:
        Path("quote_id").write_text(quote_id)
        asyncio.get_running_loop().call_later(1, os._exit, 9)

    lnurl_data = {
        "callback_url": "https://ln.test/cb",
        "min_sendable": 1000,
        "max_sendable": 10**12,
    }
    with (
        patch(
            "routstr.payment.lnurl.get_lnurl_data", AsyncMock(return_value=lnurl_data)
        ),
        patch("routstr.payment.lnurl.get_lnurl_invoice", _external_invoice),
    ):
        async with routstr_wallet.wallet_operation_guard():
            await raw_send_to_lnurl(
                wallet,
                list(wallet.proofs),
                "owner@ln.test",
                "sat",
                amount=PAYOUT,
                on_melt_quote=die_soon,
            )


async def test_sweep_recovers_change_after_the_process_died_mid_melt(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[2]
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import asyncio, test_melt_change_recovery as t; "
            "asyncio.run(t._dispatch_payout_and_die())",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": f"{root}{os.pathsep}{root}/tests/e2e",
            "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/routstr.db",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert child.returncode == 9, child.stderr[-2000:]
    quote_id = Path("quote_id").read_text()

    for _ in range(20):
        mint_quote = await _mint_melt_quote(quote_id)
        if mint_quote["state"] == "PAID":
            break
        await asyncio.sleep(1)
    signed_change = sum(int(item["amount"]) for item in mint_quote["change"])
    assert signed_change > 0

    # Nobody asks about this quote: the periodic sweep alone has to find it.
    with patch("routstr.melt_change_sweep.MIN_RECORD_AGE_SECONDS", -1):
        await recover_settled_melts()
        await recover_settled_melts()

    wallet = await routstr_wallet.get_wallet(MINT_URL, "sat", force_reload=True)
    assert await _spendable(wallet) == signed_change
    assert sum(proof.amount for proof in wallet.proofs) == signed_change
