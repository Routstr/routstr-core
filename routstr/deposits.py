from __future__ import annotations

import hashlib
import json
import time
from typing import TYPE_CHECKING, Any

import httpx
from cashu.core.base import BlindedSignature, Proof, ProofSpentState
from cashu.wallet.crud import bump_secret_derivation
from cashu.wallet.helpers import deserialize_token_from_string
from cashu.wallet.v1_api import LedgerAPI
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import instance_state

from .core import db
from .core.settings import settings
from .mint import MintError, is_mint_rate_limited, run_mint_operation
from .topup_status import normalize_token

if TYPE_CHECKING:
    from .wallet import Wallet


class Deposit:
    def __init__(
        self, token: str, *, key: db.ApiKey | None = None, request_id: str | None = None
    ) -> None:
        self.token = token
        self.key = key
        self.request_id = request_id
        self.swap_id: str | None = None

    async def redeem(
        self, wallet: Wallet, proofs: list[Proof], mint: str, unit: str, fees: int
    ) -> int:
        from .foreign_mint_swap import _save
        from .wallet import SourceMintConnectionError, TokenConsumedError

        gross = sum(p.amount for p in proofs)
        if gross <= fees:
            raise ValueError("Redeemed token amount must be positive")
        amounts = sorted(wallet.split_wallet_state(gross - fees))
        keyset = wallet.keyset_id
        start = await bump_secret_derivation(
            db=wallet.db, keyset_id=keyset, by=len(amounts)
        )
        journal: dict[str, Any] = dict(
            keyset=keyset, start=start, amounts=amounts, request_id=self.request_id
        )
        key_hash = self.key.hashed_key if self.key else None
        if self.key is not None and instance_state(self.key).pending:
            # A new bearer key must commit with its first credit.
            journal["new_key"] = self.key.model_dump(
                include={
                    "hashed_key",
                    "refund_address",
                    "key_expiry_time",
                    "refund_currency",
                    "refund_mint_url",
                }
            )
            key_hash = None
        swap = db.CashuSwap(
            direction="deposit" if self.key else "x-cashu",
            status="redeeming",
            token=self.token,
            token_hash=hashlib.sha256(normalize_token(self.token).encode()).hexdigest(),
            api_key_hashed_key=key_hash,
            source_mint=mint,
            destination_mint=mint,
            source_unit=unit,
            destination_unit=unit,
            source_amount=gross,
            input_fees=fees,
            destination_amount=gross - fees,
            mint_outputs=json.dumps(journal),
        )
        try:
            await _save(swap)
        except IntegrityError as error:
            raise TokenConsumedError("Deposit already recorded or pending") from error
        self.swap_id = swap.id
        try:
            await _receive(wallet, swap, journal, proofs)
        except Exception as error:
            if swap.status == "redeeming" and (
                _rejected(error)
                or isinstance(error, httpx.ConnectError)
                or is_mint_rate_limited(error)
            ):
                if await _close(swap):
                    if isinstance(error, httpx.ConnectError):
                        raise SourceMintConnectionError(
                            "Issuing Cashu mint is unreachable"
                        ) from error
                    raise
            raise TokenConsumedError("Deposit awaiting reconciliation") from error
        return swap.destination_amount


def _rejected(error: Exception) -> bool:
    """Whether the mint refused the proofs, the transaction or the keyset.

    Codes that say our outputs are signed or pending are not a refusal, and
    neither is an error without a known code.
    """
    return (
        isinstance(error, MintError)
        and isinstance(error.code, int)
        and 10000 <= error.code < 13000
        and error.code not in (10002, 11003, 11004)
    )


async def _close(swap: db.CashuSwap) -> bool:
    """Forget a deposit that spent nothing, so its token can be used again."""
    from .foreign_mint_swap import _transition_status

    return await _transition_status(
        swap,
        "redeeming",
        "failed",
        token_hash=None,
        mint_outputs=None,
        token=None,
        api_key_hashed_key=None,
    )


async def _never_spent(wallet: Wallet, swap: db.CashuSwap) -> bool:
    """Whether the split did not happen and can no longer be on its way."""
    if swap.created_at > time.time() - settings.refund_claim_timeout_seconds:
        return False
    proofs = deserialize_token_from_string(str(swap.token)).proofs
    response = await run_mint_operation(
        lambda: wallet.check_proof_state(proofs),
        op_name="deposit_check_state",
        mint_url=swap.source_mint,
        retry_timeouts=False,
    )
    return len(response.states) == len(proofs) and all(
        state.state == ProofSpentState.unspent for state in response.states
    )


