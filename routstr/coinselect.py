"""Coin selection with cashu's result but without its per-coin cost.

cashu 0.21's ``WalletTransactions.coinselect`` sorts, filters and sums every
remaining coin again for each coin it picks, and recurses per pick. With tens
of thousands of small coins that blocks the event loop for many seconds.
"""

from collections.abc import Callable
from itertools import accumulate

from cashu.core.base import Proof


def select_coins(
    proofs: list[Proof],
    amount: int | float,
    *,
    input_fee_ppk: Callable[[Proof], int] | None,
) -> list[Proof]:
    """Return the coins cashu's ``coinselect`` returns, after a single sort.

    Each step of cashu's recursion works on a tail of the coins sorted by
    descending amount: it takes the largest coin not above what is still
    needed, and remembers the smallest coin above it. If the rest of the tail
    cannot cover the need, the innermost step holding such a bigger coin
    returns that one instead of its own picks. The fee arithmetic is cashu's,
    so that both round alike. Pass ``input_fee_ppk`` to cover input fees.
    """
    coins = sorted(proofs, key=lambda proof: proof.amount, reverse=True)
    total = len(coins)
    # tail_sums[i] is the value of coins[i:].
    tail_sums = [*accumulate((coin.amount for coin in reversed(coins)), initial=0)]
    tail_sums.reverse()

    steps: list[tuple[int | float, Proof, Proof | None]] = []
    selected: list[Proof] = []
    needed = amount
    start = 0
    while tail_sums[start] >= needed:
        bigger: Proof | None = None
        position = start
        while position < total and coins[position].amount > needed:
            # Of equal coins cashu takes the first one.
            if bigger is None or coins[position].amount < bigger.amount:
                bigger = coins[position]
            position += 1
        if position == total:
            selected = [bigger] if bigger is not None else []
            break
        coin = coins[position]
        steps.append((needed, coin, bigger))
        fee_ppk = input_fee_ppk(coin) if input_fee_ppk is not None else 0
        needed -= coin.amount - fee_ppk / 1000
        start = position + 1
        if needed <= 0:
            break

    # Unwind innermost first; selected is kept reversed to append in O(1).
    selected_sum = sum(coin.amount for coin in selected)
    for step_needed, coin, bigger in reversed(steps):
        selected.append(coin)
        selected_sum += coin.amount
        if selected_sum < step_needed and bigger is not None:
            selected = [bigger]
            selected_sum = bigger.amount
    selected.reverse()
    return selected
