"""Untrusted mints must never touch trusted wallet state, seed or disk space.

cashu updates proofs by secret and derivation counters by keyset id, with no
mint column, so these tests run the real library and real blind signatures.
"""

import asyncio
import json
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncGenerator
from unittest.mock import AsyncMock

import pytest
from cashu.core.base import (
    BlindedMessage,
    BlindedSignature,
    MintQuote,
    MintQuoteState,
    Proof,
    WalletKeyset,
)
from cashu.core.crypto import b_dhke
from cashu.core.crypto.keys import derive_keys, derive_keyset_id
from cashu.core.crypto.secp import PrivateKey, PublicKey
from cashu.core.models import PostMeltQuoteResponse
from cashu.core.nuts import nut20
from cashu.wallet.crud import (
    bump_secret_derivation,
    get_proofs,
    store_bolt11_mint_quote,
    store_keyset,
    store_proof,
)
from cashu.wallet.helpers import deserialize_token_from_string
from cashu.wallet.v1_api import LedgerAPI
from coincurve import PublicKeyXOnly
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from routstr import foreign_mint_swap as fms
from routstr import refund as refund_module
from routstr import wallet
from routstr.cashu_compat import install_cashu_mint_compat
from routstr.core import db
from routstr.core.db import CashuSwap
from routstr.core.settings import settings
from routstr.mint import MintRateGuard

TRUSTED = "https://trusted.example"
FOREIGN = "https://foreign.example"
AMOUNT = 11
QUOTE = "quote-1"


class Keyset:
    def __init__(self, seed: str) -> None:
        self.private = derive_keys(seed, "m/0'/0'/0'", [1, 2, 4, 8])
        self.public = {amount: key.public_key for amount, key in self.private.items()}
        self.id = derive_keyset_id(self.public)
        self.active = True

    def for_wallet(self, mint_url: str, keyset_id: str | None = None) -> WalletKeyset:
        return WalletKeyset(
            id=keyset_id or self.id,
            unit="sat",
            public_keys=self.public,
            mint_url=mint_url,
            active=self.active,
        )


TRUSTED_KEYS = Keyset("trusted-seed")


class FakeMint:
    """A foreign mint that signs for real and signs each quote only once."""

    def __init__(self) -> None:
        self.keysets = [Keyset("foreign-seed")]
        self.signed: dict[str, BlindedSignature] = {}
        self.issued = False
        self.lose_answer = False
        self.pubkey: str | None = None
        self.seen: set[str] = set()

    def sign(self, output: BlindedMessage) -> BlindedSignature:
        keyset = next(k for k in self.keysets if k.id == output.id)
        C_, _, _ = b_dhke.step2_bob(
            PublicKey(bytes.fromhex(output.B_)), keyset.private[output.amount]
        )
        return BlindedSignature(
            id=output.id, amount=output.amount, C_=C_.format().hex()
        )

    async def mint(
        self, outputs: list[BlindedMessage], quote: str, signature: str | None
    ) -> list[BlindedSignature]:
        if self.issued:
            raise Exception("Mint Error: quote already issued (Code: 20002)")
        if not next(k for k in self.keysets if k.id == outputs[0].id).active:
            raise Exception("Mint Error: keyset is inactive (Code: 12002)")
        if self.pubkey is not None:
            assert signature is not None
            assert nut20.verify_mint_quote(quote, outputs, self.pubkey, signature)
        self.issued = True
        self.signed = {output.B_: self.sign(output) for output in outputs}
        if self.lose_answer:
            raise Exception("Mint Error: lost (Code: 0)")
        return list(self.signed.values())

    async def restore(
        self, outputs: list[BlindedMessage]
    ) -> tuple[list[BlindedMessage], list[BlindedSignature]]:
        self.seen |= {output.B_ for output in outputs}
        found = [output for output in outputs if output.B_ in self.signed]
        return found, [self.signed[output.B_] for output in found]

    def check_token(self, token: str, amount: int = AMOUNT) -> list[Proof]:
        parsed = deserialize_token_from_string(token)
        assert (parsed.mint, parsed.amount) == (FOREIGN, amount)
        for proof in parsed.proofs:
            keyset = next(k for k in self.keysets if k.id.startswith(proof.id))
            assert b_dhke.verify(
                keyset.private[proof.amount],
                PublicKey(bytes.fromhex(proof.C)),
                proof.secret,
            )
        return parsed.proofs


@pytest.fixture(autouse=True)
def wallet_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(settings, "primary_mint", TRUSTED)
    monkeypatch.setattr(settings, "cashu_mints", [TRUSTED])
    monkeypatch.setattr(wallet, "_wallets", {})
    monkeypatch.setattr(wallet, "_wallet_load_locks", {})
    monkeypatch.setattr(wallet, "_WALLET_OPERATION_LOCK", tmp_path / "op.lock")
    monkeypatch.setattr(fms, "_foreign_slots", None)
    monkeypatch.setattr(MintRateGuard, "_guards", {}, raising=False)
    return scratch


@pytest.fixture(autouse=True)
async def swap_journal(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[None, None]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)

    @asynccontextmanager
    async def create_session() -> AsyncGenerator[AsyncSession, None]:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session

    monkeypatch.setattr(db, "create_session", create_session)
    yield
    await engine.dispose()


@pytest.fixture
def mint(monkeypatch: pytest.MonkeyPatch) -> FakeMint:
    fake = FakeMint()

    async def mint_(self: Any, outputs: Any, quote: str, signature: Any = None) -> Any:
        return await fake.mint(outputs, quote, signature)

    async def restore(self: Any, outputs: Any) -> Any:
        return await fake.restore(outputs)

    monkeypatch.setattr(LedgerAPI, "mint", mint_)
    monkeypatch.setattr(LedgerAPI, "restore_promises", restore)
    return fake


@asynccontextmanager
async def _open(mint: FakeMint) -> AsyncGenerator[wallet.Wallet, None]:
    """A throwaway wallet that has loaded the mint's keysets."""
    async with wallet.foreign_wallet(FOREIGN, "sat") as opened:
        for keyset in mint.keysets:
            await store_keyset(keyset.for_wallet(FOREIGN), db=opened.db)
        opened.keysets = {k.id: k.for_wallet(FOREIGN) for k in mint.keysets}
        await opened.activate_keyset()
        yield opened


