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
from sqlmodel import SQLModel, select

from routstr import wallet as routstr_wallet
from routstr.core.db import MeltChangeOutputs, create_session
from routstr.melt_change_sweep import (
    MIN_RECORD_AGE_SECONDS,
    UNPAID_RECORD_TTL_SECONDS,
    recover_settled_melts,
)
from routstr.mint import MintRateGuard
from routstr.payment.lnurl import (
    MeltOutcomeAmbiguousError,
    MeltUnpaidError,
    raw_send_to_lnurl,
)
from routstr.payment.melt_change import (
    UNSIGNED_CHANGE_TTL_SECONDS,
    recover_melt_change,
)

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

    * ``"paid"``: the invoice is paid and the response says so.
    * ``"lost"``: the invoice is paid, but the response never arrives.
    * ``"dropped"``: likewise, with the server closing the connection. httpx does
      not class that as a network error, so callers see a plain failure.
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
        self.rate_limited_melts = 0
        self.restore_down = False
        self.restore_reversed = False
        self.restore_supported = True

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
        if self.melt_reply == "paid":
            self.settle(quote["quote"])
        if self.melt_reply == "lost":
            self.settle(quote["quote"])
            raise httpx.ReadError("connection closed before the melt response")
        if self.melt_reply == "dropped":
            self.settle(quote["quote"])
            raise httpx.RemoteProtocolError("server disconnected")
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
            if self.rate_limited_melts:
                self.rate_limited_melts -= 1
                return httpx.Response(429, text="slow down", request=request)
            return self._melt(body)
        if path == "/v1/restore" and self.restore_supported:
            if self.restore_down:
                raise httpx.ConnectError("mint is down")
            signed = [o for o in body["outputs"] if o["B_"] in self.signatures]
            if self.restore_reversed:
                signed.reverse()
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

    async def remember_quote(
        quote_id: str, _bolt11: str, _sent: int, _cost: int
    ) -> None:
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


async def _honoured(mint: FakeMint) -> int:
    wallet = await routstr_wallet.get_wallet(MINT_URL, "sat", force_reload=True)
    return sum(proof.amount for proof in wallet.proofs if mint.honours(proof))


async def _records() -> list[MeltChangeOutputs]:
    async with create_session() as session:
        return list((await session.exec(select(MeltChangeOutputs))).all())


async def _age_records(seconds: int) -> None:
    async with create_session() as session:
        for record in (await session.exec(select(MeltChangeOutputs))).all():
            record.created_at -= seconds
            session.add(record)
        await session.commit()


async def test_change_is_recovered_when_the_melt_was_retried_after_a_429() -> None:
    """Each melt call derives new blank outputs; only the last ones are signed."""
    mint = FakeMint(melt_reply="lost")
    mint.rate_limited_melts = 1
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        with patch.object(MintRateGuard, "apply_rate_limit_cooldown", return_value=0.0):
            _, paid = await _pay_owner(wallet, PAYOUT)
        assert paid == INVOICE * 1000
    async with node_process(mint):
        assert await _spendable(mint) == CHANGE


async def test_failed_record_dispatches_nothing_and_releases_the_inputs() -> None:
    mint = FakeMint(melt_reply="lost")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        with (
            patch(
                "routstr.payment.lnurl.record_melt_change_outputs",
                AsyncMock(side_effect=RuntimeError("database is locked")),
            ),
            pytest.raises(MeltUnpaidError, match="nothing was sent"),
        ):
            await _pay_owner(wallet, PAYOUT)
        assert mint.melts == {}
        assert await _spendable(mint) == 1024


async def test_change_survives_an_early_unpaid_answer() -> None:
    """A mint can report a dispatched quote unpaid before it is paid."""
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        mint.quotes[quote_id]["state"] = "UNPAID"
        status = await routstr_wallet.check_bolt11_payment_status(
            MINT_URL, "sat", quote_id
        )
        assert status == "unpaid"

        mint.settle(quote_id)
        status = await routstr_wallet.check_bolt11_payment_status(
            MINT_URL, "sat", quote_id
        )
        assert status == "paid"
        assert await _honoured(mint) == CHANGE


async def test_sweep_retries_a_recovery_that_failed_after_the_payment() -> None:
    """The caller saw ``paid`` and never asks about this quote again."""
    mint = FakeMint(melt_reply="lost")
    mint.restore_down = True
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        _, paid = await _pay_owner(wallet, PAYOUT)
        assert paid == INVOICE * 1000
        await _age_records(MIN_RECORD_AGE_SECONDS + 1)

    async with node_process(mint):
        assert await _honoured(mint) == 0
        await recover_settled_melts()
        assert len(await _records()) == 1

    mint.restore_down = False
    async with node_process(mint):
        await recover_settled_melts()
        assert await _spendable(mint) == CHANGE
        assert await _stored_total() == CHANGE
        assert await _records() == []

        await recover_settled_melts()
        assert await _stored_total() == CHANGE


async def test_sweep_waits_for_a_pending_melt() -> None:
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        await _age_records(UNPAID_RECORD_TTL_SECONDS + 1)

        await recover_settled_melts()
        assert len(await _records()) == 1
        assert await _spendable(mint) == 0

        mint.settle(quote_id)
        await recover_settled_melts()
        assert await _spendable(mint) == CHANGE


async def test_sweep_drops_only_old_unpaid_records() -> None:
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        mint.fail(quote_id)

        await _age_records(MIN_RECORD_AGE_SECONDS + 1)
        await recover_settled_melts()
        assert len(await _records()) == 1

        await _age_records(UNPAID_RECORD_TTL_SECONDS)
        await recover_settled_melts()
        assert await _records() == []


