"""Periodic recovery of melt change that no caller comes back for.

A caller reconciles a melt until it learns the outcome, then never asks again.
If restoring the change failed at that moment, or the caller learned the outcome
elsewhere (an upstream that credited the top-up, a melt error treated as final),
the ``melt_change_outputs`` record is all that is left of the change.
"""

from __future__ import annotations

import asyncio
import time

from cashu.core.base import MeltQuoteState
from cashu.wallet.v1_api import LedgerAPI
from sqlmodel import col, select

from .core.db import MeltChangeOutputs, create_session
from .core.logging import get_logger
from .mint import (
    is_mint_rate_limited,
    is_mint_transport_error,
    passive_mint_reads,
    run_mint_operation,
)
from .payment.melt_change import forget_melt_change_outputs, recover_melt_change
from .wallet import get_wallet, wallet_operation_guard

logger = get_logger(__name__)

SWEEP_INTERVAL_SECONDS = 300
# Younger records belong to a melt whose caller is still working on it.
MIN_RECORD_AGE_SECONDS = 300
# A payment in flight is ``pending``. ``unpaid`` this late is final.
UNPAID_RECORD_TTL_SECONDS = 24 * 3600


async def _melt_quote_state(record: MeltChangeOutputs) -> MeltQuoteState | None:
    """Ask the mint without touching the wallet.

    ``Wallet.get_melt_quote`` would release the inputs of an unpaid melt, a
    decision that belongs to the caller that dispatched it.
    """
    async with passive_mint_reads():
        wallet = await get_wallet(record.mint_url, record.unit, load_proofs=False)
        quote = await run_mint_operation(
            lambda: LedgerAPI.get_melt_quote(wallet, record.quote_id),
            op_name="melt_change_quote",
            mint_url=record.mint_url,
            retry_timeouts=False,
        )
    return MeltQuoteState(quote.state) if quote.state else None


async def _resolve(record: MeltChangeOutputs) -> None:
    state = await _melt_quote_state(record)
    if state == MeltQuoteState.paid:
        async with wallet_operation_guard():
            wallet = await get_wallet(
                record.mint_url, record.unit, force_reload_proofs=True
            )
            await recover_melt_change(wallet, record.quote_id)
    elif (
        state == MeltQuoteState.unpaid
        and record.created_at < time.time() - UNPAID_RECORD_TTL_SECONDS
    ):
        async with wallet_operation_guard():
            wallet = await get_wallet(record.mint_url, record.unit, load=False)
            await forget_melt_change_outputs(wallet, record.quote_id)


async def recover_settled_melts() -> None:
    """Restore the change of every recorded melt that has been paid."""
    async with create_session() as session:
        records = (
            await session.exec(
                select(MeltChangeOutputs)
                .where(
                    col(MeltChangeOutputs.created_at)
                    < int(time.time()) - MIN_RECORD_AGE_SECONDS
                )
                .order_by(col(MeltChangeOutputs.created_at))
            )
        ).all()
    unreachable: set[str] = set()
    for record in records:
        if record.mint_url in unreachable:
            continue
        try:
            await _resolve(record)
        except Exception as error:
            if is_mint_transport_error(error) or is_mint_rate_limited(error):
                unreachable.add(record.mint_url)
            logger.warning(
                "Could not check a melt for change; its record is kept",
                extra={
                    "mint_url": record.mint_url,
                    "quote_id": record.quote_id,
                    "error": str(error),
                    "error_type": type(error).__name__,
                },
            )


async def periodic_melt_change_recovery() -> None:
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
        try:
            await recover_settled_melts()
        except Exception as error:
            logger.error(
                "Melt change recovery loop error",
                extra={"error": str(error), "error_type": type(error).__name__},
            )