async def _paid_refund(mint_outputs: str | None = None) -> CashuSwap:
    swap = CashuSwap(
        direction="out",
        status="melted",
        source_mint=TRUSTED,
        source_unit="sat",
        source_amount=AMOUNT + 2,
        destination_mint=FOREIGN,
        destination_unit="sat",
        destination_amount=AMOUNT,
        mint_quote_id=QUOTE,
        mint_outputs=mint_outputs,
    )
    await fms._save(swap)
    return swap


async def _new_refund(mint: FakeMint) -> CashuSwap:
    privkey, mint.pubkey = nut20.generate_keypair()
    async with _open(mint) as opened:
        return await _paid_refund(fms._new_refund_journal(opened, AMOUNT, privkey))


async def _claim(swap: CashuSwap) -> None:
    refund = db.Refund(
        api_key_hashed_key="k",
        amount_msats=(AMOUNT + 2) * 1000,
        unit="sat",
        mint_url=TRUSTED,
        method="cashu",
        destination=FOREIGN,
    )
    async with db.create_session() as session:
        session.add(refund)
        await session.commit()
    await fms._update(swap, refund_id=refund.id)


async def _stored(swap: CashuSwap) -> CashuSwap:
    stored = await fms._load_swap(swap.id)
    assert stored is not None
    return stored


async def _trusted_wallet() -> wallet.Wallet:
    """A trusted wallet holding one proof already handed out as a refund."""
    trusted = await wallet.get_wallet(TRUSTED, load=False)
    await store_keyset(TRUSTED_KEYS.for_wallet(TRUSTED), db=trusted.db)
    await bump_secret_derivation(db=trusted.db, keyset_id=TRUSTED_KEYS.id, by=3)
    proof = _handed_out()
    await store_proof(proof, db=trusted.db)
    await trusted.set_reserved_for_send([proof], reserved=True)

    async def loaded(mint_url: str, unit: str = "sat", **kwargs: Any) -> Any:
        assert mint_url == TRUSTED
        return trusted

    fms.get_wallet = loaded  # type: ignore[assignment]
    return trusted


@pytest.fixture(autouse=True)
def restore_get_wallet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fms, "get_wallet", fms.get_wallet)


def _handed_out() -> Proof:
    return Proof(
        id=TRUSTED_KEYS.id,
        amount=4,
        secret="refund-proof-secret",
        C=TRUSTED_KEYS.public[4].format().hex(),
    )


async def _trusted_state(trusted: wallet.Wallet) -> tuple[list[Any], int]:
    proofs = await get_proofs(db=trusted.db)
    counter = await bump_secret_derivation(
        db=trusted.db, keyset_id=TRUSTED_KEYS.id, skip=True
    )
    return [(p.secret, bool(p.reserved), p.melt_id) for p in proofs], counter


# --- throwaway wallets --------------------------------------------------------


@pytest.mark.parametrize("fee_reserve", [0, 2])
async def test_failed_foreign_melt_leaves_trusted_refund_reserved(
    monkeypatch: pytest.MonkeyPatch, fee_reserve: int
) -> None:
    trusted = await _trusted_wallet()
    before = await _trusted_state(trusted)
    assert before == ([("refund-proof-secret", True, None)], 3)

    async def refused(*args: Any, **kwargs: Any) -> Any:
        raise Exception("Mint Error: Lightning payment unsuccessful. (Code: 20004)")

    monkeypatch.setattr(LedgerAPI, "melt", refused)
    async with wallet.foreign_wallet(FOREIGN, "sat") as mirror:
        # The hostile mint announces the trusted mint's own keyset.
        await store_keyset(TRUSTED_KEYS.for_wallet(FOREIGN), db=mirror.db)
        await mirror.load_keysets_from_db()
        await mirror.activate_keyset()
        with pytest.raises(Exception, match="could not pay invoice"):
            await mirror.melt(
                proofs=[_handed_out()],
                invoice="lnbc1",
                fee_reserve_sat=fee_reserve,
                quote_id="foreign-melt-quote",
            )

    assert await _trusted_state(trusted) == before


async def test_foreign_wallets_share_no_seed_and_leave_nothing(
    wallet_dir: Path,
) -> None:
    trusted = await _trusted_wallet()
    async with (
        wallet.foreign_wallet(FOREIGN, "sat") as one,
        wallet.foreign_wallet(FOREIGN, "sat") as two,
    ):
        assert len({one.seed, two.seed, trusted.seed}) == 3
        directories = list(wallet_dir.iterdir())
        assert len(directories) == 2
        assert all(d.stat().st_mode & 0o077 == 0 for d in directories)
    assert list(wallet_dir.iterdir()) == []

    with pytest.raises(RuntimeError, match="boom"):
        async with wallet.foreign_wallet(FOREIGN, "sat"):
            raise RuntimeError("boom")
    assert list(wallet_dir.iterdir()) == []


# --- refunds ------------------------------------------------------------------


async def test_refund_is_minted_from_the_journal_which_is_then_cleared(
    mint: FakeMint,
) -> None:
    swap = await _new_refund(mint)
    journaled = json.loads(str(swap.mint_outputs))["attempts"][0]["outputs"]

    async with _open(mint) as later:
        token = await fms._issue_refund_token(swap, later)

    secrets = {proof.secret for proof in mint.check_token(token)}
    assert secrets == {secret for _, secret, _ in journaled}
    stored = await _stored(swap)
    assert (stored.status, stored.token, stored.mint_outputs) == ("issued", token, None)


async def test_refund_signed_with_the_answer_lost_is_restored(mint: FakeMint) -> None:
    swap = await _new_refund(mint)
    mint.lose_answer = True

    async def no_restore(self: Any, outputs: Any) -> Any:
        raise Exception("Mint Error: down (Code: 0)")

    with pytest.MonkeyPatch.context() as crash:
        crash.setattr(LedgerAPI, "restore_promises", no_restore)
        with pytest.raises(Exception, match="lost"):
            async with _open(mint) as first:
                await fms._issue_refund_token(swap, first)
    assert (await _stored(swap)).status == "melted"

    async with _open(mint) as later:
        mint.check_token(await fms._issue_refund_token(await _stored(swap), later))


