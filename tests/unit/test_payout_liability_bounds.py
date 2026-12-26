"""Owner payout keeps each wallet's declared liability and the global total.

Regression for multi-mint payout starvation: subtracting the *total* user
liability from every wallet hid the owner surplus on any mint holding less
than the whole liability, so only the largest wallet could ever pay out.
"""

import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from routstr.core.settings import settings
from routstr.wallet import _owner_balance_for_mint_and_unit, _payout_mint_and_unit

MINT_A = "https://a.test"
MINT_B = "https://b.test"


@asynccontextmanager
async def _session() -> AsyncIterator[Mock]:
    yield Mock()


def _keyset_id(mint_url: str, unit: str) -> str:
    return f"{mint_url}|{unit}"


@contextmanager
def _wallet_db(
    sat_proofs: dict[str, int], reserved: frozenset[str] = frozenset()
) -> Iterator[AsyncMock]:
    """One sat keyset per mint, one proof behind it. Yields the get_wallet mock."""
    keysets = [
        Mock(id=_keyset_id(mint_url, "sat"), mint_url=mint_url, unit="sat")
        for mint_url in sat_proofs
    ]
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE proofs (id, amount, reserved)")
    # cashu leaves the flag of a fresh proof NULL.
    con.executemany(
        "INSERT INTO proofs VALUES (?, ?, ?)",
        [
            (_keyset_id(mint_url, "sat"), amount, mint_url in reserved or None)
            for mint_url, amount in sat_proofs.items()
        ],
    )
    wallet_db = Mock(
        fetchall=AsyncMock(side_effect=lambda sql: con.execute(sql).fetchall())
    )
    get_wallet = AsyncMock(return_value=Mock(url=MINT_B, db=wallet_db))
    with (
        patch("routstr.wallet.get_wallet", get_wallet),
        patch("routstr.wallet.get_cashu_keysets", AsyncMock(return_value=keysets)),
    ):
        yield get_wallet


@contextmanager
def _env() -> Iterator[None]:
    with (
        patch("routstr.wallet.db.create_session", _session),
        patch.object(settings, "cashu_mints", [MINT_A, MINT_B]),
        patch.object(settings, "primary_mint", MINT_A),
        patch(
            "routstr.wallet.db.get_routstr_fee",
            AsyncMock(
                return_value=SimpleNamespace(
                    accumulated_msats=0, payout_in_progress_msats=0
                )
            ),
        ),
    ):
        yield


@contextmanager
def _liabilities(per_mint_sats: dict[str, int], total_sats: int) -> Iterator[None]:
    async def per_mint(_session: object, mint_url: str, unit: str) -> int:
        return per_mint_sats.get(mint_url, 0) * 1000

    with (
        _env(),
        patch(
            "routstr.wallet.db.user_liability_for_mint_and_unit",
            AsyncMock(side_effect=per_mint),
        ),
        patch(
            "routstr.wallet.db.total_user_liability",
            AsyncMock(return_value=total_sats * 1000),
        ),
    ):
        yield


@pytest.mark.asyncio
async def test_owner_balance_keeps_only_the_wallets_own_liability() -> None:
    with (
        _liabilities({MINT_A: 216, MINT_B: 34}, total_sats=250),
        _wallet_db({MINT_A: 400, MINT_B: 270}),
    ):
        assert await _owner_balance_for_mint_and_unit(MINT_B, "sat", 270) == 236
        assert await _owner_balance_for_mint_and_unit(MINT_A, "sat", 400) == 184


@pytest.mark.asyncio
async def test_owner_balance_never_exceeds_global_surplus() -> None:
    """Liability nobody declared against a mint is still covered in aggregate."""
    with (
        _liabilities({}, total_sats=250),
        _wallet_db({MINT_A: 100, MINT_B: 270}),
    ):
        assert await _owner_balance_for_mint_and_unit(MINT_B, "sat", 270) == 120


@pytest.mark.asyncio
async def test_topup_collateral_on_another_mint_is_not_owner_surplus() -> None:
    """A key refunding from A, topped up by 50 sats minted on B (Lightning
    fallback), leaves B's owner surplus at B's own 20 sats, not 70."""
    with (
        _liabilities({MINT_A: 150}, total_sats=150),
        _wallet_db({MINT_A: 100, MINT_B: 70}),
    ):
        assert await _owner_balance_for_mint_and_unit(MINT_B, "sat", 70) == 20
        assert await _owner_balance_for_mint_and_unit(MINT_A, "sat", 100) == 0


@pytest.mark.asyncio
async def test_proofs_of_an_untrusted_mint_do_not_raise_the_bound() -> None:
    """Only configured mints back the global surplus."""
    with (
        _liabilities({MINT_A: 216, MINT_B: 34}, total_sats=250),
        patch.object(settings, "cashu_mints", [MINT_B]),
        patch.object(settings, "primary_mint", MINT_B),
        _wallet_db({MINT_A: 400, MINT_B: 270}),
    ):
        assert await _owner_balance_for_mint_and_unit(MINT_B, "sat", 270) == 20


