"""NUT-08 change for melts that settle outside ``Wallet.melt``.

cashu builds the change proofs only when ``Wallet.melt`` itself returns
``paid``. A melt that times out, drops its connection or is answered with
``pending`` can still settle, and ``Wallet.get_melt_quote`` then discards the
change the mint signed. The blank outputs' secrets derive from the wallet seed
and a keyset counter range, so recording that range before the melt is
dispatched is enough to restore the change later, in any process.

Every function here must run under ``wallet_operation_guard``.
"""

from __future__ import annotations

import time

from cashu.core.base import Proof
from cashu.core.helpers import calculate_number_of_blank_outputs
from cashu.wallet.crud import bump_secret_derivation, get_proofs
from cashu.wallet.v1_api import LedgerAPI
from cashu.wallet.wallet import Wallet
from sqlmodel import col, delete, update

from ..core.db import MeltChangeOutputs, create_session
from ..core.logging import get_logger
from ..mint import run_mint_operation

logger = get_logger(__name__)

# CDK commits a quote as paid before it stores the change signatures, so a paid
# quote with nothing to restore is only believed this long after it was first
# seen paid. A payment can be pending for longer than that.
UNSIGNED_CHANGE_TTL_SECONDS = 24 * 3600


async def record_melt_change_outputs(
    wallet: Wallet, quote_id: str, fee_reserve_sat: int
) -> None:
    """Persist which blank outputs the next ``wallet.melt`` call will send.

    Call directly before ``wallet.melt`` with the same ``fee_reserve_sat``:
    the melt derives its blank outputs from the keyset counter as its first
    step, so nothing else may advance the counter in between.
    """
    count = calculate_number_of_blank_outputs(fee_reserve_sat)
    if count == 0:
        return
    counter = await bump_secret_derivation(
        db=wallet.db, keyset_id=wallet.keyset_id, skip=True
    )
    async with create_session() as session:
        await session.merge(
            MeltChangeOutputs(
                mint_url=str(wallet.url),
                quote_id=quote_id,
                unit=wallet.unit.name,
                keyset_id=wallet.keyset_id,
                counter=counter,
                count=count,
            )
        )
        await session.commit()


async def forget_melt_change_outputs(wallet: Wallet, quote_id: str) -> None:
    """Drop the record of a melt that has no change left to recover.

    Never raises: a leftover record is harmless, and callers are on paths
    whose own outcome must not be replaced by a bookkeeping error.
    """
    try:
        await _delete_record(str(wallet.url), quote_id)
    except Exception as error:
        logger.warning(
            "Could not drop a melt change record",
            extra={
                "mint_url": str(wallet.url),
                "quote_id": quote_id,
                "error": str(error),
            },
        )


async def recover_melt_change(wallet: Wallet, quote_id: str) -> int:
    """Store the change of a melt that was learned as paid after the fact.

    Returns the value added to the wallet. Repeating it adds nothing: outputs
    the wallet already holds are skipped and the record is dropped once done.
    The keyset counter is never touched. Never raises, because the payment is
    settled whatever happens here; on failure the record stays for the next
    attempt, which ``melt_change_sweep`` makes if the caller does not.
    """
    try:
        return await _recover_melt_change(wallet, quote_id)
    except Exception as error:
        logger.error(
            "Could not recover the change of a paid melt; its record is kept",
            extra={
                "mint_url": str(wallet.url),
                "quote_id": quote_id,
                "error": str(error),
            },
        )
        return 0