async def test_refund_survives_a_keyset_rotation(mint: FakeMint) -> None:
    swap = await _new_refund(mint)
    mint.keysets[0].active = False
    mint.keysets.append(Keyset("rotated-seed"))
    mint.lose_answer = True

    async with _open(mint) as later:
        with pytest.raises(Exception, match="lost"):
            await fms._issue_refund_token(swap, later)
    stored = await _stored(swap)
    assert len(json.loads(str(stored.mint_outputs))["attempts"]) == 2

    async with _open(mint) as later:
        mint.check_token(await fms._issue_refund_token(stored, later))


async def test_rejected_mint_on_an_active_keyset_keeps_the_journal(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    swap = await _new_refund(mint)
    before = swap.mint_outputs

    async def refuse(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise Exception("Mint Error: maintenance (Code: 0)")

    monkeypatch.setattr(LedgerAPI, "mint", refuse)
    async with _open(mint) as later:
        with pytest.raises(Exception, match="maintenance"):
            await fms._issue_refund_token(swap, later)

    stored = await _stored(swap)
    assert (stored.status, stored.mint_outputs) == ("melted", before)


async def test_refund_with_a_wrong_signed_amount_is_not_issued(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    swap = await _new_refund(mint)

    async def short(self: Any, outputs: Any, quote: str, signature: Any = None) -> Any:
        return [mint.sign(output) for output in outputs[:-1]]

    monkeypatch.setattr(LedgerAPI, "mint", short)
    async with _open(mint) as later:
        with pytest.raises(wallet.ForeignMintSwapError, match="different amount"):
            await fms._issue_refund_token(swap, later)
    assert (await _stored(swap)).status == "melted"


# --- refunds an older release started on the shared database ------------------


async def _legacy_refund(mint: FakeMint, trusted: wallet.Wallet) -> CashuSwap:
    privkey, mint.pubkey = nut20.generate_keypair()
    await store_keyset(mint.keysets[0].for_wallet(FOREIGN), db=trusted.db)
    await bump_secret_derivation(db=trusted.db, keyset_id=mint.keysets[0].id, by=7)
    await _store_quote(trusted, FOREIGN, privkey)
    return await _paid_refund()


async def _store_quote(trusted: wallet.Wallet, mint_url: str, privkey: str) -> None:
    await store_bolt11_mint_quote(
        db=trusted.db,
        quote=MintQuote(
            quote=QUOTE,
            method="bolt11",
            request="lnbc1",
            checking_id="",
            unit="sat",
            amount=AMOUNT,
            state=MintQuoteState.paid,
            mint=mint_url,
            privkey=privkey,
        ),
    )


async def _legacy_outputs(trusted: wallet.Wallet, keyset_id: str) -> Any:
    amounts = [1, 2, 8]
    old_secrets, rs, _ = await trusted.generate_secrets_from_to(7, 9, keyset_id)
    outputs, _ = trusted._construct_outputs(amounts, old_secrets, rs, keyset_id)
    return outputs, old_secrets


async def test_unsigned_legacy_refund_is_minted_without_the_trusted_seed(
    mint: FakeMint,
) -> None:
    trusted = await _trusted_wallet()
    swap = await _legacy_refund(mint, trusted)
    _, old_secrets = await _legacy_outputs(trusted, mint.keysets[0].id)

    async with _open(mint) as opened:
        assert opened.seed != trusted.seed
        token = await fms._issue_refund_token(swap, opened)

    assert not {p.secret for p in mint.check_token(token)} & set(old_secrets)
    assert mint.seen == set()


async def test_signed_legacy_refund_is_restored(mint: FakeMint) -> None:
    trusted = await _trusted_wallet()
    before = await _trusted_state(trusted)
    swap = await _legacy_refund(mint, trusted)
    outputs, old_secrets = await _legacy_outputs(trusted, mint.keysets[0].id)
    mint.signed = {output.B_: mint.sign(output) for output in outputs}
    mint.issued = True

    async with _open(mint) as opened:
        token = await fms._issue_refund_token(swap, opened)

    assert {p.secret for p in mint.check_token(token)} == set(old_secrets)
    assert await _trusted_state(trusted) == before


async def test_legacy_refund_stored_before_the_crash_is_reused(mint: FakeMint) -> None:
    trusted = await _trusted_wallet()
    swap = await _legacy_refund(mint, trusted)
    keyset = mint.keysets[0]
    outputs, old_secrets = await _legacy_outputs(trusted, keyset.id)
    _, rs, _ = await trusted.generate_secrets_from_to(7, 9, keyset.id)
    for output, secret, r in zip(outputs, old_secrets, rs):
        C_ = PublicKey(bytes.fromhex(mint.sign(output).C_))
        C = b_dhke.step3_alice(C_, r, keyset.public[output.amount])
        proof = Proof(
            id=keyset.id, amount=output.amount, secret=secret, C=C.format().hex()
        )
        proof.mint_id = QUOTE
        await store_proof(proof, db=trusted.db)
    # Another mint's proofs under the same, mint-chosen, quote id.
    stolen = _handed_out()
    stolen.secret, stolen.mint_id = "trusted-proof", QUOTE
    await store_proof(stolen, db=trusted.db)
    mint.issued = True

    async with _open(mint) as opened:
        token = await fms._issue_refund_token(swap, opened)

    assert {p.secret for p in mint.check_token(token)} == set(old_secrets)
    # Handed out, so the node must not count them as its own any more.
    stored = await get_proofs(db=trusted.db, id=keyset.id)
    assert len(stored) == 3 and all(proof.reserved for proof in stored)


async def test_legacy_restore_never_offers_a_trusted_derivation_path(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cashu reduces keyset ids modulo 2^31-1, so a different id can collide."""
    trusted = await _trusted_wallet()
    clash = f"{int(TRUSTED_KEYS.id, 16) + (2**31 - 1):016x}"
    assert clash != TRUSTED_KEYS.id
    real = await trusted.generate_determinstic_secret(7, TRUSTED_KEYS.id)
    assert real[:2] == (await trusted.generate_determinstic_secret(7, clash))[:2]

    mint.keysets[0].id = clash
    swap = await _legacy_refund(mint, trusted)
    mint.issued = True
    async with _open(mint) as opened:
        with pytest.raises(Exception, match="already issued"):
            await fms._issue_refund_token(swap, opened)

    outputs, _ = await _legacy_outputs(trusted, clash)
    assert mint.seen and not mint.seen & {output.B_ for output in outputs}


async def test_legacy_refund_ignores_a_quote_key_of_another_mint(
    mint: FakeMint,
) -> None:
    trusted = await _trusted_wallet()
    trusted_key, _ = nut20.generate_keypair()
    await store_keyset(mint.keysets[0].for_wallet(FOREIGN), db=trusted.db)
    await _store_quote(trusted, TRUSTED, trusted_key)
    swap = await _paid_refund()

    async with _open(mint) as opened:
        with pytest.raises(wallet.SwapPendingError):
            await fms._issue_refund_token(swap, opened)
    assert (await _stored(swap)).mint_outputs is None


async def test_reconciler_skips_a_refund_finished_while_it_waited(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    swap = await _new_refund(mint)
    await _claim(swap)
    stale = await _stored(swap)
    await fms._update(swap, status="settled", token="done", mint_outputs=None)

    await fms._reconcile_out(stale, 0)

    stored = await _stored(swap)
    assert (stored.status, stored.token) == ("settled", "done")
    assert not mint.issued


# --- unusual mints, races and limits ------------------------------------------


async def test_reconciler_mints_on_a_mint_with_the_old_signature_format(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cdk-mintd 0.17 and Nutshell <0.20.2; the fallback reads the key from the db."""
    swap = await _new_refund(mint)

    async def old_mint(
        self: Any, outputs: Any, quote: str, signature: str | None = None
    ) -> Any:
        assert signature is not None and mint.pubkey is not None
        message = nut20.construct_message_legacy(quote, outputs)
        pubkey = PublicKeyXOnly(bytes.fromhex(mint.pubkey)[1:])
        if not pubkey.verify(bytes.fromhex(signature), message):
            raise Exception("Mint Error: signature invalid (Code: 20008)")
        return [mint.sign(output) for output in outputs]

    monkeypatch.setattr(LedgerAPI, "mint", old_mint)
    install_cashu_mint_compat()
    async with _open(mint) as later:
        mint.check_token(await fms._issue_refund_token(swap, later))


async def test_legacy_refund_is_found_for_another_spelling_of_the_mint_url(
    mint: FakeMint,
) -> None:
    trusted = await _trusted_wallet()
    swap = await _legacy_refund(mint, trusted)
    await fms._update(swap, destination_mint="https://FOREIGN.example/")
    outputs, old_secrets = await _legacy_outputs(trusted, mint.keysets[0].id)
    mint.signed = {output.B_: mint.sign(output) for output in outputs}
    mint.issued = True

    async with _open(mint) as opened:
        token = await fms._issue_refund_token(swap, opened)
    assert {p.secret for p in mint.check_token(token)} == set(old_secrets)


async def test_legacy_refund_without_its_quote_is_not_journaled(
    mint: FakeMint,
) -> None:
    await _trusted_wallet()
    swap = await _paid_refund()

    async with _open(mint) as opened:
        with pytest.raises(wallet.SwapPendingError):
            await fms._issue_refund_token(swap, opened)
    assert (await _stored(swap)).mint_outputs is None


async def test_two_legacy_refunds_never_share_outputs(mint: FakeMint) -> None:
    """Only the second was signed; the first must not be paid with its outputs."""
    trusted = await _trusted_wallet()
    second = await _legacy_refund(mint, trusted)
    outputs, old_secrets = await _legacy_outputs(trusted, mint.keysets[0].id)
    mint.signed = {output.B_: mint.sign(output) for output in outputs}
    first = await _paid_refund()

    async def down(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise Exception("Mint Error: maintenance (Code: 0)")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(LedgerAPI, "mint", down)
        async with _open(mint) as opened:
            with pytest.raises(Exception, match="maintenance"):
                await fms._issue_refund_token(first, opened)

    mint.issued = True
    async with _open(mint) as opened:
        token = await fms._issue_refund_token(second, opened)
    assert {p.secret for p in mint.check_token(token)} == set(old_secrets)
    third = await _paid_refund()
    async with _open(mint) as opened:
        with pytest.raises(Exception, match="already issued"):
            await fms._issue_refund_token(third, opened)


async def test_reconciler_mints_from_the_journal_as_stored_now(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    swap = await _new_refund(mint)
    await _claim(swap)
    stale = await _stored(swap)
    async with _open(mint) as opened:
        journal = json.loads(str(swap.mint_outputs))
        journal["attempts"].append(fms._new_refund_attempt(opened, AMOUNT))
    await fms._update(swap, mint_outputs=json.dumps(journal))
    seen: list[str] = []

    async def issue(swap: CashuSwap, dest_wallet: Any) -> str:
        seen.append(str(swap.mint_outputs))
        raise RuntimeError("stop")

    async def keysets(opened: Any, needed: set[str]) -> None:
        opened.keysets = {k.id: k.for_wallet(FOREIGN) for k in mint.keysets}

    monkeypatch.setattr(fms, "_issue_refund_token", issue)
    monkeypatch.setattr(fms, "_fetch_foreign_keysets", keysets)
    with pytest.raises(RuntimeError, match="stop"):
        await fms._reconcile_out(stale, 0)
    assert seen == [json.dumps(journal)]


async def test_attempts_are_capped_when_a_mint_keeps_retiring_keysets(
    mint: FakeMint,
) -> None:
    swap = await _new_refund(mint)
    for number in range(fms._MAX_REFUND_ATTEMPTS + 3):
        for keyset in mint.keysets:
            keyset.active = False
        mint.keysets.append(Keyset(f"rotated-{number}"))
        async with _open(mint) as opened:
            mint.keysets[-1].active = False
            with pytest.raises(Exception, match="inactive"):
                await fms._issue_refund_token(swap, opened)
    attempts = json.loads(str((await _stored(swap)).mint_outputs))["attempts"]
    assert len(attempts) == fms._MAX_REFUND_ATTEMPTS


async def test_retired_keyset_without_restore_support_still_pays(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    swap = await _new_refund(mint)
    mint.keysets[0].active = False
    mint.keysets.append(Keyset("rotated-seed"))

    async def unsupported(self: Any, outputs: Any) -> Any:
        raise Exception("The mint does not support POST /v1/restore")

    monkeypatch.setattr(LedgerAPI, "restore_promises", unsupported)
    async with _open(mint) as opened:
        mint.check_token(await fms._issue_refund_token(swap, opened))


async def test_change_of_a_melt_with_a_lost_answer_is_recovered(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[BlindedMessage] = []

    async def lost(
        self: Any, quote: str, proofs: Any, outputs: Any, **kwargs: Any
    ) -> Any:
        sent.extend(outputs)
        raise Exception("connection lost")

    monkeypatch.setattr(LedgerAPI, "melt", lost)
    async with _open(mint) as source:
        journal = await fms._change_journal(source, 4)
        proof = Proof(id=mint.keysets[0].id, amount=8, secret="s", C="02" + "11" * 32)
        with pytest.raises(Exception, match="lost"):
            await source.melt(
                proofs=[proof], invoice="lnbc1", fee_reserve_sat=4, quote_id="melt"
            )
    swap = CashuSwap(
        direction="in",
        status="ambiguous",
        source_mint=FOREIGN,
        source_unit="sat",
        source_amount=8,
        destination_mint=TRUSTED,
        destination_unit="sat",
        destination_amount=4,
        melt_quote_id="melt",
        mint_outputs=journal,
    )
    await fms._save(swap)
    assert len(sent) == 2
    change = []
    for output, amount in zip(sent, (1, 2)):
        output.amount = amount
        change.append(mint.sign(output))

    async def quote(opened: Any, quote_id: str) -> PostMeltQuoteResponse:
        return PostMeltQuoteResponse(
            quote=quote_id,
            amount=4,
            unit="sat",
            request="lnbc1",
            fee_reserve=4,
            state="PAID",
            expiry=None,
            change=change,
        )

    async def offline(opened: Any, needed: set[str]) -> None:
        raise AssertionError("recovery must not depend on another answer")

    async def finish(swap: CashuSwap, **kwargs: Any) -> int:
        await fms._update(swap, status="credited")
        return 0

    monkeypatch.setattr(fms, "_fetch_melt_quote", quote)
    monkeypatch.setattr(fms, "_fetch_foreign_keysets", offline)
    monkeypatch.setattr(fms, "_finish_swap_in", finish)
    await fms._reconcile_in(swap, swap.updated_at + 10_000)

    stored = await _stored(swap)
    assert (stored.status, stored.mint_outputs) == ("credited", None)
    mint.check_token(str(stored.change_token), amount=3)


async def test_only_needed_retired_keysets_are_fetched() -> None:
    current, used, unused = Keyset("a"), Keyset("b"), Keyset("c")
    used.active = unused.active = False
    fetched: list[str] = []

    async def one(keyset_id: str) -> WalletKeyset:
        fetched.append(keyset_id)
        return used.for_wallet(FOREIGN)

    async with wallet.foreign_wallet(FOREIGN, "sat") as opened:
        opened._get_keysets = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                SimpleNamespace(id=k.id, active=k.active, input_fee_ppk=100)
                for k in (current, used, unused)
            ]
        )
        opened._get_keys = AsyncMock(  # type: ignore[method-assign]
            return_value=[current.for_wallet(FOREIGN)]
        )
        opened._get_keyset = one  # type: ignore[method-assign,assignment]
        await fms._fetch_foreign_keysets(opened, {used.id[:14]})

        assert fetched == [used.id]
        assert {k: v.active for k, v in opened.keysets.items()} == {
            current.id: True,
            used.id: False,
        }
        assert opened.keysets[used.id].input_fee_ppk == 100


def test_only_abandoned_wallets_are_swept(wallet_dir: Path) -> None:
    old, live, other = (
        wallet_dir / name
        for name in ("routstr-foreign-old", "routstr-foreign-live", "unrelated")
    )
    for path in (old, live, other):
        path.mkdir()
    for path in (old, other):
        os.utime(path, (0, 0))

    wallet.remove_abandoned_foreign_wallets()

    assert sorted(wallet_dir.iterdir()) == sorted([live, other])


async def test_slow_pass_stops_and_leaves_the_rest_for_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for _ in range(3):
        await _paid_refund("{}")
    seen: list[str] = []

    async def slow(swap: CashuSwap, now: int) -> None:
        seen.append(swap.id)

    monkeypatch.setattr(fms, "RECONCILE_PASS_SECONDS", -1)
    monkeypatch.setattr(fms, "_reconcile_out", slow)
    assert await fms.reconcile_swaps_once() is True
    assert seen == []
    monkeypatch.setattr(fms, "RECONCILE_PASS_SECONDS", 60)
    assert await fms.reconcile_swaps_once() is False
    assert len(set(seen)) == 3


async def test_unknown_keyset_in_a_signature_does_not_contact_the_mint(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cashu would reload every keyset, with no deadline, and stall the reconciler."""
    loads = AsyncMock()
    monkeypatch.setattr(wallet.Wallet, "load_mint_keysets", loads)
    signature = BlindedSignature(id="00" * 8, amount=1, C_="02" + "11" * 32)
    async with _open(mint) as opened:
        with pytest.raises(wallet.ForeignMintSwapError, match="unknown keyset"):
            await fms._unblind(opened, [signature], ["s"], [PrivateKey()])
    loads.assert_not_awaited()


async def test_signed_refund_is_restored_when_no_keyset_is_active(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    swap = await _new_refund(mint)
    async with _open(mint) as opened:
        attempt = json.loads(str(swap.mint_outputs))["attempts"][0]
        outputs, _, _ = fms._blind(opened, attempt)
    mint.signed = {output.B_: mint.sign(output) for output in outputs}
    mint.issued = True
    mint.keysets[0].active = False
    await _claim(swap)

    async def keysets(opened: Any, needed: set[str]) -> None:
        opened.keysets = {k.id: k.for_wallet(FOREIGN) for k in mint.keysets}

    monkeypatch.setattr(fms, "_fetch_foreign_keysets", keysets)
    monkeypatch.setattr(refund_module, "settle", AsyncMock())
    monkeypatch.setattr(refund_module, "_record_cashu_payout", AsyncMock())
    await fms._reconcile_out(swap, 0)

    stored = await _stored(swap)
    assert stored.status == "settled"
    mint.check_token(str(stored.token))


async def test_legacy_attempts_do_not_use_up_the_attempt_cap(mint: FakeMint) -> None:
    swap = await _new_refund(mint)
    journal = json.loads(str(swap.mint_outputs))
    old = {**journal["attempts"][0], "legacy": True}
    journal["attempts"] = [old] * fms._MAX_REFUND_ATTEMPTS + journal["attempts"]
    await fms._update(swap, mint_outputs=json.dumps(journal))
    mint.keysets[0].active = False
    mint.keysets.append(Keyset("rotated-seed"))

    async with _open(mint) as opened:
        mint.check_token(await fms._issue_refund_token(swap, opened))


async def test_oversized_mint_values_are_not_stored(mint: FakeMint) -> None:
    async with _open(mint) as opened:
        journal = await fms._change_journal(opened, 4)
        assert journal is not None and len(journal) < fms._MAX_CHANGE_JOURNAL
        key = mint.keysets[0].public[1]
        opened.keysets[opened.keyset_id].public_keys = {n: key for n in range(1000)}
        assert await fms._change_journal(opened, 4) is None
    with pytest.raises(wallet.ForeignMintSwapError, match="oversized"):
        fms._check_quote_id(SimpleNamespace(quote="q" * 257))  # type: ignore[arg-type]

    swap = await _new_refund(mint)
    await fms._update(swap, status="failed", error="e" * 5000)
    stored = await _stored(swap)
    assert stored.mint_outputs is None and len(str(stored.error)) == fms._MAX_ERROR


async def test_restore_is_split_into_batches(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fms, "_RESTORE_BATCH", 2)
    sizes: list[int] = []

    async def restore(self: Any, outputs: Any) -> Any:
        sizes.append(len(outputs))
        return await mint.restore(outputs)

    monkeypatch.setattr(LedgerAPI, "restore_promises", restore)
    swap = await _new_refund(mint)
    async with _open(mint) as opened:
        attempt = json.loads(str(swap.mint_outputs))["attempts"][0]
        outputs, _, _ = fms._blind(opened, attempt)
        mint.signed = {output.B_: mint.sign(output) for output in outputs}
        mint.issued = True
        mint.check_token(await fms._issue_refund_token(swap, opened))
    assert len(sizes) > 1 and max(sizes) == 2 and sum(sizes) == len(outputs)


async def test_legacy_reconcile_does_not_ask_for_keysets_it_already_knows(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted = await _trusted_wallet()
    swap = await _legacy_refund(mint, trusted)
    outputs, old_secrets = await _legacy_outputs(trusted, mint.keysets[0].id)
    mint.signed = {output.B_: mint.sign(output) for output in outputs}
    mint.issued = True
    mint.keysets[0].active = False
    mint.keysets.append(Keyset("rotated-seed"))
    await _claim(swap)

    async def only_active(opened: Any, needed: set[str]) -> None:
        assert needed == set()
        current = mint.keysets[-1]
        opened.keysets[current.id] = current.for_wallet(FOREIGN)

    monkeypatch.setattr(fms, "_fetch_foreign_keysets", only_active)
    monkeypatch.setattr(refund_module, "settle", AsyncMock())
    monkeypatch.setattr(refund_module, "_record_cashu_payout", AsyncMock())
    await fms._reconcile_out(swap, 0)

    stored = await _stored(swap)
    assert stored.status == "settled"
    assert {p.secret for p in mint.check_token(str(stored.token))} == set(old_secrets)


async def test_secrets_of_a_paid_swap_survive_a_missing_owner(mint: FakeMint) -> None:
    refund = await _new_refund(mint)
    await fms._reconcile_out(refund, 0)
    inbound = CashuSwap(
        direction="in",
        status="minted",
        source_mint=FOREIGN,
        source_unit="sat",
        source_amount=8,
        destination_mint=TRUSTED,
        destination_unit="sat",
        destination_amount=4,
        api_key_hashed_key="pruned",
        mint_outputs="{}",
    )
    await fms._save(inbound)
    with pytest.raises(wallet.TokenConsumedError):
        await fms._finish_swap_in(inbound)

    for swap in (refund, inbound):
        stored = await _stored(swap)
        assert stored.status == "failed" and stored.mint_outputs is not None


async def test_reconciler_does_not_reopen_a_swap_that_settled_meanwhile(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    refund = await _new_refund(mint)
    await _claim(refund)
    await fms._update(refund, status="ambiguous")
    stale = await _stored(refund)

    async def settles_meanwhile(*args: Any) -> str:
        await fms._update(refund, status="settled", token="done")
        return "paid"

    monkeypatch.setattr(fms, "_check_bolt11_payment_status_locked", settles_meanwhile)
    await fms._reconcile_out(stale, stale.updated_at + 10_000)
    assert (await _stored(refund)).status == "settled"

    inbound = CashuSwap(
        direction="in",
        status="ambiguous",
        source_mint=FOREIGN,
        source_unit="sat",
        source_amount=8,
        destination_mint=TRUSTED,
        destination_unit="sat",
        destination_amount=4,
    )
    await fms._save(inbound)
    stale = await _stored(inbound)

    async def credited_meanwhile(swap: CashuSwap) -> tuple[str, None]:
        await fms._update(inbound, status="credited")
        return "paid", None

    finish = AsyncMock()
    monkeypatch.setattr(fms, "_source_melt_state", credited_meanwhile)
    monkeypatch.setattr(fms, "_finish_swap_in", finish)
    await fms._reconcile_in(stale, stale.updated_at + 10_000)
    assert (await _stored(inbound)).status == "credited"
    finish.assert_not_awaited()


@pytest.mark.parametrize("owner", ["this wallet", "another mint"])
@pytest.mark.parametrize(
    "recipient", ["existing", "bearer", "x-cashu", "before_credit"]
)
async def test_same_mint_interruption_restores_one_receipt(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch, recipient: str, owner: str
) -> None:
    from cashu.core.base import TokenV3, TokenV3Token
    from sqlmodel import select

    from routstr.deposits import Deposit

    trusted = await _trusted_wallet()
    await trusted.load_keysets_from_db()
    await trusted.activate_keyset()
    mint.keysets = [TRUSTED_KEYS]
    monkeypatch.setattr(wallet, "get_wallet", AsyncMock(return_value=trusted))
    monkeypatch.setattr(trusted, "load_mint_keysets", AsyncMock())
    proof = _handed_out()
    proof.secret = "incoming"
    # A refund that this wallet handed out earlier is paid back in, or another
    # mint's wallet holds a reserved coin with the same secret.
    kept = proof.model_copy(update={"derivation_path": "path", "mint_id": "quote"})
    if owner == "another mint":
        other = Keyset("other-seed")
        await store_keyset(other.for_wallet("https://other.example"), db=trusted.db)
        kept.id = other.id
    await store_proof(kept, db=trusted.db)
    await trusted.set_reserved_for_send([proof], reserved=True)
    token = TokenV3(
        token=[TokenV3Token(mint=TRUSTED, proofs=[proof])], _unit="sat"
    ).serialize()

    async def split(
        _: Any, inputs: list[Proof], outputs: list[BlindedMessage]
    ) -> list[BlindedSignature]:
        assert inputs[0].secret == "incoming"
        async with db.create_session() as session:
            row = (await session.exec(select(CashuSwap))).one()
            assert row.status == "redeeming" and row.mint_outputs
        mint.signed = {o.B_: mint.sign(o) for o in outputs}
        if recipient == "before_credit":
            return list(mint.signed.values())
        raise TimeoutError("lost")

    monkeypatch.setattr(LedgerAPI, "split", split)
    async with db.create_session() as session:
        key = db.ApiKey(
            hashed_key="buyer", refund_mint_url=TRUSTED, refund_currency="sat"
        )
        if recipient != "x-cashu":
            session.add(key)
            if recipient != "bearer":
                await session.commit()
        if recipient == "before_credit":
            with monkeypatch.context() as stopped:
                stopped.setattr(
                    wallet,
                    "_apply_credit_locked",
                    AsyncMock(side_effect=asyncio.CancelledError),
                )
                with pytest.raises(asyncio.CancelledError):
                    await wallet.credit_balance(token, key, session)
            assert await db.total_user_liability(session) == 4000
            assert (
                await db.user_liability_for_mint_and_unit(session, TRUSTED, "sat")
                == 4000
            )
        else:
            with pytest.raises(wallet.TokenConsumedError):
                if recipient == "x-cashu":
                    await wallet.recieve_token(
                        token, deposit=Deposit(token, request_id="r")
                    )
                else:
                    await wallet.credit_balance(token, key, session)
        await session.rollback()

    MintRateGuard._guards.clear()
    await trusted.generate_n_secrets(2)
    await fms.reconcile_swaps_once()
    await fms.reconcile_swaps_once()
    assert mint.seen == (set() if recipient == "before_credit" else set(mint.signed))
    if owner == "another mint":
        left = [p for p in await get_proofs(db=trusted.db) if p.secret == "incoming"]
        assert [(p.id, p.reserved) for p in left] == [(kept.id, True)]
        assert not await get_proofs(db=trusted.db, table="proofs_used")
    else:
        assert "incoming" not in {p.secret for p in await get_proofs(db=trusted.db)}
        (used,) = await get_proofs(db=trusted.db, table="proofs_used")
        assert (used.derivation_path, used.mint_id) == ("path", "quote")
    async with db.create_session() as session:
        tx = (await session.exec(select(db.CashuTransaction))).one()
        assert tx.amount == 4 and tx.token == token
        if recipient == "x-cashu":
            assert tx.request_id == "r" and tx.settlement == "pending"
        else:
            buyer = await session.get(db.ApiKey, "buyer")
            assert buyer is not None and buyer.balance == 4000
        assert await db.total_user_liability(session) == 4000


@pytest.mark.parametrize(
    "code, state, usable",
    [
        (10001, None, True),
        (11002, None, True),
        (12002, None, True),
        (11003, None, False),
        (None, "UNSPENT", True),
        (None, "PENDING", False),
        (None, "SPENT", False),
    ],
)
async def test_only_an_unspent_deposit_token_is_released(
    mint: FakeMint,
    monkeypatch: pytest.MonkeyPatch,
    code: int | None,
    state: str | None,
    usable: bool,
) -> None:
    from cashu.core.base import ProofSpentState, ProofState, TokenV3, TokenV3Token
    from cashu.core.models import PostCheckStateResponse
    from sqlmodel import select

    from routstr.mint import MintError

    trusted = await _trusted_wallet()
    await trusted.load_keysets_from_db()
    await trusted.activate_keyset()
    monkeypatch.setattr(wallet, "get_wallet", AsyncMock(return_value=trusted))
    monkeypatch.setattr(trusted, "load_mint_keysets", AsyncMock())
    proof = _handed_out()
    proof.secret = "incoming"
    token = TokenV3(
        token=[TokenV3Token(mint=TRUSTED, proofs=[proof])], _unit="sat"
    ).serialize()

    async def split(*_: Any) -> None:
        if state:
            raise TimeoutError("lost")
        raise MintError("refused", code)

    async def check(_: Any, proofs: list[Proof]) -> PostCheckStateResponse:
        return PostCheckStateResponse(
            states=[ProofState(Y=p.Y, state=ProofSpentState(state)) for p in proofs]
        )

    monkeypatch.setattr(LedgerAPI, "split", split)
    monkeypatch.setattr(LedgerAPI, "check_proof_state", check)

    async with db.create_session() as session:
        key = db.ApiKey(hashed_key="buyer")
        session.add(key)
        await session.commit()
        with pytest.raises(Exception) as raised:
            await wallet.credit_balance(token, key, session)
    assert isinstance(raised.value, wallet.TokenConsumedError) is not (
        usable and state is None
    )

    async def row() -> CashuSwap:
        async with db.create_session() as session:
            return (await session.exec(select(CashuSwap))).one()

    if state:
        MintRateGuard._guards.clear()
        await fms.reconcile_swaps_once()
        # The split could still be on its way to the mint.
        assert (await row()).status == "redeeming"
        await fms._update(await row(), created_at=0, claimed_at=None)
        await fms.reconcile_swaps_once()
    stored = await row()
    assert stored.status == ("failed" if usable else "redeeming")
    assert (stored.token_hash is None) is usable


async def test_inbound_mint_recovers_only_its_reserved_range(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted = await _trusted_wallet()
    await trusted.load_keysets_from_db()
    await trusted.activate_keyset()
    await _store_quote(trusted, TRUSTED, "")
    mint.keysets = [TRUSTED_KEYS]
    mint.lose_answer = True
    async with db.create_session() as session:
        session.add(db.ApiKey(hashed_key="buyer", balance=0))
        await session.commit()
    swap = CashuSwap(
        direction="in",
        status="melted",
        api_key_hashed_key="buyer",
        source_mint=FOREIGN,
        source_unit="sat",
        source_amount=12,
        destination_mint=TRUSTED,
        destination_unit="sat",
        destination_amount=AMOUNT,
        token="cashuAforeign",
        mint_quote_id=QUOTE,
    )
    await fms._save(swap)
    with pytest.raises(wallet.SwapPendingError):
        await fms._finish_swap_in(swap)
    assert mint.issued
    async with db.create_session() as session:
        assert await db.total_user_liability(session) == AMOUNT * 1000
        assert (
            await db.user_liability_for_mint_and_unit(session, TRUSTED, "sat")
            == AMOUNT * 1000
        )
    signed = set(mint.signed)
    secrets, rs, _ = await trusted.generate_n_secrets(3)
    unrelated, _ = trusted._construct_outputs([1, 2, 8], secrets, rs)
    assert signed.isdisjoint(o.B_ for o in unrelated)
    _, counter = await _trusted_state(trusted)
    monkeypatch.setattr(
        trusted, "get_spent_proofs_check_states_batched", AsyncMock(return_value=[])
    )
    await fms._finish_swap_in(await _stored(swap))
    assert mint.seen == signed
    assert (await _trusted_state(trusted))[1] == counter
    assert (await _stored(swap)).status == "credited"
    async with db.create_session() as session:
        buyer = await session.get(db.ApiKey, "buyer")
        assert buyer is not None and buyer.balance == AMOUNT * 1000
        assert await db.total_user_liability(session) == AMOUNT * 1000


@pytest.mark.parametrize("answer_lost", [False, True])
async def test_inbound_mint_survives_a_retired_keyset(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch, answer_lost: bool
) -> None:
    trusted = await _trusted_wallet()
    await trusted.load_keysets_from_db()
    await trusted.activate_keyset()
    await _store_quote(trusted, TRUSTED, "")
    old, new = Keyset("trusted-seed"), Keyset("rotated-seed")
    mint.keysets = [old, new]

    async def load_mint(**_: Any) -> None:
        for keyset in mint.keysets:
            trusted.keysets[keyset.id] = keyset.for_wallet(TRUSTED)
        await store_keyset(new.for_wallet(TRUSTED), db=trusted.db)
        await trusted.activate_keyset()

    monkeypatch.setattr(trusted, "load_mint", load_mint)
    monkeypatch.setattr(
        trusted, "get_spent_proofs_check_states_batched", AsyncMock(return_value=[])
    )
    async with db.create_session() as session:
        session.add(db.ApiKey(hashed_key="buyer", balance=0))
        await session.commit()
    swap = CashuSwap(
        direction="in",
        status="melted",
        api_key_hashed_key="buyer",
        source_mint=FOREIGN,
        source_unit="sat",
        source_amount=12,
        destination_mint=TRUSTED,
        destination_unit="sat",
        destination_amount=AMOUNT,
        token="cashuAforeign",
        mint_quote_id=QUOTE,
    )
    await fms._save(swap)
    if answer_lost:
        mint.lose_answer = True
        with pytest.raises(wallet.SwapPendingError):
            await fms._finish_swap_in(swap)
        mint_ = LedgerAPI.mint

        # This mint checks the keyset before it checks the quote.
        async def keyset_first(self: Any, outputs: Any, *args: Any) -> Any:
            if outputs[0].id == old.id:
                raise Exception("Mint Error: keyset is inactive (Code: 12002)")
            return await mint_(self, outputs, *args)

        monkeypatch.setattr(LedgerAPI, "mint", keyset_first)
    old.active = False

    await fms._finish_swap_in(await _stored(swap))

    assert (await _stored(swap)).status == "credited"
    minted = [p for p in await get_proofs(db=trusted.db) if p.mint_id == QUOTE]
    assert sum(p.amount for p in minted) == AMOUNT
    assert {p.id for p in minted} == {old.id if answer_lost else new.id}
    async with db.create_session() as session:
        buyer = await session.get(db.ApiKey, "buyer")
        assert buyer is not None and buyer.balance == AMOUNT * 1000


async def _paid_deposit() -> CashuSwap:
    swap = CashuSwap(
        direction="in",
        status="melted",
        source_mint=FOREIGN,
        source_unit="sat",
        source_amount=AMOUNT + 1,
        destination_mint=TRUSTED,
        destination_unit="sat",
        destination_amount=AMOUNT,
        mint_quote_id=QUOTE,
    )
    await fms._save(swap)
    return swap


@pytest.mark.asyncio
async def test_deposit_minted_before_a_crash_is_found_after_its_coins_are_handed_out(
    mint: FakeMint, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _open(mint) as opened:
        swap = await _paid_deposit()
        await fms._mint_with_recovery(opened, swap)
        minted = await get_proofs(db=opened.db, mint_id=QUOTE)
        assert sum(p.amount for p in minted) == AMOUNT
        await opened.set_reserved_for_send(minted, reserved=True)

        never = AsyncMock(side_effect=AssertionError("must not mint the quote twice"))
        monkeypatch.setattr(LedgerAPI, "mint", never)
        await fms._mint_with_recovery(opened, swap)

        # Loading every coin ever handed out stalls the node on each top-up.
        assert opened.proofs == []


@pytest.mark.asyncio
async def test_deposit_stored_but_not_linked_keeps_its_coins_as_they_are(
    mint: FakeMint,
) -> None:
    async with _open(mint) as opened:
        swap = await _paid_deposit()
        await fms._mint_with_recovery(opened, swap)
        spent, handed_out, *_ = minted = await get_proofs(db=opened.db, mint_id=QUOTE)
        async with opened.db.connect() as conn:
            await conn.execute("UPDATE proofs SET mint_id = NULL")
        await opened.set_reserved_for_send([handed_out], reserved=True)
        await opened.invalidate([spent])

        await fms._mint_with_recovery(opened, swap)

        linked = await get_proofs(db=opened.db, mint_id=QUOTE)
        assert {p.secret for p in linked} == {p.secret for p in minted} - {spent.secret}
        assert [p.secret for p in linked if p.reserved] == [handed_out.secret]
        assert len(await get_proofs(db=opened.db)) == len(linked)