@pytest.mark.asyncio
async def test_reserved_proofs_do_not_raise_the_bound() -> None:
    """Another process may already be spending them."""
    with (
        _liabilities({MINT_A: 216, MINT_B: 34}, total_sats=250),
        _wallet_db({MINT_A: 400, MINT_B: 270}, reserved=frozenset({MINT_A})),
    ):
        assert await _owner_balance_for_mint_and_unit(MINT_B, "sat", 270) == 20


@pytest.mark.asyncio
async def test_duplicate_configured_mint_is_counted_once() -> None:
    """A mint listed twice in CASHU_MINTS would otherwise raise the global bound."""
    with (
        _liabilities({}, total_sats=600),
        patch.object(settings, "cashu_mints", [MINT_A, MINT_A, MINT_B]),
        _wallet_db({MINT_A: 400, MINT_B: 270}),
    ):
        assert await _owner_balance_for_mint_and_unit(MINT_B, "sat", 270) == 70


@pytest.mark.asyncio
async def test_cross_wallet_bound_asks_no_mint_for_metadata() -> None:
    """The sum is local. Loading a wallet per mint and unit rate-limited mints."""
    with (
        _liabilities({MINT_A: 216, MINT_B: 34}, total_sats=250),
        _wallet_db({MINT_A: 400, MINT_B: 270}) as get_wallet,
    ):
        await _owner_balance_for_mint_and_unit(MINT_B, "sat", 270)
    assert get_wallet.await_args_list
    assert all(c.kwargs.get("load") is False for c in get_wallet.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mint_liability,total_liability,expected",
    [(1_500, 2_200, 1_800), (2_700, 1_500, 1_300)],
)
async def test_msat_wallet_surplus_is_not_rounded(
    mint_liability: int, total_liability: int, expected: int
) -> None:
    """Either bound can bind, and neither is rounded to whole sats."""
    with (
        _env(),
        _wallet_db({}),
        patch(
            "routstr.wallet.db.user_liability_for_mint_and_unit",
            AsyncMock(return_value=mint_liability),
        ),
        patch(
            "routstr.wallet.db.total_user_liability",
            AsyncMock(return_value=total_liability),
        ),
    ):
        assert await _owner_balance_for_mint_and_unit(MINT_B, "msat", 4_000) == expected


@pytest.mark.asyncio
async def test_payout_sends_the_smaller_wallets_surplus() -> None:
    send = AsyncMock(return_value=236_000)
    with (
        _liabilities({MINT_A: 216, MINT_B: 34}, total_sats=250),
        patch.object(settings, "min_payout_sat", 50),
        patch.object(settings, "max_payout_sat", 250_000),
        _wallet_db({MINT_A: 400, MINT_B: 270}),
        patch(
            "routstr.wallet.get_proofs_per_mint_and_unit",
            Mock(return_value=[Mock(amount=270)]),
        ),
        patch(
            "routstr.wallet.slow_filter_spend_proofs",
            AsyncMock(side_effect=lambda proofs, wallet: proofs),
        ),
        patch("routstr.wallet.asyncio.sleep", AsyncMock()),
        patch("routstr.wallet.raw_send_to_lnurl", send),
    ):
        await _payout_mint_and_unit(MINT_B, "sat")
    assert send.await_args is not None
    assert send.await_args.kwargs["amount"] == 236


@contextmanager
def _primary_payout(accrued_fee_msats: int, send: AsyncMock) -> Iterator[None]:
    with (
        _liabilities({MINT_A: 216, MINT_B: 34}, total_sats=250),
        patch.object(settings, "min_payout_sat", 50),
        patch.object(settings, "max_payout_sat", 250_000),
        _wallet_db({MINT_A: 400, MINT_B: 270}),
        patch(
            "routstr.wallet.get_proofs_per_mint_and_unit",
            Mock(return_value=[Mock(amount=400)]),
        ),
        patch(
            "routstr.wallet.slow_filter_spend_proofs",
            AsyncMock(side_effect=lambda proofs, wallet: proofs),
        ),
        patch(
            "routstr.wallet.db.get_routstr_fee",
            AsyncMock(
                return_value=SimpleNamespace(
                    accumulated_msats=accrued_fee_msats, payout_in_progress_msats=0
                )
            ),
        ),
        patch("routstr.wallet.asyncio.sleep", AsyncMock()),
        patch("routstr.wallet.raw_send_to_lnurl", send),
    ):
        yield


@pytest.mark.asyncio
async def test_primary_mint_payout_leaves_the_accrued_platform_fee() -> None:
    """The fee payout draws on the same surplus; the operator must not drain it."""
    send = AsyncMock(return_value=83_000)
    with _primary_payout(accrued_fee_msats=100_500, send=send):
        await _payout_mint_and_unit(MINT_A, "sat")
    assert send.await_args is not None
    # 184 sats of surplus minus 100.5 sats of accrued fee, in whole sats.
    assert send.await_args.kwargs["amount"] == 83


@pytest.mark.asyncio
async def test_primary_mint_payout_holds_when_the_fee_covers_the_surplus() -> None:
    send = AsyncMock()
    with _primary_payout(accrued_fee_msats=150_000, send=send):
        await _payout_mint_and_unit(MINT_A, "sat")
    send.assert_not_awaited()