async def _receive(
    wallet: Wallet,
    swap: db.CashuSwap,
    journal: dict[str, Any],
    inputs: list[Proof] | None = None,
) -> None:
    """Never replay a split after an uncertain result."""
    from .foreign_mint_swap import _transition_status
    from .wallet import TokenConsumedError

    amounts = journal["amounts"]
    keyset, start = journal["keyset"], journal["start"]
    secrets, rs, paths = await wallet.generate_secrets_from_to(
        start, start + len(amounts) - 1, keyset_id=keyset
    )
    outputs, rs = wallet._construct_outputs(amounts, secrets, rs, keyset_id=keyset)
    if swap.status == "redeeming":
        if inputs is not None:
            await wallet._check_used_secrets(secrets)
            signed_inputs = wallet.sign_proofs_inplace_swap(inputs, outputs)
            promises = await run_mint_operation(
                lambda: LedgerAPI.split(wallet, signed_inputs, outputs),
                op_name="redeem_split",
                mint_url=swap.source_mint,
                retry_timeouts=False,
            )
        else:
            found, restored = await run_mint_operation(
                lambda: LedgerAPI.restore_promises(wallet, outputs),
                op_name="deposit_restore",
                mint_url=swap.source_mint,
                retry_timeouts=False,
            )
            by_output = {o.B_: p for o, p in zip(found, restored)}
            if any(o.B_ not in by_output for o in outputs):
                raise TokenConsumedError("Deposit signatures incomplete")
            promises = [by_output[o.B_] for o in outputs]
        if len(promises) != len(amounts) or any(
            p.id != keyset or p.amount != amount for p, amount in zip(promises, amounts)
        ):
            raise TokenConsumedError("Unexpected deposit signatures")
        # Count the debt before the wallet can expose any incoming proofs.
        journal["promises"] = [p.model_dump(mode="json") for p in promises]
        if not await _transition_status(
            swap, "redeeming", "signed", mint_outputs=json.dumps(journal)
        ):
            raise TokenConsumedError("Deposit already claimed")

    promises = [BlindedSignature(**p) for p in journal["promises"]]
    await wallet.load_proofs(reload=True)
    token_proofs = deserialize_token_from_string(str(swap.token)).proofs
    missing = []
    # `wallet.proofs` leaves out coins that this wallet has handed out.
    async with wallet.db.connect() as conn:
        for i, secret in enumerate(secrets):
            if not await conn.fetchone(
                "SELECT 1 FROM proofs WHERE secret = :secret"
                " UNION ALL SELECT 1 FROM proofs_used WHERE secret = :secret",
                {"secret": secret},
            ):
                missing.append(i)
        returned = [
            Proof.from_dict(dict(row))
            for p in token_proofs
            if (
                row := await conn.fetchone(
                    "SELECT * FROM proofs WHERE secret = :secret", {"secret": p.secret}
                )
            )
            # Other mints and units share this table.
            and row["id"] in wallet.keysets
        ]
    if missing:
        await wallet._construct_proofs(
            [promises[i] for i in missing],
            [secrets[i] for i in missing],
            [rs[i] for i in missing],
            [paths[i] for i in missing],
        )
    # A token originally sent by this wallet can still be in its reserved set.
    await wallet.invalidate(returned)


async def reconcile_deposit(swap_id: str) -> None:
    from .foreign_mint_swap import _load_swap
    from .wallet import (
        TokenConsumedError,
        _apply_credit_locked,
        get_wallet,
        wallet_operation_guard,
    )

    async with wallet_operation_guard():
        swap = await _load_swap(swap_id)
        if swap is None or swap.status not in ("redeeming", "signed"):
            return
        journal = json.loads(str(swap.mint_outputs))
        wallet = await get_wallet(swap.source_mint, swap.source_unit, load=False)
        await wallet.load_keysets_from_db()
        try:
            await _receive(wallet, swap, journal)
        except TokenConsumedError:
            if swap.status != "redeeming" or not await _never_spent(wallet, swap):
                raise
            await _close(swap)
            return
        if swap.direction == "x-cashu":
            await db.store_cashu_transaction_with_retry(
                token=str(swap.token),
                amount=swap.destination_amount,
                unit=swap.source_unit,
                mint_url=swap.source_mint,
                typ="in",
                request_id=journal["request_id"],
                collected=True,
                settlement="pending",
                deposit_id=swap.id,
            )
            return
        async with db.create_session() as session:
            key: db.ApiKey | None
            if "new_key" in journal:
                key = db.ApiKey(**journal["new_key"])
                session.add(key)
            else:
                key = await session.get(db.ApiKey, swap.api_key_hashed_key)
                if key is None:
                    raise RuntimeError("Deposit key missing")
            await _apply_credit_locked(
                key,
                session,
                amount=swap.destination_amount,
                unit=swap.source_unit,
                mint_url=swap.source_mint,
                token=str(swap.token),
                deposit_id=swap.id,
            )