async def test_change_is_stored_when_the_paid_melt_connection_is_dropped() -> None:
    mint = FakeMint(melt_reply="dropped")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        _, paid = await _pay_owner(wallet, PAYOUT)
        assert paid == INVOICE * 1000
        assert await _spendable(mint) == CHANGE
        assert await _stored_total() == CHANGE
        assert await _records() == []


async def test_ordinary_payout_needs_no_restore_from_the_mint() -> None:
    """Else a mint without NUT-09 leaves one record per payout, retried forever."""
    mint = FakeMint(melt_reply="paid")
    mint.restore_supported = False
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        _, paid = await _pay_owner(wallet, PAYOUT)
        assert paid == INVOICE * 1000
        assert await _spendable(mint) == CHANGE
        assert await _records() == []


async def test_change_restored_in_another_order_is_usable() -> None:
    """NUT-09 pairs signatures with the outputs in the answer, not in the request."""
    mint = FakeMint(melt_reply="dropped")
    mint.restore_reversed = True
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        await _pay_owner(wallet, PAYOUT)
        assert await _spendable(mint) == CHANGE
        assert await _records() == []


async def test_change_signed_after_the_quote_is_paid_is_recovered() -> None:
    """CDK commits the paid quote first and stores the change signatures later."""
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        mint.settle(quote_id)
        signatures, mint.signatures = mint.signatures, {}

        status = await routstr_wallet.check_bolt11_payment_status(
            MINT_URL, "sat", quote_id
        )
        assert status == "paid"
        assert await _stored_total() == 0

        mint.signatures = signatures
        await _age_records(MIN_RECORD_AGE_SECONDS + 1)
        await recover_settled_melts()
        assert await _spendable(mint) == CHANGE
        assert await _records() == []


async def _age_paid_seen_at(seconds: int) -> None:
    async with create_session() as session:
        for record in (await session.exec(select(MeltChangeOutputs))).all():
            assert record.paid_seen_at is not None
            record.paid_seen_at -= seconds
            session.add(record)
        await session.commit()


async def test_long_pending_melt_keeps_its_record_when_first_seen_paid() -> None:
    """The wait for change signatures starts at the payment, not the dispatch."""
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        await _age_records(UNSIGNED_CHANGE_TTL_SECONDS + 1)
        mint.settle(quote_id)
        signatures, mint.signatures = mint.signatures, {}

        await recover_settled_melts()
        assert len(await _records()) == 1

        mint.signatures = signatures
        await recover_settled_melts()
        assert await _spendable(mint) == CHANGE
        assert await _records() == []


async def test_paid_melt_without_change_expires_a_day_after_first_seen_paid() -> None:
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        await _age_records(MIN_RECORD_AGE_SECONDS + 1)
        await recover_settled_melts()
        assert (await _records())[0].paid_seen_at is None

        mint.settle(quote_id)
        mint.signatures = {}
        await recover_settled_melts()
        await _age_paid_seen_at(UNSIGNED_CHANGE_TTL_SECONDS - 60)
        # Seeing it paid again must not restart the wait.
        await recover_settled_melts()
        assert len(await _records()) == 1

        await _age_paid_seen_at(61)
        await recover_settled_melts()
        assert await _records() == []


async def test_recovery_finds_change_that_was_handed_out_since() -> None:
    """Coins sent in a token stay in the table as reserved."""
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        record = (await _records())[0]
        mint.settle(quote_id)
        await routstr_wallet.check_bolt11_payment_status(MINT_URL, "sat", quote_id)
        wallet = await routstr_wallet.get_wallet(MINT_URL, "sat", force_reload=True)
        await wallet.set_reserved_for_send(list(wallet.proofs), reserved=True)
        async with create_session() as session:
            session.add(MeltChangeOutputs(**record.model_dump()))
            await session.commit()

        # Missing them would store the same secrets twice, which fails and keeps
        # the record forever.
        await routstr_wallet.check_bolt11_payment_status(MINT_URL, "sat", quote_id)
        assert await _records() == []
        assert await _spendable(mint) == 0


async def test_recovery_does_not_build_the_other_coins_of_the_keyset() -> None:
    """Building a coin hashes to the curve on the event loop, and coins handed
    out in tokens are never removed."""
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        handed_out = [mint.issue(1) for _ in range(300)]
        await wallet._store_proofs(handed_out)
        await wallet.set_reserved_for_send(handed_out, reserved=True)
        mint.settle(quote_id)

        with patch(
            "cashu.core.base.hash_to_curve", wraps=b_dhke.hash_to_curve
        ) as hashed:
            await recover_melt_change(wallet, quote_id)
        assert hashed.call_count < len(handed_out)
        assert await _spendable(mint) == CHANGE


async def test_leftover_record_does_not_bring_back_spent_change() -> None:
    """The record outlived its recovery and the change was spent since."""
    mint = FakeMint(melt_reply="pending")
    async with node_process(mint) as wallet:
        await _fund(wallet, mint, [1024])
        quote_id, _ = await _pay_owner(wallet, PAYOUT)
        record = (await _records())[0]
        mint.settle(quote_id)
        await routstr_wallet.check_bolt11_payment_status(MINT_URL, "sat", quote_id)
        async with create_session() as session:
            session.add(MeltChangeOutputs(**record.model_dump()))
            await session.commit()
        wallet = await routstr_wallet.get_wallet(MINT_URL, "sat", force_reload=True)
        change = list(wallet.proofs)
        mint.spent |= {proof.Y for proof in change}
        await wallet.invalidate(change)

        # The mint goes away between the restore and the proof state check.
        with patch.object(
            wallet, "invalidate", AsyncMock(side_effect=RuntimeError("mint is down"))
        ):
            await routstr_wallet.check_bolt11_payment_status(MINT_URL, "sat", quote_id)
        assert await _stored_total() == 0
