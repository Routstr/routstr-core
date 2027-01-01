"""routstr's coin selection must pick exactly what cashu's picks, in linear work."""

import random
import time
from types import SimpleNamespace
from typing import Any

import pytest
from cashu.core.base import Unit
from cashu.core.settings import settings as cashu_settings
from cashu.wallet.wallet import Wallet as CashuWallet

from routstr.wallet import Wallet


def _wallet(cls: Any, fees: dict[str, int]) -> Any:
    wallet: Any = object.__new__(cls)
    wallet.unit = Unit.sat
    wallet.keysets = {
        keyset_id: SimpleNamespace(id=keyset_id, unit=Unit.sat, input_fee_ppk=fee)
        for keyset_id, fee in fees.items()
    }
    return wallet


def _coins(amounts: list[int], keyset_ids: list[str]) -> list[Any]:
    return [
        SimpleNamespace(id=keyset_id, amount=amount, secret=str(i), reserved=False)
        for i, (amount, keyset_id) in enumerate(zip(amounts, keyset_ids))
    ]


@pytest.mark.parametrize("include_fees", [False, True])
def test_selects_the_same_coins_as_cashu(include_fees: bool) -> None:
    rng = random.Random(876)
    outcomes = {"empty": 0, "exact": 0, "over": 0, "short": 0}
    for _ in range(4000):
        fees = {"a": rng.choice([0, 1, 100, 1000]), "b": rng.choice([0, 100, 2500])}
        denominations = rng.choice(
            [[1, 2, 4, 8], [2**i for i in range(12)], [4, 8, 64], [3, 5, 7, 50]]
        )
        count = rng.randint(0, 60)
        coins = _coins(
            rng.choices(denominations, k=count), rng.choices(["a", "b"], k=count)
        )
        total = sum(coin.amount for coin in coins)
        amount = rng.randint(0, total + 3)

        expected = _wallet(CashuWallet, fees).coinselect(
            coins, amount, include_fees=include_fees
        )
        selected = _wallet(Wallet, fees).coinselect(
            coins, amount, include_fees=include_fees
        )

        # The same coins in the same order, so amounts, input counts, fees and
        # the keysets drained are all unchanged.
        assert [c.secret for c in selected] == [c.secret for c in expected]
        picked = sum(coin.amount for coin in selected)
        outcomes[
            "empty"
            if not selected
            else "exact"
            if picked == amount
            else "over"
            if picked > amount
            else "short"
        ] += 1
    assert outcomes["empty"] and outcomes["exact"] and outcomes["over"]


def test_selection_from_a_dust_wallet_does_not_resort_per_coin() -> None:
    rng = random.Random(1)
    count = 38_000
    coins = _coins(rng.choices([1, 2], k=count), ["a"] * count)
    wallet = _wallet(Wallet, {"a": 100})

    started = time.perf_counter()
    selected = wallet.coinselect(coins, 818, include_fees=True)
    elapsed = time.perf_counter() - started

    assert len(selected) > 400
    # cashu's version takes several seconds here; this one tens of milliseconds.
    assert elapsed < 1


def test_selection_beyond_the_mint_input_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cashu_settings, "mint_max_request_length", 1200)
    wallet = _wallet(Wallet, {"a": 0})
    coins = _coins([1] * 3000, ["a"] * 3000)

    # cashu would overflow the stack for the first one already.
    assert len(wallet.coinselect(coins, 1200)) == 1200
    with pytest.raises(RecursionError, match="1201 inputs"):
        wallet.coinselect(coins, 1201)
