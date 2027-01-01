"""The platform fee payout books what one melt cost, not what it asked for.

One melt takes a limited number of coins, so a wallet of small coins pays the
fee owed over several rounds. Every sat owed is either booked with a melt that
carried it (invoice, fee reserve, input fees) or still owed.
"""

import asyncio
import math
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from cashu.core.base import MeltQuoteState
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from routstr import wallet
from routstr.core import db
from routstr.core.settings import settings
from routstr.payment import lnurl

MINT = "https://mint.test"
OWED_SATS = 4_500
COIN_SATS = 1_000
COINS_PER_MELT = 3


class _Wallet:
    """Holds 1,000 sat coins; the mint reserves 1% and takes 1 sat per coin."""

    url = MINT

    def __init__(self) -> None:
        self.coins = [SimpleNamespace(amount=COIN_SATS, reserved=False)] * 6
        self.asked: list[int] = []
        self.costs: list[int] = []
        self.sent: list[int] = []
        self.melt_state = MeltQuoteState.paid
        self.dies_in_melt = False

    async def invoice(
        self, _url: str, amount_msat: int
    ) -> tuple[str, dict[str, object]]:
        self.asked.append(amount_msat // 1000)
        return f"lnbc{len(self.asked)}", {}

    async def melt_quote(self, invoice: str) -> SimpleNamespace:
        amount = self.asked[-1]
        return SimpleNamespace(
            quote=f"quote-{len(self.asked)}",
            amount=amount,
            fee_reserve=math.ceil(amount / 100),
            expiry=None,
        )

    def get_fees_for_proofs(self, proofs: list[object]) -> int:
        return len(proofs)

    async def set_reserved_for_send(self, proofs: object, reserved: bool) -> None: ...

    async def set_reserved_for_melt(
        self, proofs: object, reserved: bool, quote_id: str | None
    ) -> None: ...

    async def melt(
        self, proofs: list[object], invoice: str, fee_reserve_sat: int, quote_id: str
    ) -> SimpleNamespace:
        if self.dies_in_melt:
            raise asyncio.CancelledError
        if self.melt_state == MeltQuoteState.paid:
            amount = self.asked[-1]
            self.sent.append(amount)
            self.costs.append(amount + math.ceil(amount / 100) + len(proofs))
            self.coins = self.coins[len(proofs) :]
        return SimpleNamespace(state=self.melt_state)


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine) as session:
        session.add(db.RoutstrFee(id=1, accumulated_msats=OWED_SATS * 1000))
        await session.commit()
    yield engine
    await engine.dispose()


@pytest.fixture
def node(engine: AsyncEngine) -> Iterator[_Wallet]:
    coins = _Wallet()

    @asynccontextmanager
    async def session() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session

    limits = {"callback_url": MINT, "min_sendable": 1000, "max_sendable": 10**9}
    with (
        patch.object(settings, "primary_mint", MINT),
        patch.dict(lnurl._LAST_MELT_FEE_RESERVE, clear=True),
        patch("routstr.auth.ROUTSTR_FEE_DEFAULT_PAYOUT", 500),
        patch("routstr.auth.ROUTSTR_LN_ADDRESS", "fees@example.com"),
        patch.object(wallet.cashu_settings, "mint_max_request_length", COINS_PER_MELT),
        patch("routstr.wallet.db.create_session", session),
        patch("routstr.wallet.get_wallet", AsyncMock(return_value=coins)),
        patch(
            "routstr.wallet.get_proofs_per_mint_and_unit",
            side_effect=lambda *_args, **_kwargs: list(coins.coins),
        ),
        patch(
            "routstr.wallet.slow_filter_spend_proofs",
            AsyncMock(side_effect=lambda proofs, _wallet: proofs),
        ),
        patch(
            "routstr.wallet._other_wallets_unreserved_msats", AsyncMock(return_value=0)
        ),
        patch("routstr.wallet.wait_for_invoice_request_spacing", AsyncMock()),
        patch("routstr.payment.lnurl.get_lnurl_data", AsyncMock(return_value=limits)),
        patch("routstr.payment.lnurl.get_lnurl_invoice", coins.invoice),
        patch("routstr.payment.lnurl._lnurl_host", AsyncMock(return_value=None)),
        patch("routstr.payment.lnurl.record_melt_change_outputs", AsyncMock()),
        patch("routstr.payment.lnurl.forget_melt_change_outputs", AsyncMock()),
    ):
        yield coins


