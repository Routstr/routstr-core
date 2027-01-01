"""Sends and proof scans of a many-coin wallet against a real Cashu mint.

A send must hand out a token worth exactly the requested amount, whether the
coins add up to it or have to be swapped first. A scan must drop the proofs the
mint reports as spent from the wallet database and leave pending and unspent
ones alone.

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
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from bolt11 import Bolt11, MilliSatoshi, TagChar, Tags, encode
from cashu.wallet.crud import get_proofs
from cashu.wallet.wallet import Wallet as CashuWallet

from routstr import wallet as routstr_wallet
from routstr.cashu_compat import install_cashu_httpx_shim
from routstr.core.settings import settings
from routstr.mint import MintRateGuard

MINT_URL = os.environ.get("E2E_MINT_URL", "http://127.0.0.1:3338")

pytestmark = [pytest.mark.requires_real_mint, pytest.mark.slow]


def _mint_reachable() -> bool:
    try:
        return httpx.get(f"{MINT_URL}/v1/info", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


if not _mint_reachable():
    pytest.skip(f"no Cashu mint at {MINT_URL}", allow_module_level=True)

install_cashu_httpx_shim()


def _forget_cached_wallets() -> None:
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
    monkeypatch.setattr(settings, "primary_mint", MINT_URL)
    monkeypatch.setattr(settings, "cashu_mints", [MINT_URL])
    _forget_cached_wallets()
    yield
    _forget_cached_wallets()


async def _node_wallet(coins: list[int]) -> Any:
    """The node's wallet, funded with exactly these coins."""
    wallet = await routstr_wallet.get_wallet(MINT_URL, "sat")
    for start in range(0, len(coins), 1000):  # the mint's output limit
        split = coins[start : start + 1000]
        quote = await wallet.request_mint(sum(split))
        await wallet.mint(sum(split), quote_id=quote.quote, split=split)
    return wallet


async def _other_wallet(directory: Path) -> Any:
    wallet = await CashuWallet.with_db(MINT_URL, db=str(directory), unit="sat")
    await wallet.load_mint()
    return wallet


async def _unreserved(wallet: Any) -> int:
    rows = await get_proofs(db=wallet.db)
    return sum(proof.amount for proof in rows if not proof.reserved)


@pytest.mark.parametrize(
    ("coins", "amount", "swaps"),
    [([1, 2, 4] * 700, 1501, False), ([16] * 1100, 90, True)],
    ids=["exact", "swapped"],
)
async def test_token_from_many_coins_is_worth_the_exact_amount(
    tmp_path: Path, coins: list[int], amount: int, swaps: bool
) -> None:
    node = await _node_wallet(coins)
    before = {proof.secret for proof in node.proofs}

    sent, token = await routstr_wallet.send(amount, "sat", MINT_URL)
    assert sent == amount

    receiver = await _other_wallet(tmp_path / "receiver")
    proofs = routstr_wallet.deserialize_token_from_string(token).proofs
    await receiver._expand_short_keyset_ids(proofs)
    assert sum(proof.amount for proof in proofs) == amount
    assert {proof.secret for proof in proofs}.isdisjoint(before) is swaps
    await receiver.split(proofs, 0)
    assert receiver.available_balance.amount == (
        amount - receiver.get_fees_for_proofs(proofs)
    )

    # The node pays the amount and, only if it had to swap, the swap's input fee.
    used = await get_proofs(db=node.db, table="proofs_used")
    assert bool(used) is swaps
    swap_fee = node.get_fees_for_proofs(used)
    assert await _unreserved(node) == sum(coins) - amount - swap_fee


async def _external_invoice(amount: int) -> str:
    """An invoice the mint did not issue, so it pays through its backend."""
    tags = Tags()
    tags.add(TagChar.payment_hash, os.urandom(32).hex())
    tags.add(TagChar.payment_secret, os.urandom(32).hex())
    tags.add(TagChar.description, "many coins e2e")
    tags.add(TagChar.expire_time, 3600)
    invoice = Bolt11(
        currency="bc",
        amount_msat=MilliSatoshi(amount * 1000),
        date=int(time.time()),
        tags=tags,
    )
    return encode(invoice, os.urandom(32).hex())


async def test_scan_drops_only_the_proofs_the_mint_reports_spent(
    tmp_path: Path,
) -> None:
    node = await _node_wallet([1] * 60 + [64, 128])
    ones = [proof for proof in node.proofs if proof.amount == 1]
    spent, unspent = ones[:40], ones[40:]
    pending = [proof for proof in node.proofs if proof.amount == 64]
    unspent += [proof for proof in node.proofs if proof.amount == 128]

    # Spend coins without the node noticing, as a lost swap response does.
    other = await _other_wallet(tmp_path / "other")
    await other.split([proof.model_copy() for proof in spent], 0)
    quote = await other.melt_quote(await _external_invoice(32))
    melt = asyncio.create_task(
        other.melt(
            [proof.model_copy() for proof in pending],
            quote.request,
            quote.fee_reserve,
            quote.quote,
        )
    )
    while not (await node.check_proof_state(pending)).states[0].pending:
        assert not melt.done(), "the test needs the FakeWallet payment delay"
        await asyncio.sleep(0.05)

    for _ in range(2):  # the repeat scans the same stale snapshot
        scanned = await routstr_wallet.slow_filter_spend_proofs(
            [*spent, *pending, *unspent], node
        )
        assert not melt.done(), "the test needs the FakeWallet payment delay"
        assert {p.secret for p in scanned} == {p.secret for p in unspent}
        rows = await get_proofs(db=node.db)
        left = {proof.secret for proof in [*pending, *unspent]}
        assert {proof.secret for proof in rows} == left
        assert {proof.secret for proof in node.proofs} == left
        assert not any(proof.reserved for proof in rows)
        used = await get_proofs(db=node.db, table="proofs_used")
        assert sorted(p.secret for p in used) == sorted(p.secret for p in spent)
    await melt
