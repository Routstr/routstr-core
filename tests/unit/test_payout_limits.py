from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from routstr.core.settings import settings
from routstr.wallet import _payout_mint_and_unit


@asynccontextmanager
async def session() -> AsyncIterator[Mock]:
    yield Mock()


@pytest.mark.asyncio
@pytest.mark.parametrize("unit,scale", [("sat", 1), ("msat", 1000)])
@pytest.mark.parametrize(
    "balance,liability,expected",
    [(1000, 0, 100), (80, 30000, 50), (20, 20000, None), (0, 0, None), (10, 0, None)],
)
async def test_payout_limits_and_proof_refresh(
    unit: str, scale: int, balance: int, liability: int, expected: int | None
) -> None:
    send = AsyncMock()
    get_wallet = AsyncMock()
    check = AsyncMock(side_effect=lambda ps, w: ps)
    sleep = AsyncMock()
    with (
        patch.object(settings, "min_payout_sat", 10),
        patch.object(settings, "max_payout_sat", 100),
        patch("routstr.wallet.get_wallet", get_wallet),
        patch(
            "routstr.wallet.get_proofs_per_mint_and_unit",
            return_value=[Mock(amount=balance * scale)],
        ),
        patch("routstr.wallet.slow_filter_spend_proofs", check),
        patch("routstr.wallet.db.create_session", session),
        patch(
            "routstr.wallet.db.total_user_liability", AsyncMock(return_value=liability)
        ),
        patch(
            "routstr.wallet.db.user_liability_for_mint_and_unit",
            AsyncMock(return_value=liability),
        ),
        patch(
            "routstr.wallet.db.get_routstr_fee",
            AsyncMock(
                return_value=SimpleNamespace(
                    accumulated_msats=0, payout_in_progress_msats=0
                )
            ),
        ),
        patch("routstr.wallet.asyncio.sleep", sleep),
        patch("routstr.wallet.raw_send_to_lnurl", send),
    ):
        await _payout_mint_and_unit("https://mint.test", unit)
    # Later awaits belong to the other-wallet scan, which forces a reload too.
    assert get_wallet.await_args_list[0] == call(
        "https://mint.test", unit, force_reload_proofs=True
    )
    if expected is None:
        send.assert_not_awaited()
    else:
        assert send.await_args is not None
        assert send.await_args.kwargs["amount"] == expected * scale
    if balance <= 10:
        check.assert_not_awaited()
        sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_proof_check_never_pays_partial_balance() -> None:
    send = AsyncMock()
    with (
        patch("routstr.wallet.get_wallet", AsyncMock()),
        patch(
            "routstr.wallet.get_proofs_per_mint_and_unit",
            return_value=[Mock(amount=1_000_000)],
        ),
        patch(
            "routstr.wallet.slow_filter_spend_proofs",
            AsyncMock(side_effect=ValueError("Invalid proof-state response")),
        ),
        patch("routstr.wallet.raw_send_to_lnurl", send),
    ):
        await _payout_mint_and_unit("https://mint.test", "sat")
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_payout_asks_only_for_what_one_melt_can_carry() -> None:
    # Asking for all of it first gets the second invoice refused (429), and
    # every later payout from a wallet of small coins repeats that.
    send = AsyncMock(return_value=0)
    proofs = [Mock(amount=amount) for amount in (1, 8, 2, 4)]
    with (
        patch.object(settings, "min_payout_sat", 1),
        patch("routstr.wallet.cashu_settings.mint_max_request_length", 3),
        patch("routstr.wallet.get_wallet", AsyncMock()),
        patch("routstr.wallet.get_proofs_per_mint_and_unit", return_value=proofs),
        patch(
            "routstr.wallet.slow_filter_spend_proofs", AsyncMock(return_value=proofs)
        ),
        patch(
            "routstr.wallet._owner_balance_for_mint_and_unit",
            AsyncMock(return_value=15),
        ),
        patch("routstr.wallet.asyncio.sleep", AsyncMock()),
        patch("routstr.wallet.raw_send_to_lnurl", send),
    ):
        await _payout_mint_and_unit("https://mint.test", "sat")
    assert send.await_args is not None
    assert send.await_args.kwargs["amount"] == 14