async def _recover_melt_change(wallet: Wallet, quote_id: str) -> int:
    mint_url = str(wallet.url)
    async with create_session() as session:
        record = await session.get(MeltChangeOutputs, (mint_url, quote_id))
    if record is None:
        return 0
    paid_seen_at = record.paid_seen_at
    if paid_seen_at is None:
        paid_seen_at = await _record_paid_seen(mint_url, quote_id)

    secrets, rs, paths = await wallet.generate_secrets_from_to(
        record.counter, record.counter + record.count - 1, keyset_id=record.keyset_id
    )
    stored = await _stored_secrets(wallet, secrets)
    # Asked before anything is stored: change that was recovered earlier and
    # spent since must not come back, even if this attempt stops halfway.
    unstored = [
        Proof(id=record.keyset_id, amount=0, secret=secret)
        for secret in secrets
        if secret not in stored
    ]
    spent: set[str] = set()
    if unstored:
        response = await run_mint_operation(
            lambda: wallet.check_proof_state(unstored),
            op_name="melt_change_check_spent",
            mint_url=mint_url,
            retry_timeouts=False,
            allow_during_cooldown=True,
        )
        spent_ys = {state.Y for state in response.states if state.spent}
        spent = {proof.secret for proof in unstored if proof.Y in spent_ys}
    missing = [
        (secret, r, path)
        for secret, r, path in zip(secrets, rs, paths)
        if secret not in stored and secret not in spent
    ]
    restored: list[Proof] = []
    if missing:
        # The mint matches on the blinded message alone, so the amount is a dummy.
        outputs, _ = wallet._construct_outputs(
            [1] * len(missing),
            [secret for secret, _, _ in missing],
            [r for _, r, _ in missing],
            keyset_id=record.keyset_id,
        )
        signed, promises = await run_mint_operation(
            lambda: LedgerAPI.restore_promises(wallet, outputs),
            op_name="melt_change_restore",
            mint_url=mint_url,
            retry_timeouts=False,
            # A melt that timed out has just opened the transport cooldown.
            allow_during_cooldown=True,
        )
        if signed:
            # Paired by the outputs in the answer, which NUT-09 does not order;
            # Wallet.restore_promises pairs by request order instead.
            by_output = {
                output.B_: derived for output, derived in zip(outputs, missing)
            }
            secrets, rs, paths = zip(*(by_output[output.B_] for output in signed))
            # Stores the proofs and leaves the counter alone, unlike
            # Wallet.restore_promises_from_to, which would rewind it.
            restored = await wallet._construct_proofs(promises, secrets, rs, paths)

    # cashu leaves the melt's inputs reserved unless they equal amount plus fee
    # reserve exactly. Only what the mint reports as spent is removed.
    inputs: list[Proof] = await get_proofs(db=wallet.db, melt_id=quote_id)
    spendable: list[Proof] = []
    if restored or inputs:
        spendable = await run_mint_operation(
            lambda: wallet.invalidate(restored + inputs, check_spendable=True),
            op_name="melt_change_check_state",
            mint_url=mint_url,
            retry_timeouts=False,
            allow_during_cooldown=True,
        )
    spendable_secrets = {proof.secret for proof in spendable}
    recovered = sum(
        proof.amount for proof in restored if proof.secret in spendable_secrets
    )

    change_found = bool(restored or spent or stored)
    if not change_found and paid_seen_at > time.time() - UNSIGNED_CHANGE_TTL_SECONDS:
        logger.info(
            "Paid melt has no change signatures yet; its record is kept",
            extra={"mint_url": mint_url, "quote_id": quote_id},
        )
        return 0

    await _delete_record(mint_url, quote_id)
    logger.info(
        "Recovered the change of a melt that settled outside the melt call",
        extra={
            "mint_url": mint_url,
            "quote_id": quote_id,
            "recovered": recovered,
            "unit": wallet.unit.name,
        },
    )
    return recovered


async def _stored_secrets(wallet: Wallet, secrets: list[str]) -> set[str]:
    """Which of ``secrets`` the wallet database holds, reserved coins included.

    Looked up one by one: coins handed out in tokens are never removed, and
    ``get_proofs`` would hash every one of them on the event loop.
    """
    async with wallet.db.connect() as conn:
        return {
            secret
            for secret in secrets
            if await conn.fetchone(
                "SELECT 1 FROM proofs WHERE secret = :secret", {"secret": secret}
            )
        }


async def _record_paid_seen(mint_url: str, quote_id: str) -> int:
    now = int(time.time())
    async with create_session() as session:
        await session.exec(  # type: ignore[call-overload]
            update(MeltChangeOutputs)
            .where(col(MeltChangeOutputs.mint_url) == mint_url)
            .where(col(MeltChangeOutputs.quote_id) == quote_id)
            .values(paid_seen_at=now)
        )
        await session.commit()
    return now


async def _delete_record(mint_url: str, quote_id: str) -> None:
    async with create_session() as session:
        await session.exec(  # type: ignore[call-overload]
            delete(MeltChangeOutputs)
            .where(col(MeltChangeOutputs.mint_url) == mint_url)
            .where(col(MeltChangeOutputs.quote_id) == quote_id)
        )
        await session.commit()