async def _run_rounds(rounds: int) -> None:
    with patch(
        "routstr.wallet.asyncio.sleep",
        AsyncMock(side_effect=[None] * rounds + [asyncio.CancelledError()]),
    ):
        with pytest.raises(asyncio.CancelledError):
            await wallet.periodic_routstr_fee_payout()


async def _books(engine: AsyncEngine) -> tuple[int, int, int]:
    """Still owed, in progress and paid, in sats."""
    async with AsyncSession(engine) as session:
        fee = await db.get_routstr_fee(session)
        return (
            fee.accumulated_msats // 1000,
            fee.payout_in_progress_msats // 1000,
            fee.total_paid_msats // 1000,
        )


async def _history(engine: AsyncEngine) -> list[tuple[str, int]]:
    async with AsyncSession(engine) as session:
        rows = await session.exec(select(db.LightningInvoice))
        return [(row.status, row.amount_sats) for row in rows]


@pytest.mark.asyncio
async def test_fee_the_coins_did_not_cover_stays_owed_and_is_paid_later(
    engine: AsyncEngine, node: _Wallet
) -> None:
    await _run_rounds(1)
    assert node.costs[0] <= COINS_PER_MELT * COIN_SATS
    assert await _books(engine) == (OWED_SATS - node.costs[0], 0, node.costs[0])

    await _run_rounds(3)
    owed, in_progress, paid = await _books(engine)
    assert len(node.costs) == 2
    assert paid == sum(node.costs)
    assert owed + paid == OWED_SATS
    assert owed < 50 and in_progress == 0
    assert await _history(engine) == [("paid", amount) for amount in node.sent]


@pytest.mark.asyncio
async def test_fee_payout_needs_one_invoice_once_the_fee_reserve_is_known(
    engine: AsyncEngine, node: _Wallet
) -> None:
    # A server that refuses a second invoice would block every round otherwise.
    lnurl._LAST_MELT_FEE_RESERVE[MINT] = (1_000, 10)
    await _run_rounds(1)
    assert len(node.sent) == 1
    assert node.asked == node.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("quote_state", ["paid", "unpaid", "unknown"])
async def test_restart_settles_the_cost_checkpointed_before_the_melt(
    engine: AsyncEngine, node: _Wallet, quote_state: str
) -> None:
    node.dies_in_melt = True
    with pytest.raises(asyncio.CancelledError):
        with patch("routstr.wallet.asyncio.sleep", AsyncMock()):
            await wallet.periodic_routstr_fee_payout()
    sent = node.asked[-1]
    cost = sent + math.ceil(sent / 100) + COINS_PER_MELT
    assert cost <= COINS_PER_MELT * COIN_SATS
    assert await _books(engine) == (OWED_SATS - cost, cost, 0)
    async with AsyncSession(engine) as session:
        fee = await db.get_routstr_fee(session)
        assert wallet._routstr_fee_owed_msats(fee) == OWED_SATS * 1000

    with patch(
        "routstr.wallet._check_bolt11_payment_status_locked",
        AsyncMock(return_value=quote_state),
    ):
        await _run_rounds(1)
    expected, status = {
        "paid": ((OWED_SATS - cost, 0, cost), "paid"),
        "unpaid": ((OWED_SATS, 0, 0), "failed"),
        "unknown": ((OWED_SATS - cost, cost, 0), "reconciliation_required"),
    }[quote_state]
    assert await _books(engine) == expected
    assert await _history(engine) == [(status, sent)]
    assert node.sent == []


@pytest.mark.asyncio
async def test_worker_with_a_stale_balance_cannot_pay_the_fee_twice(
    engine: AsyncEngine, node: _Wallet
) -> None:
    # Both workers read the full amount owed before either takes the lock.
    read = asyncio.Barrier(2)
    round_done: dict[object, int] = {}

    async def sleep(_seconds: float) -> None:
        task = asyncio.current_task()
        round_done[task] = round_done.get(task, 0) + 1
        if round_done[task] > 1:
            raise asyncio.CancelledError

    async def wait_for_both(_address: str) -> None:
        await read.wait()

    with (
        patch("routstr.wallet.asyncio.sleep", sleep),
        patch("routstr.wallet.wait_for_invoice_request_spacing", wait_for_both),
    ):
        await asyncio.gather(
            wallet.periodic_routstr_fee_payout(),
            wallet.periodic_routstr_fee_payout(),
            return_exceptions=True,
        )
    owed, in_progress, paid = await _books(engine)
    assert in_progress == 0
    assert paid == sum(node.costs) <= OWED_SATS
    assert owed + paid == OWED_SATS
