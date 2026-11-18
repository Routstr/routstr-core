"""The operator payout and the platform-fee payout share one owner surplus.

The fee still owed (accrued plus any payout in flight) is a claim on owner
funds. The operator payout reserves it; the fee payout spends that
reservation. Run in either order, the two loops pay out exactly the surplus
between them, the fee gets what it is owed, and the proofs backing user
balances stay put.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from routstr import wallet
from routstr.core import db
from routstr.core.settings import settings

MINT = "https://mint.test"
OPERATOR = "operator@example.com"
ROUTSTR = "fees@example.com"

PROOFS_SATS = 1_000
USER_SATS = 300
FEE_SATS = 600
SURPLUS_SATS = PROOFS_SATS - USER_SATS


class _Node:
    """One sat wallet at one mint, with the proofs a melt spends."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.balance = PROOFS_SATS
        self.paid: dict[str, int] = {OPERATOR: 0, ROUTSTR: 0}

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            yield session

    def proofs(self, *_args: object, **_kwargs: object) -> list[Mock]:
        return [Mock(amount=self.balance, reserved=False)] if self.balance else []

    async def send(
        self,
        _wallet: object,
        _proofs: object,
        address: str,
        unit: str,
        *,
        amount: int,
        on_melt_quote: object,
        scale_fee_reserve: bool = False,
    ) -> int:
        assert unit == "sat"
        assert amount <= self.balance
        await on_melt_quote(f"quote-{address}", "lnbc1")  # type: ignore[operator]
        self.balance -= amount
        self.paid[address] += amount
        return amount * 1000


@contextmanager
def _patched(node: _Node) -> Iterator[None]:
    with (
        patch.object(settings, "cashu_mints", [MINT]),
        patch.object(settings, "primary_mint", MINT),
        patch.object(settings, "receive_ln_address", OPERATOR),
        patch.object(settings, "min_payout_sat", 50),
        patch.object(settings, "max_payout_sat", 1_000_000),
        patch("routstr.auth.ROUTSTR_FEE_DEFAULT_PAYOUT", 500),
        patch("routstr.auth.ROUTSTR_FEE_PAYOUT_INTERVAL_SECONDS", 1),
        patch("routstr.auth.ROUTSTR_LN_ADDRESS", ROUTSTR),
        patch("routstr.wallet.db.create_session", node.session),
        patch("routstr.wallet.get_wallet", AsyncMock(return_value=Mock(db=Mock()))),
        patch("routstr.wallet.get_cashu_keysets", AsyncMock(return_value=[])),
        patch("routstr.wallet.get_cashu_proofs", AsyncMock(return_value=[])),
        patch("routstr.wallet.get_proofs_per_mint_and_unit", node.proofs),
        patch(
            "routstr.wallet.slow_filter_spend_proofs",
            AsyncMock(side_effect=lambda proofs, _wallet: proofs),
        ),
        patch("routstr.wallet.raw_send_to_lnurl", node.send),
        patch("routstr.wallet._record_payout_history", AsyncMock()),
        patch("routstr.wallet._settle_payout_history", AsyncMock()),
    ):
        yield


async def _operator_payout() -> None:
    with patch("routstr.wallet.asyncio.sleep", AsyncMock()):
        await wallet._payout_mint_and_unit(MINT, "sat")


async def _fee_payout() -> None:
    with patch(
        "routstr.wallet.asyncio.sleep",
        AsyncMock(side_effect=[None, asyncio.CancelledError()]),
    ):
        with pytest.raises(asyncio.CancelledError):
            await wallet.periodic_routstr_fee_payout()


@pytest.mark.asyncio
@pytest.mark.parametrize("operator_first", [True, False])
async def test_operator_and_fee_payouts_split_one_surplus(
    operator_first: bool,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine) as session:
        session.add(
            db.ApiKey(
                hashed_key="user",
                balance=USER_SATS * 1000,
                refund_mint_url=MINT,
                refund_currency="sat",
            )
        )
        session.add(db.RoutstrFee(id=1, accumulated_msats=FEE_SATS * 1000))
        await session.commit()

    node = _Node(engine)
    with _patched(node):
        loops = [_operator_payout, _fee_payout]
        for loop in loops if operator_first else reversed(loops):
            await loop()

    assert node.paid[ROUTSTR] == FEE_SATS
    assert node.paid[OPERATOR] == SURPLUS_SATS - FEE_SATS
    assert node.paid[OPERATOR] + node.paid[ROUTSTR] == SURPLUS_SATS
    assert node.balance == USER_SATS

    async with AsyncSession(engine) as session:
        key = await session.get(db.ApiKey, "user")
        assert key is not None
        assert key.balance == USER_SATS * 1000
        assert await db.total_user_liability(session) == USER_SATS * 1000
        fee = await db.get_routstr_fee(session)
        assert fee.accumulated_msats == 0
        assert fee.payout_in_progress_msats == 0
        assert fee.total_paid_msats == FEE_SATS * 1000
    await engine.dispose()


