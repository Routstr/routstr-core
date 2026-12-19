"""NUT-08 change of a melt that settles outside ``Wallet.melt`` is not lost.

The wallet is the real cashu ``Wallet`` on its own SQLite files. The mint is an
in-process stand-in reached over the wallet's HTTP client: it signs with real
keys, hands out change for blank outputs only when a melt is paid, and answers
NUT-09 restore for every output it signed. That restore behaviour is what
Nutshell 0.20.0 does; ``tests/e2e/test_melt_change_recovery.py`` checks it
against a real mint.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from bolt11 import Bolt11, MilliSatoshi, TagChar, Tags, decode, encode
from cashu.core.base import MintKeyset, Proof
from cashu.core.crypto import b_dhke
from cashu.core.crypto.secp import PublicKey
from cashu.core.split import amount_split
from cashu.wallet.crud import bump_secret_derivation
from cashu.wallet.wallet import Wallet
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel

from routstr import wallet as routstr_wallet
from routstr.mint import MintRateGuard
from routstr.payment.lnurl import MeltOutcomeAmbiguousError, raw_send_to_lnurl

MINT_URL = "https://mint.test"
LIGHTNING_FEE = 1
FEE_RESERVE = 2
# A 100 sat payout budget pays a 98 sat invoice and keeps 2 sat as fee reserve.
# Melting one 1024 sat proof for it leaves 1024 - 98 - 1 as change.
PAYOUT = 100
INVOICE = PAYOUT - FEE_RESERVE
CHANGE = 1024 - INVOICE - LIGHTNING_FEE


def _invoice(amount_msat: int) -> str:
    tags = Tags()
    tags.add(TagChar.payment_hash, os.urandom(32).hex())
    tags.add(TagChar.payment_secret, os.urandom(32).hex())
    tags.add(TagChar.description, "melt change")
    tags.add(TagChar.expire_time, 3600)
    invoice = Bolt11(
        currency="bc",
        amount_msat=MilliSatoshi(amount_msat),
        date=int(time.time()),
        tags=tags,
    )
    return encode(invoice, os.urandom(32).hex())


class FakeMint:
    """A Cashu mint for one sat keyset with no input fee.

    ``melt_reply`` chooses what the wallet sees of a melt request:

    * ``"lost"``: the invoice is paid, but the response never arrives.
    * ``"pending"``: the mint answers pending; ``settle`` or ``fail`` ends it.
    """

    def __init__(self, melt_reply: str) -> None:
        self.melt_reply = melt_reply
        self.keyset = MintKeyset(
            seed="melt-change",
            derivation_path="m/0'/0'/0'",
            unit="sat",
            version="0.21.0",
            input_fee_ppk=0,
        )
        self.quotes: dict[str, dict[str, Any]] = {}
        self.melts: dict[str, dict[str, Any]] = {}
        self.signatures: dict[str, dict[str, Any]] = {}
        self.spent: set[str] = set()
        self.pending: set[str] = set()

    def issue(self, amount: int) -> Proof:
        secret = os.urandom(16).hex()
        signature = (
            b_dhke.hash_to_curve(secret.encode()) * self.keyset.private_keys[amount]
        )  # type: ignore[operator]
        return Proof(
            id=self.keyset.id,
            amount=amount,
            secret=secret,
            C=signature.format().hex(),
        )

    def honours(self, proof: Proof) -> bool:
        """Whether the mint would accept this proof as an input right now."""
        return proof.Y not in self.spent | self.pending and b_dhke.verify(
            self.keyset.private_keys[proof.amount],
            PublicKey(bytes.fromhex(proof.C)),
            proof.secret,
        )

    def change_signed(self, quote_id: str) -> int:
        return sum(int(item["amount"]) for item in self.quotes[quote_id]["change"])

    def settle(self, quote_id: str) -> None:
        melt = self.melts[quote_id]
        quote = self.quotes[quote_id]
        self.pending -= melt["ys"]
        self.spent |= melt["ys"]
        overpaid = melt["inputs_total"] - quote["amount"] - LIGHTNING_FEE
        for amount, output in zip(amount_split(overpaid), melt["outputs"]):
            blinded, e, s = b_dhke.step2_bob(
                PublicKey(bytes.fromhex(output["B_"])),
                self.keyset.private_keys[amount],
            )
            signature = {
                "id": self.keyset.id,
                "amount": amount,
                "C_": blinded.format().hex(),
                "dleq": {"e": e.to_hex(), "s": s.to_hex()},
            }
            self.signatures[output["B_"]] = signature
            quote["change"].append(signature)
        quote["state"] = "PAID"

    def fail(self, quote_id: str) -> None:
        self.pending -= self.melts[quote_id]["ys"]
        self.quotes[quote_id]["state"] = "UNPAID"

    def _keys(self) -> dict[str, Any]:
        public_keys = self.keyset.public_keys or {}
        return {
            "keysets": [
                {
                    "id": self.keyset.id,
                    "unit": "sat",
                    "active": True,
                    "input_fee_ppk": 0,
                    "keys": {
                        str(amount): key.format().hex()
                        for amount, key in public_keys.items()
                    },
                }
            ]
        }

    def _melt(self, body: dict[str, Any]) -> httpx.Response:
        quote = self.quotes[body["quote"]]
        inputs = [Proof(**item) for item in body["inputs"]]
        if quote["state"] != "UNPAID" or not all(self.honours(p) for p in inputs):
            return httpx.Response(400, json={"detail": "melt rejected", "code": 11000})
        self.melts[quote["quote"]] = {
            "ys": {proof.Y for proof in inputs},
            "inputs_total": sum(proof.amount for proof in inputs),
            "outputs": body.get("outputs") or [],
        }
        self.pending |= {proof.Y for proof in inputs}
        quote["state"] = "PENDING"
        if self.melt_reply == "lost":
            self.settle(quote["quote"])
            raise httpx.ReadError("connection closed before the melt response")
        return httpx.Response(200, json=quote)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/v1/info":
            return httpx.Response(
                200, json={"name": "fake", "version": "Fake/0.1", "nuts": {}}
            )
        if path == "/v1/keysets":
            keysets = [
                {key: value for key, value in keyset.items() if key != "keys"}
                for keyset in self._keys()["keysets"]
            ]
            return httpx.Response(200, json={"keysets": keysets})
        if path.startswith("/v1/keys"):
            return httpx.Response(200, json=self._keys())
        if path == "/v1/melt/quote/bolt11":
            quote = {
                "quote": os.urandom(8).hex(),
                "amount": int(decode(body["request"]).amount_msat or 0) // 1000,
                "unit": "sat",
                "method": "bolt11",
                "request": body["request"],
                "fee_reserve": FEE_RESERVE,
                "state": "UNPAID",
                "expiry": int(time.time()) + 3600,
                "change": [],
            }
            self.quotes[quote["quote"]] = quote
            return httpx.Response(200, json=quote)
        if path.startswith("/v1/melt/quote/bolt11/"):
            return httpx.Response(200, json=self.quotes[path.rsplit("/", 1)[-1]])
        if path == "/v1/melt/bolt11":
            return self._melt(body)
        if path == "/v1/restore":
            signed = [o for o in body["outputs"] if o["B_"] in self.signatures]
            return httpx.Response(
                200,
                json={
                    "outputs": signed,
                    "signatures": [self.signatures[o["B_"]] for o in signed],
                },
            )
        if path == "/v1/checkstate":
            states = [
                {
                    "Y": y,
                    "state": "SPENT"
                    if y in self.spent
                    else "PENDING"
                    if y in self.pending
                    else "UNSPENT",
                }
                for y in body["Ys"]
            ]
            return httpx.Response(200, json={"states": states})
        return httpx.Response(404, json={"detail": f"no route for {path}"})


class _MintHttpx:
    """``httpx`` as cashu's mint client sees it, with every request faked."""

    def __init__(self, mint: FakeMint) -> None:
        self._mint = mint

    def AsyncClient(self, **kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self._mint.handle),
            base_url=kwargs["base_url"],
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(httpx, name)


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
    _forget_cached_wallets()
    yield
    _forget_cached_wallets()


@asynccontextmanager
async def node_process(mint: FakeMint) -> AsyncIterator[Wallet]:
    """One process lifetime: nothing is in memory but what the files hold."""
    _forget_cached_wallets()
    engine = create_async_engine(f"sqlite+aiosqlite:///{Path.cwd()}/routstr.db")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    with (
        patch("routstr.core.db.engine", engine),
        patch("cashu.wallet.v1_api.httpx", _MintHttpx(mint)),
    ):
        yield await routstr_wallet.get_wallet(MINT_URL, "sat")
    await engine.dispose()


async def _fund(wallet: Wallet, mint: FakeMint, amounts: list[int]) -> None:
    await wallet._store_proofs([mint.issue(amount) for amount in amounts])
    await wallet.load_proofs(reload=True)


async def _spendable(mint: FakeMint) -> int:
    """Unreserved value in the stored wallet that the mint still honours."""
    wallet = await routstr_wallet.get_wallet(MINT_URL, "sat", force_reload=True)
    proofs = [proof for proof in wallet.proofs if not proof.reserved]
    assert len({proof.secret for proof in proofs}) == len(proofs)
    assert all(mint.honours(proof) for proof in proofs)
    return sum(proof.amount for proof in proofs)


async def _stored_total() -> int:
    """Everything the stored wallet still holds, reserved proofs included."""
    wallet = await routstr_wallet.get_wallet(MINT_URL, "sat", force_reload=True)
    return sum(proof.amount for proof in wallet.proofs)


async def _secret_counter(wallet: Wallet) -> int:
    return int(
        await bump_secret_derivation(
            db=wallet.db, keyset_id=wallet.keyset_id, skip=True
        )
    )