@pytest.mark.asyncio
async def test_operator_payout_reserves_a_fee_payout_in_flight() -> None:
    """An unreconciled fee melt still owes its amount; the operator leaves it."""
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine) as session:
        session.add(
            db.ApiKey(
                hashed_key="user",
                balance=USER_SATS * 1000,
                refund_mint_url=MINT,
                refund_currency="sat",
            )
        )
        session.add(
            db.RoutstrFee(
                id=1,
                accumulated_msats=100_000,
                payout_in_progress_msats=500_000,
                payout_quote_id="quote-inflight",
                payout_mint_url=MINT,
                payout_unit="sat",
            )
        )
        await session.commit()

    node = _Node(engine)
    with _patched(node):
        await _operator_payout()

    assert node.paid[OPERATOR] == SURPLUS_SATS - FEE_SATS
    assert node.balance == USER_SATS + FEE_SATS
    await engine.dispose()


@contextmanager
def _owner_bound(primary_mint: str, others_sats: int) -> Iterator[None]:
    """MINT holds 1,000 sats against 100 sats of user liability."""
    with (
        patch.object(settings, "primary_mint", primary_mint),
        patch(
            "routstr.wallet._other_wallets_unreserved_msats",
            AsyncMock(return_value=others_sats * 1000),
        ),
        patch("routstr.wallet.db.create_session", _mock_session),
        patch(
            "routstr.wallet.db.user_liability_for_mint_and_unit",
            AsyncMock(return_value=100_000),
        ),
        patch(
            "routstr.wallet.db.total_user_liability",
            AsyncMock(return_value=100_000),
        ),
        patch(
            "routstr.wallet.db.get_routstr_fee",
            AsyncMock(
                return_value=Mock(
                    accumulated_msats=200_000, payout_in_progress_msats=50_000
                )
            ),
        ),
    ):
        yield


@pytest.mark.asyncio
async def test_secondary_mint_reserves_the_fee_from_the_global_bound() -> None:
    """A secondary mint cannot pay the fee, but its payout shrinks the global
    surplus the fee payout is capped at, so the fee owed comes off that bound."""
    with _owner_bound(primary_mint="https://primary.test", others_sats=0):
        # 1,000 proofs - 100 users = 900; the fee owed (250) comes off once.
        assert (
            await wallet._owner_balance_for_mint_and_unit(
                MINT, "sat", 1_000, reserve_routstr_fee=True
            )
            == 650
        )
        assert await wallet._owner_balance_for_mint_and_unit(MINT, "sat", 1_000) == 900


@pytest.mark.asyncio
async def test_secondary_mint_leaves_its_own_bound_unreserved() -> None:
    """With ample funds elsewhere the fee does not hold back a secondary mint."""
    with _owner_bound(primary_mint="https://primary.test", others_sats=5_000):
        assert (
            await wallet._owner_balance_for_mint_and_unit(
                MINT, "sat", 1_000, reserve_routstr_fee=True
            )
            == 900
        )


@pytest.mark.asyncio
async def test_primary_mint_reserves_the_fee_from_its_own_bound() -> None:
    """The fee melts from the primary mint, so ample funds at other mints do
    not free the primary mint's reservation."""
    with _owner_bound(primary_mint=MINT, others_sats=5_000):
        assert (
            await wallet._owner_balance_for_mint_and_unit(
                MINT, "sat", 1_000, reserve_routstr_fee=True
            )
            == 650
        )
        assert await wallet._owner_balance_for_mint_and_unit(MINT, "sat", 1_000) == 900


@pytest.mark.asyncio
async def test_primary_msat_wallet_leaves_its_own_bound_unreserved() -> None:
    """The fee melts from the primary mint's sat wallet, not its msat wallet."""
    with _owner_bound(primary_mint=MINT, others_sats=5_000):
        assert (
            await wallet._owner_balance_for_mint_and_unit(
                MINT, "msat", 1_000_000, reserve_routstr_fee=True
            )
            == 900_000
        )


@asynccontextmanager
async def _mock_session() -> AsyncIterator[Mock]:
    yield Mock()