async def _pay_owner(wallet: Wallet, amount: int) -> tuple[str, int | None]:
    """Run an LNURL payout; returns the melt quote id and what it reported paid.

    The amount is ``None`` when the payout ended with an ambiguous outcome.
    """
    quote_ids: list[str] = []

    async def remember_quote(quote_id: str, _bolt11: str) -> None:
        quote_ids.append(quote_id)

    async def lnurl_invoice(
        _callback: str, amount_msat: int
    ) -> tuple[str, dict[str, Any]]:
        return _invoice(amount_msat), {}

    paid: int | None = None
    with (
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
        patch("routstr.payment.lnurl.get_lnurl_invoice", lnurl_invoice),
    ):
        async with routstr_wallet.wallet_operation_guard():
            try:
                paid = await raw_send_to_lnurl(
                    wallet,
                    list(wallet.proofs),
                    "owner@ln.test",
                    "sat",
                    amount=amount,
                    on_melt_quote=remember_quote,
                )
            except MeltOutcomeAmbiguousError:
                pass
    assert len(quote_ids) == 1
    return quote_ids[0], paid


async def test_change_is_stored_when_the_paid_melt_response_is_lost() -> None:
    mint = FakeMint(melt_reply="lost")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])

        quote_id, paid = await _pay_owner(wallet, PAYOUT)

        # The payout learns the payment from the quote, not from the melt call.
        assert paid == INVOICE * 1000
        assert mint.change_signed(quote_id) == CHANGE

    async with node_process(mint):
        assert await _spendable(mint) == CHANGE
        # The spent input is gone instead of lingering as a reserved row.
        assert await _stored_total() == CHANGE


async def test_change_is_recovered_by_a_reconcile_after_restart() -> None:
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, paid = await _pay_owner(wallet, PAYOUT)
        assert paid is None
        counter = await _secret_counter(wallet)

    mint.settle(quote_id)

    async with node_process(mint) as wallet:
        status = await routstr_wallet.check_bolt11_payment_status(
            MINT_URL, "sat", quote_id
        )
        assert status == "paid"
        assert await _spendable(mint) == CHANGE
        assert await _stored_total() == CHANGE
        assert await _secret_counter(wallet) == counter

    # Another worker, or a retry, reconciles the same quote again.
    async with node_process(mint) as wallet:
        status = await routstr_wallet.check_bolt11_payment_status(
            MINT_URL, "sat", quote_id
        )
        assert status == "paid"
        assert await _spendable(mint) == CHANGE
        assert await _stored_total() == CHANGE
        assert await _secret_counter(wallet) == counter


async def test_recovery_interrupted_before_its_record_is_dropped_adds_nothing() -> None:
    from sqlmodel import select

    from routstr.core.db import MeltChangeOutputs, create_session

    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        async with create_session() as session:
            record = (await session.exec(select(MeltChangeOutputs))).one()
        mint.settle(quote_id)
        await routstr_wallet.check_bolt11_payment_status(MINT_URL, "sat", quote_id)
        assert await _spendable(mint) == CHANGE

        # As if the process died after storing the change.
        async with create_session() as session:
            session.add(MeltChangeOutputs(**record.model_dump()))
            await session.commit()

    async with node_process(mint):
        await routstr_wallet.check_bolt11_payment_status(MINT_URL, "sat", quote_id)
        assert await _spendable(mint) == CHANGE
        assert await _stored_total() == CHANGE


async def test_unpaid_quote_restores_nothing_and_releases_its_inputs() -> None:
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, paid = await _pay_owner(wallet, PAYOUT)
        assert paid is None
        assert await _spendable(mint) == 0

    mint.fail(quote_id)

    async with node_process(mint):
        status = await routstr_wallet.check_bolt11_payment_status(
            MINT_URL, "sat", quote_id
        )
        assert status == "unpaid"
        assert mint.change_signed(quote_id) == 0
        assert await _spendable(mint) == 1024
        assert await _stored_total() == 1024


async def test_bolt11_payment_change_is_recovered_by_a_reconcile() -> None:
    mint = FakeMint(melt_reply="pending")
    invoice = _invoice(100_000)
    async with node_process(mint) as wallet:
        # Exactly the invoice plus the fee reserve, so nothing has to be split.
        await _fund(wallet, mint, [64, 32, 4, 2])
        plan = routstr_wallet.Bolt11PaymentPlan(
            invoice=invoice,
            wallet=wallet,
            proofs=list(wallet.proofs),
            quote=await wallet.melt_quote(invoice),
            mint_url=MINT_URL,
            unit="sat",
        )
        with pytest.raises(routstr_wallet.Bolt11PaymentAmbiguous):
            await routstr_wallet.execute_bolt11_payment(plan)

    mint.settle(plan.quote.quote)

    async with node_process(mint):
        status = await routstr_wallet.check_bolt11_payment_status(
            MINT_URL, "sat", plan.quote.quote
        )
        assert status == "paid"
        # The unused part of the fee reserve comes back.
        assert await _spendable(mint) == FEE_RESERVE - LIGHTNING_FEE
        assert await _stored_total() == FEE_RESERVE - LIGHTNING_FEE
