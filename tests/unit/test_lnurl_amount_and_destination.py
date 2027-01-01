"""LNURL payments must verify the invoice amount and the destination.

Findings 4 and 5 ship together: the amount check is what makes it safe to
hand an LNURL a set of unreserved proofs, and reserving only after that check
is what stops a pre-dispatch failure from stranding proofs.
"""

import asyncio
import math
import socket
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from cashu.core.base import MeltQuoteState

from routstr.mint import MintCooldownError, MintRateGuard
from routstr.payment import lnurl as lnurl_module
from routstr.payment.lnurl import (
    InvoiceRateLimitedError,
    LNURLError,
    get_lnurl_data,
    get_lnurl_invoice,
    raw_send_to_lnurl,
)
from routstr.wallet import (
    NoSpendableMint,
    periodic_payout,
    periodic_routstr_fee_payout,
    send_to_lnurl,
)

LNURL_DATA = {
    "callback_url": "https://ln.tld/cb",
    "min_sendable": 1_000,
    "max_sendable": 100_000_000,
}


@pytest.fixture(autouse=True)
def no_melt_change_records() -> Iterator[None]:
    """The wallets here are mocks, with no database to record blank outputs in."""
    with (
        patch("routstr.payment.lnurl.record_melt_change_outputs", AsyncMock()),
        patch("routstr.payment.lnurl.forget_melt_change_outputs", AsyncMock()),
        patch("routstr.payment.lnurl.recover_melt_change", AsyncMock(return_value=0)),
    ):
        yield


EXPECTED_QUOTE_SAT = 999


def _wallet(
    quote_amount: int | None = None,
) -> tuple[MagicMock, list[MagicMock]]:
    proofs = [MagicMock(amount=1000, reserved=False)]
    wallet = MagicMock(url="https://mint.test")
    wallet.get_fees_for_proofs.return_value = 0
    if quote_amount is None:
        wallet.melt_quote = AsyncMock(
            side_effect=[
                MagicMock(fee_reserve=1, quote="q", amount=1000),
                MagicMock(fee_reserve=1, quote="q", amount=EXPECTED_QUOTE_SAT),
            ]
        )
    else:
        wallet.melt_quote = AsyncMock(
            return_value=MagicMock(fee_reserve=1, quote="q", amount=quote_amount)
        )
    wallet.select_to_send = AsyncMock(return_value=(proofs, None))
    wallet.get_fees_for_proofs = MagicMock(return_value=0)
    wallet.melt = AsyncMock(return_value=MagicMock(state=MeltQuoteState.paid))
    wallet.set_reserved_for_send = AsyncMock()
    return wallet, proofs


def _lnurl_patches() -> tuple[Any, Any]:
    return (
        patch(
            "routstr.payment.lnurl.get_lnurl_data",
            AsyncMock(return_value=LNURL_DATA),
        ),
        patch(
            "routstr.payment.lnurl.get_lnurl_invoice",
            AsyncMock(return_value=("lnbc1...", {})),
        ),
    )


def _mock_client(handler: Callable[[httpx.Request], httpx.Response]) -> Any:
    real_client = httpx.AsyncClient

    def factory(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handler))

    return patch.object(lnurl_module.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quote_amount", [EXPECTED_QUOTE_SAT + 1, EXPECTED_QUOTE_SAT * 5]
)
async def test_raw_send_to_lnurl_rejects_oversized_invoice(quote_amount: int) -> None:
    wallet, proofs = _wallet(quote_amount)
    data_patch, invoice_patch = _lnurl_patches()

    with data_patch, invoice_patch, pytest.raises(LNURLError, match="invoice amount"):
        await raw_send_to_lnurl(wallet, proofs, "owner@ln.tld", "sat", amount=1000)

    wallet.select_to_send.assert_not_awaited()
    wallet.melt.assert_not_awaited()


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_rejects_undersized_invoice() -> None:
    wallet, proofs = _wallet(EXPECTED_QUOTE_SAT - 1)
    data_patch, invoice_patch = _lnurl_patches()

    with data_patch, invoice_patch, pytest.raises(LNURLError, match="invoice amount"):
        await raw_send_to_lnurl(wallet, proofs, "owner@ln.tld", "sat", amount=1000)

    wallet.select_to_send.assert_not_awaited()
    wallet.melt.assert_not_awaited()


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_rejects_invoice_before_quote_checkpoint() -> None:
    wallet, proofs = _wallet(EXPECTED_QUOTE_SAT * 2)
    checkpoint = AsyncMock()
    data_patch, invoice_patch = _lnurl_patches()

    with data_patch, invoice_patch, pytest.raises(LNURLError):
        await raw_send_to_lnurl(
            wallet,
            proofs,
            "owner@ln.tld",
            "sat",
            amount=1000,
            on_melt_quote=checkpoint,
        )

    checkpoint.assert_not_awaited()


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_accepts_exact_invoice() -> None:
    wallet, proofs = _wallet()
    data_patch, invoice_patch = _lnurl_patches()

    with data_patch, invoice_patch:
        paid = await raw_send_to_lnurl(
            wallet, proofs, "owner@ln.tld", "sat", amount=1000
        )

    assert paid == EXPECTED_QUOTE_SAT * 1000
    wallet.select_to_send.assert_not_awaited()
    wallet.set_reserved_for_send.assert_awaited_once_with(proofs, reserved=True)
    wallet.melt.assert_awaited_once()


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_msat_unit_compares_in_wallet_unit() -> None:
    wallet, proofs = _wallet()
    proofs[0].amount = 1_000_000
    wallet.melt_quote = AsyncMock(
        side_effect=[
            MagicMock(fee_reserve=1, quote="q", amount=1_000_000),
            MagicMock(fee_reserve=1, quote="q", amount=999_999),
        ]
    )
    data_patch, invoice_patch = _lnurl_patches()

    with data_patch, invoice_patch:
        paid = await raw_send_to_lnurl(
            wallet, proofs, "owner@ln.tld", "msat", amount=1_000_000
        )

    assert paid == 999_999


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_requotes_for_exact_input_fees_without_recursion() -> (
    None
):
    proofs = [MagicMock(amount=1, reserved=False) for _ in range(500)]
    wallet = MagicMock(url="https://mint.test")
    wallet.get_fees_for_proofs = MagicMock(
        side_effect=lambda selected: math.ceil(len(selected) / 100)
    )
    wallet.melt_quote = AsyncMock(
        side_effect=[
            # First invoice already excludes the 5 sat input fee.
            MagicMock(fee_reserve=10, quote="q1", amount=495),
            MagicMock(fee_reserve=10, quote="q2", amount=485),
        ]
    )
    wallet.melt = AsyncMock(return_value=MagicMock(state=MeltQuoteState.paid))
    wallet.set_reserved_for_send = AsyncMock()
    checkpoint = AsyncMock()
    data_patch, invoice_patch = _lnurl_patches()

    with data_patch, invoice_patch:
        paid = await raw_send_to_lnurl(
            wallet,
            proofs,
            "owner@ln.tld",
            "sat",
            amount=500,
            on_melt_quote=checkpoint,
        )

    assert paid == 485_000
    assert wallet.melt_quote.await_count == 2
    checkpoint.assert_awaited_once_with("q2", "lnbc1...", 485, 500)
    wallet.select_to_send.assert_not_called()
    selected = wallet.melt.await_args.kwargs["proofs"]
    assert sum(proof.amount for proof in selected) == 500
    assert 485 + 10 + wallet.get_fees_for_proofs(selected) == 500


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_aborts_on_rate_limited_invoice_without_waiting() -> (
    None
):
    """Callers hold the wallet lock, so a 429 must surface at once, unmelted."""
    wallet, proofs = _wallet()
    amounts: list[str] = []
    checkpoint = AsyncMock()

    def handler(request: httpx.Request) -> httpx.Response:
        amounts.append(request.url.params["amount"])
        if len(amounts) == 2:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, json={"pr": f"invoice-{len(amounts)}"})

    with (
        patch.object(lnurl_module, "get_lnurl_data", return_value=LNURL_DATA),
        patch.object(lnurl_module, "_require_public_https_destination"),
        patch.object(lnurl_module.asyncio, "sleep", AsyncMock()) as sleep,
        _mock_client(handler),
        pytest.raises(httpx.HTTPStatusError) as exc,
    ):
        await raw_send_to_lnurl(
            wallet,
            proofs,
            "owner@ln.tld",
            "sat",
            amount=1000,
            on_melt_quote=checkpoint,
        )

    assert exc.value.response.status_code == 429
    assert isinstance(exc.value, InvoiceRateLimitedError)
    assert amounts == ["1000000", "999000"]
    sleep.assert_not_awaited()
    checkpoint.assert_not_awaited()
    wallet.set_reserved_for_send.assert_not_awaited()
    wallet.melt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "retry_after"), [(429, None), (429, "3"), (500, "3")]
)
async def test_get_lnurl_invoice_fails_without_retrying(
    status: int, retry_after: str | None
) -> None:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    handler = MagicMock(side_effect=lambda _: httpx.Response(status, headers=headers))
    with (
        patch.object(lnurl_module, "_require_public_https_destination"),
        patch.object(lnurl_module.asyncio, "sleep", AsyncMock()) as sleep,
        _mock_client(handler),
        pytest.raises(httpx.HTTPStatusError) as exc,
    ):
        await get_lnurl_invoice("https://ln.tld/cb", 1000)

    assert exc.value.response.status_code == status
    assert isinstance(exc.value, InvoiceRateLimitedError) is (status == 429)
    assert handler.call_count == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_limited_payout_keeps_fee_estimate_for_later_payouts() -> None:
    """The reserve learned before the 429 lets every later payout size its
    invoice in one request, and a successful payout does not forget it."""
    amounts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        amounts.append(request.url.params["amount"])
        if len(amounts) == 2:
            return httpx.Response(429)
        return httpx.Response(200, json={"pr": f"invoice-{len(amounts)}"})

    limited_wallet, limited_proofs = _wallet()
    # Reserve 1 on the 1000 sat quote leaves 999; reserve 1 on that 999 sat
    # quote then scales up to 2 sat for a 1000 sat budget.
    payouts = [_wallet(999), _wallet(998)]

    with (
        patch.object(lnurl_module, "get_lnurl_data", return_value=LNURL_DATA),
        patch.object(lnurl_module, "_require_public_https_destination"),
        _mock_client(handler),
    ):
        with pytest.raises(InvoiceRateLimitedError):
            await raw_send_to_lnurl(
                limited_wallet,
                limited_proofs,
                "owner@ln.tld",
                "sat",
                amount=1000,
                scale_fee_reserve=True,
            )
        paid = [
            await raw_send_to_lnurl(
                wallet,
                proofs,
                "owner@ln.tld",
                "sat",
                amount=1000,
                scale_fee_reserve=True,
            )
            for wallet, proofs in payouts
        ]

    limited_wallet.melt.assert_not_awaited()
    # Two requests for the rate-limited payout, then one per later payout.
    assert amounts == ["1000000", "999000", "999000", "998000"]
    assert paid == [999_000, 998_000]
    for wallet, _ in payouts:
        wallet.melt_quote.assert_awaited_once()
        wallet.melt.assert_awaited_once()


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_sizes_next_invoice_from_last_mint_quote() -> None:
    amounts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        amounts.append(request.url.params["amount"])
        return httpx.Response(200, json={"pr": f"invoice-{len(amounts)}"})

    first_wallet, first_proofs = _wallet()
    # Reserve 1 on a 999 sat quote scales up to 2 sat for a 1000 sat budget.
    second_wallet, second_proofs = _wallet(998)

    with (
        patch.object(lnurl_module, "get_lnurl_data", return_value=LNURL_DATA),
        patch.object(lnurl_module, "_require_public_https_destination"),
        _mock_client(handler),
    ):
        await raw_send_to_lnurl(
            first_wallet,
            first_proofs,
            "owner@ln.tld",
            "sat",
            amount=1000,
            scale_fee_reserve=True,
        )
        paid = await raw_send_to_lnurl(
            second_wallet,
            second_proofs,
            "owner@ln.tld",
            "sat",
            amount=1000,
            scale_fee_reserve=True,
        )

    assert amounts == ["1000000", "999000", "998000"]
    assert paid == 998_000
    second_wallet.melt_quote.assert_awaited_once()


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_ignores_learned_reserve_by_default() -> None:
    """Refunds settle the full amount, so a reserve learned from a small quote
    (fixed floor, high ratio) must not shrink the invoice."""
    amounts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        amounts.append(request.url.params["amount"])
        return httpx.Response(200, json={"pr": f"invoice-{len(amounts)}"})

    lnurl_module._LAST_MELT_FEE_RESERVE["https://mint.test"] = (10, 2)
    wallet, proofs = _wallet()

    with (
        patch.object(lnurl_module, "get_lnurl_data", return_value=LNURL_DATA),
        patch.object(lnurl_module, "_require_public_https_destination"),
        _mock_client(handler),
    ):
        paid = await raw_send_to_lnurl(
            wallet, proofs, "owner@ln.tld", "sat", amount=1000
        )

    assert amounts == ["1000000", "999000"]
    assert paid == 999_000
    assert lnurl_module._LAST_MELT_FEE_RESERVE["https://mint.test"] == (10, 2)


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_recovers_from_reserve_learned_on_a_tiny_payout() -> (
    None
):
    """A quote whose fixed reserve floor exceeds its amount must not shrink
    every later payout to the LNURL minimum."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"pr": request.url.params["amount"]})

    async def melt_quote(invoice: str) -> MagicMock:
        amount = int(invoice) // 1000
        return MagicMock(quote="q", amount=amount, fee_reserve=max(2, amount // 100))

    wallet, proofs = _wallet()
    wallet.melt_quote = AsyncMock(side_effect=melt_quote)

    with (
        patch.object(lnurl_module, "get_lnurl_data", return_value=LNURL_DATA),
        patch.object(lnurl_module, "_require_public_https_destination"),
        _mock_client(handler),
    ):
        paid = [
            await raw_send_to_lnurl(
                wallet,
                proofs,
                "owner@ln.tld",
                "sat",
                amount=budget,
                scale_fee_reserve=True,
            )
            for budget in (3, 1000)
        ]

    assert paid == [1_000, 990_000]


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_requires_an_explicit_amount() -> None:
    wallet, proofs = _wallet()
    data_patch, invoice_patch = _lnurl_patches()

    with data_patch, invoice_patch, pytest.raises(ValueError, match="amount"):
        await raw_send_to_lnurl(wallet, proofs, "owner@ln.tld", "sat")

    wallet.select_to_send.assert_not_awaited()
    wallet.melt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    [
        "owner@127.0.0.1",
        "owner@localhost",
        "owner@10.0.0.5",
        "owner@[::1]",
        "http://ln.tld/lnurlp/owner",
    ],
)
async def test_get_lnurl_data_rejects_non_public_destination(address: str) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(
            200, json={"tag": "payRequest", "callback": "https://x/y"}
        )

    with _mock_client(handler), pytest.raises(LNURLError):
        await get_lnurl_data(address)

    assert requested == []


@pytest.mark.asyncio
async def test_get_lnurl_data_rejects_redirect_to_private_host() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "ln.tld":
            return httpx.Response(
                302, headers={"location": "https://169.254.169.254/latest/meta-data"}
            )
        return httpx.Response(
            200, json={"tag": "payRequest", "callback": "https://x/y"}
        )

    with _mock_client(handler), pytest.raises(LNURLError, match="destination"):
        await get_lnurl_data("owner@ln.tld")


@pytest.mark.asyncio
async def test_get_lnurl_data_rejects_downgrade_redirect() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "https":
            return httpx.Response(302, headers={"location": "http://ln.tld/plain"})
        return httpx.Response(
            200, json={"tag": "payRequest", "callback": "https://x/y"}
        )

    with _mock_client(handler), pytest.raises(LNURLError, match="destination"):
        await get_lnurl_data("owner@ln.tld")


@pytest.mark.asyncio
async def test_get_lnurl_data_rejects_private_callback_url() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"tag": "payRequest", "callback": "http://127.0.0.1:8000/cb"}
        )

    with _mock_client(handler), pytest.raises(LNURLError, match="destination"):
        await get_lnurl_data("owner@ln.tld")


@pytest.mark.asyncio
async def test_get_lnurl_data_error_does_not_leak_response_body() -> None:
    secret = "SUPERSECRETBODYMARKER"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"tag": secret, "callback": secret})

    with _mock_client(handler), pytest.raises(LNURLError) as excinfo:
        await get_lnurl_data("owner@ln.tld")

    assert secret not in str(excinfo.value)


@pytest.mark.asyncio
async def test_get_lnurl_invoice_error_does_not_leak_response_body() -> None:
    secret = "SUPERSECRETBODYMARKER"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"reason": secret, "internal": secret})

    with _mock_client(handler), pytest.raises(LNURLError) as excinfo:
        await get_lnurl_invoice("https://ln.tld/cb", 1000)

    assert secret not in str(excinfo.value)


@pytest.mark.asyncio
async def test_get_lnurl_invoice_rejects_redirect_to_private_host() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "ln.tld":
            return httpx.Response(302, headers={"location": "https://192.168.1.1/cb"})
        return httpx.Response(200, json={"pr": "lnbc1..."})

    with _mock_client(handler), pytest.raises(LNURLError, match="destination"):
        await get_lnurl_invoice("https://ln.tld/cb", 1000)


@pytest.mark.asyncio
async def test_send_to_lnurl_does_not_reserve_before_lnurl_validation() -> None:
    from routstr import wallet as wallet_module

    wallet, proofs = _wallet()

    with (
        patch.object(
            wallet_module,
            "find_trusted_mint_with_funds",
            AsyncMock(return_value="https://mint.test"),
        ),
        patch.object(wallet_module, "get_wallet", AsyncMock(return_value=wallet)),
        patch.object(
            wallet_module,
            "get_proofs_per_mint_and_unit",
            MagicMock(return_value=proofs),
        ),
        patch.object(
            wallet_module,
            "raw_send_to_lnurl",
            AsyncMock(side_effect=LNURLError("destination rejected")),
        ) as raw_send,
        pytest.raises(LNURLError),
    ):
        await wallet_module.send_to_lnurl(
            1000, "sat", "https://mint.test", "owner@ln.tld"
        )

    wallet.select_to_send.assert_not_awaited()
    assert raw_send.await_args is not None
    assert raw_send.await_args.args[1] is proofs
    assert raw_send.await_args.kwargs["amount"] == 1000


def _patch_getaddrinfo(ip: str) -> Any:
    """Force DNS resolution of any hostname to a single fixed IP."""

    async def fake_getaddrinfo(host: str, port: int, **_kw: object) -> list[Any]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))
        ]

    loop = MagicMock()
    loop.getaddrinfo = fake_getaddrinfo
    return patch.object(lnurl_module.asyncio, "get_running_loop", return_value=loop)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "private_ip", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1"]
)
async def test_guard_rejects_public_hostname_resolving_to_private(
    private_ip: str,
) -> None:
    """A public-looking name must be rejected when DNS points it inward (SSRF)."""
    with (
        _patch_getaddrinfo(private_ip),
        pytest.raises(LNURLError, match="public host"),
    ):
        await lnurl_module._require_public_https_destination(
            httpx.URL("https://totally-public.example.com/cb")
        )


@pytest.mark.asyncio
async def test_guard_allows_public_hostname_resolving_to_public() -> None:
    with _patch_getaddrinfo("93.184.216.34"):
        await lnurl_module._require_public_https_destination(
            httpx.URL("https://totally-public.example.com/cb")
        )


@pytest.mark.asyncio
async def test_get_lnurl_data_rejects_oversized_response() -> None:
    big = b"x" * (lnurl_module._MAX_LNURL_RESPONSE_BYTES + 1)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=big)

    with (
        _patch_getaddrinfo("93.184.216.34"),
        _mock_client(handler),
        pytest.raises(LNURLError, match="size limit"),
    ):
        await get_lnurl_data("owner@ln.tld")


def test_select_melt_proofs_ignores_fees_for_unneeded_wallet_proofs() -> None:
    from routstr.payment.lnurl import _select_melt_proofs

    wallet = MagicMock()
    wallet.get_fees_for_proofs = MagicMock(side_effect=lambda selected: len(selected))
    proofs = [MagicMock(amount=2048, reserved=False) for _ in range(1100)]

    selected, shortfall = _select_melt_proofs(
        wallet,
        proofs,
        quote_amount=1061,
        fee_reserve=1,
        gross_budget=1061,
    )

    assert selected is None
    assert shortfall == 2
    assert wallet.get_fees_for_proofs.call_count == 1


def test_select_melt_proofs_respects_mint_input_limit() -> None:
    from cashu.core.settings import settings as cashu_settings

    from routstr.payment.lnurl import _select_melt_proofs

    limit = cashu_settings.mint_max_request_length
    wallet = MagicMock()
    wallet.get_fees_for_proofs = MagicMock(return_value=0)
    proofs = [MagicMock(amount=1, reserved=False) for _ in range(limit + 563)]

    selected, shortfall = _select_melt_proofs(
        wallet,
        proofs,
        quote_amount=limit + 563,
        fee_reserve=0,
        gross_budget=limit + 563,
    )

    assert selected is None
    assert shortfall == 563


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_pays_what_the_input_limit_allows() -> None:
    from cashu.core.settings import settings as cashu_settings

    limit = cashu_settings.mint_max_request_length
    proofs = [MagicMock(amount=1, reserved=False) for _ in range(limit + 563)]
    wallet = MagicMock(url="https://mint.test")
    wallet.get_fees_for_proofs = MagicMock(return_value=0)
    wallet.melt = AsyncMock(return_value=MagicMock(state=MeltQuoteState.paid))
    wallet.set_reserved_for_send = AsyncMock()

    requested: list[int] = []

    async def invoice(_callback: str, amount_msat: int) -> tuple[str, dict]:
        requested.append(amount_msat)
        return "lnbc1...", {}

    async def melt_quote(invoice: str) -> MagicMock:
        return MagicMock(fee_reserve=0, quote="q", amount=requested[-1] // 1000)

    wallet.melt_quote = AsyncMock(side_effect=melt_quote)

    with (
        patch(
            "routstr.payment.lnurl.get_lnurl_data", AsyncMock(return_value=LNURL_DATA)
        ),
        patch(
            "routstr.payment.lnurl.get_lnurl_invoice", AsyncMock(side_effect=invoice)
        ),
    ):
        paid = await raw_send_to_lnurl(
            wallet, proofs, "owner@ln.tld", "sat", amount=limit + 563
        )

    assert paid == limit * 1000
    assert len(wallet.melt.await_args.kwargs["proofs"]) == limit


# Minibits allows one invoice request per address in this many seconds.
_LNURL_RATE_LIMIT_WINDOW = 10
_PAYOUT_INTERVAL = 987


class _PayoutCycleDone(Exception):
    """Raised by the patched sleep when the second payout cycle would start."""


class _PayoutCycle:
    """Fake LNURL server, wallet lock and sleep for one payout cycle.

    ``events`` holds the ordered lock/unlock/invoice events, with every sleep
    taken in between as a float. ``logger`` replaces the wallet module's.
    """

    def __init__(self, invoice_statuses: list[int]) -> None:
        self.events: list[str | float] = []
        self.amounts: list[str] = []
        self.logger = MagicMock()
        self._statuses = iter(invoice_statuses)
        self._cycles = 0

    def lnurl_server(self, request: httpx.Request) -> httpx.Response:
        self.events.append("invoice")
        self.amounts.append(request.url.params["amount"])
        return httpx.Response(next(self._statuses), json={"pr": "lnbc1..."})

    async def sleep(self, seconds: float) -> None:
        if seconds != _PAYOUT_INTERVAL:
            self.events.append(float(seconds))
            return
        self._cycles += 1
        if self._cycles == 2:
            raise _PayoutCycleDone

    @asynccontextmanager
    async def guard(self) -> AsyncIterator[None]:
        self.events.append("lock")
        try:
            yield
        finally:
            self.events.append("unlock")

    def patches(self, wallet: MagicMock, proofs: list[MagicMock]) -> ExitStack:
        """Patch the wallet module around a payout of ``proofs``."""

        @asynccontextmanager
        async def session() -> AsyncIterator[MagicMock]:
            yield MagicMock()

        stack = ExitStack()
        wallet_patches: dict[str, object] = {
            "asyncio.sleep": self.sleep,
            "wallet_operation_guard": self.guard,
            "logger": self.logger,
            "get_wallet": AsyncMock(return_value=wallet),
            "get_proofs_per_mint_and_unit": MagicMock(return_value=proofs),
            "slow_filter_spend_proofs": AsyncMock(side_effect=lambda proofs, _: proofs),
            "_owner_balance_for_mint_and_unit": AsyncMock(return_value=1000),
            "_record_payout_history": AsyncMock(),
            "_settle_payout_history": AsyncMock(),
            "db.create_session": session,
        }
        for target, replacement in wallet_patches.items():
            stack.enter_context(patch(f"routstr.wallet.{target}", replacement))
        stack.enter_context(
            patch.object(lnurl_module, "get_lnurl_data", return_value=LNURL_DATA)
        )
        stack.enter_context(
            patch.object(lnurl_module, "_require_public_https_destination")
        )
        stack.enter_context(_mock_client(self.lnurl_server))
        return stack


async def _run_payout_cycle(
    wallet: MagicMock,
    proofs: list[MagicMock],
    *,
    mints: list[str],
    invoice_statuses: list[int],
) -> _PayoutCycle:
    """Run one periodic_payout cycle against a fake LNURL server."""
    from routstr.core.settings import settings

    cycle = _PayoutCycle(invoice_statuses)
    with cycle.patches(wallet, proofs) as stack:
        for name, value in {
            "cashu_mints": mints,
            "primary_mint": mints[0],
            "receive_ln_address": "owner@ln.tld",
            "payout_interval_seconds": _PAYOUT_INTERVAL,
            "min_payout_sat": 10,
        }.items():
            stack.enter_context(patch.object(settings, name, value))
        for target, replacement in {
            "_payout_units": AsyncMock(return_value=["sat"]),
            "_reconcile_stale_payout_history": AsyncMock(),
            "db.get_routstr_fee": AsyncMock(
                return_value=MagicMock(accumulated_msats=0)
            ),
        }.items():
            stack.enter_context(patch(f"routstr.wallet.{target}", replacement))
        with pytest.raises(_PayoutCycleDone):
            await periodic_payout()
    return cycle


def _sleeps(events: list[str | float], *, locked: bool) -> list[float]:
    """Sleeps taken while the wallet lock was (or was not) held."""
    held = False
    sleeps: list[float] = []
    for event in events:
        if isinstance(event, float):
            if held is locked:
                sleeps.append(event)
        elif event in ("lock", "unlock"):
            held = event == "lock"
    return sleeps


@pytest.mark.asyncio
async def test_periodic_payout_spaces_invoice_requests_outside_the_wallet_lock() -> (
    None
):
    """Two mints pay the same address: the second request must wait out the
    LNURL rate limit, and wait with the lock released so paid requests run."""
    wallet, proofs = _wallet(1000)
    wallet.melt_quote.return_value.fee_reserve = 0

    cycle = await _run_payout_cycle(
        wallet,
        proofs,
        mints=["http://mint-a:3338", "http://mint-b:3338"],
        invoice_statuses=[200, 200],
    )
    events = cycle.events

    assert cycle.amounts == ["1000000", "1000000"]
    assert wallet.melt.await_count == 2
    first_unlock = events.index("unlock")
    # Nothing to wait for before the first request; the wait for the second
    # falls between the first payout's unlock and the second payout's lock.
    assert _sleeps(events[:first_unlock], locked=False) == []
    assert sum(_sleeps(events, locked=False)) > _LNURL_RATE_LIMIT_WINDOW
    assert all(held < _LNURL_RATE_LIMIT_WINDOW for held in _sleeps(events, locked=True))


@pytest.mark.asyncio
async def test_periodic_payout_reruns_rate_limited_payout_once_outside_the_lock() -> (
    None
):
    wallet, proofs = _wallet()

    cycle = await _run_payout_cycle(
        wallet,
        proofs,
        mints=["http://mint-a:3338"],
        invoice_statuses=[200, 429, 200],
    )
    events = cycle.events

    # The rerun sizes its only invoice from the quote that preceded the 429.
    assert cycle.amounts == ["1000000", "999000", "999000"]
    wallet.melt.assert_awaited_once()
    assert events.count("lock") == 2
    _, rate_limited, rerun = (i for i, e in enumerate(events) if e == "invoice")
    # The lock is released right after the 429 and the wait happens before the
    # rerun takes it again.
    after_rate_limit = events[rate_limited + 1 : rerun]
    assert after_rate_limit[0] == "unlock"
    assert sum(_sleeps(after_rate_limit, locked=False)) > _LNURL_RATE_LIMIT_WINDOW
    assert all(held < _LNURL_RATE_LIMIT_WINDOW for held in _sleeps(events, locked=True))
    cycle.logger.error.assert_not_called()
    cycle.logger.warning.assert_called_once()
    assert "retried" in cycle.logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_periodic_payout_leaves_twice_rate_limited_payout_for_next_cycle() -> (
    None
):
    wallet, proofs = _wallet()

    cycle = await _run_payout_cycle(
        wallet,
        proofs,
        mints=["http://mint-a:3338"],
        invoice_statuses=[429, 429],
    )

    assert cycle.amounts == ["1000000", "1000000"]
    assert cycle.events.count("lock") == 2
    # The spacing before the rerun also counts from a rejected request.
    assert sum(_sleeps(cycle.events, locked=False)) > _LNURL_RATE_LIMIT_WINDOW
    wallet.melt_quote.assert_not_awaited()
    wallet.melt.assert_not_awaited()
    cycle.logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_fee_payout_spaces_invoice_request_outside_the_wallet_lock() -> None:
    """The fee address shares its LNURL host's limit with other payouts, and a
    429 is left for the next cycle without a checkpoint or an alert."""
    seed_wallet, seed_proofs = _wallet(1000)
    seed_wallet.melt_quote.return_value.fee_reserve = 0
    fee_wallet, fee_proofs = _wallet()
    fee = MagicMock(
        accumulated_msats=1_000_000, payout_in_progress_msats=0, payout_started_at=None
    )
    checkpoint = AsyncMock()
    cycle = _PayoutCycle([200, 429])

    with cycle.patches(fee_wallet, fee_proofs) as stack:
        for target, replacement in {
            "routstr.auth.ROUTSTR_FEE_DEFAULT_PAYOUT": 1,
            "routstr.auth.ROUTSTR_FEE_PAYOUT_INTERVAL_SECONDS": _PAYOUT_INTERVAL,
            "routstr.auth.ROUTSTR_LN_ADDRESS": "fees@ln.tld",
            "routstr.wallet.db.get_routstr_fee": AsyncMock(return_value=fee),
            "routstr.wallet.db.reset_routstr_fee": checkpoint,
        }.items():
            stack.enter_context(patch(target, replacement))
        await raw_send_to_lnurl(
            seed_wallet, seed_proofs, "owner@ln.tld", "sat", amount=1000
        )
        with pytest.raises(_PayoutCycleDone):
            await periodic_routstr_fee_payout()

    events = cycle.events
    assert events.count("invoice") == 2
    assert sum(_sleeps(events[: events.index("lock")], locked=False)) > (
        _LNURL_RATE_LIMIT_WINDOW
    )
    assert _sleeps(events, locked=True) == []
    fee_wallet.melt.assert_not_awaited()
    checkpoint.assert_not_awaited()
    cycle.logger.error.assert_not_called()
    cycle.logger.critical.assert_not_called()
    cycle.logger.warning.assert_called_once()


async def _refund(
    cycle: _PayoutCycle,
    *coins: list[int],
    start: list[int] | None = None,
    lifetimes: list[float | None] | None = None,
    lock_wait: float = 0,
    on_melt_quote: AsyncMock | None = None,
) -> int:
    """Refund 1000 sat; the wallet holds ``start`` (one coin of 1000 by
    default) when the refund begins and ``coins`` is what each lock then finds
    left in it. Each melt quote lives as many seconds as ``lifetimes`` says
    (None or 0 is its expiry: it does not expire), and each wait for the
    wallet lock takes ``lock_wait`` seconds."""
    wallet, _ = _wallet()
    found = iter([start or [1000], *coins])
    lifetime = iter(lifetimes or [])
    clock = [time.time()]

    def quote(invoice: str) -> MagicMock:
        life = next(lifetime, None)
        return MagicMock(
            fee_reserve=1,
            quote=f"q{len(cycle.amounts)}",
            amount=int(cycle.amounts[-1]) / 1000,
            expiry=clock[0] + life if life else life,
        )

    @asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        clock[0] += lock_wait
        async with cycle.guard():
            yield

    def melt(**_: object) -> MagicMock:
        cycle.events.append("melt")
        return MagicMock(state=MeltQuoteState.paid)

    wallet.get_fees_for_proofs = lambda proofs: len(proofs) // 10
    wallet.melt_quote = AsyncMock(side_effect=quote)
    wallet.melt = AsyncMock(side_effect=melt)
    with cycle.patches(wallet, []) as stack:
        for name, replacement in {
            "find_trusted_mint_with_funds": AsyncMock(return_value=wallet.url),
            "get_proofs_per_mint_and_unit": lambda *_, **__: [
                MagicMock(amount=amount, reserved=False) for amount in next(found)
            ],
        }.items():
            stack.enter_context(patch(f"routstr.wallet.{name}", replacement))
        stack.enter_context(patch("routstr.wallet.wallet_operation_guard", guard))
        lnurl_time = SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic)
        stack.enter_context(patch.object(lnurl_module, "time", lnurl_time))
        return await send_to_lnurl(
            1000, "sat", wallet.url, "user@ln.tld", on_melt_quote=on_melt_quote
        )


@pytest.mark.asyncio
async def test_refund_never_asks_the_users_server_under_the_wallet_lock() -> None:
    cycle = _PayoutCycle([200, 200, 200])

    # Another payout takes the big coin meanwhile; the small ones cost a fee.
    paid = await _refund(cycle, [1000], [100] * 10, [100] * 10)

    assert paid == 998_000
    look = ["lock", "unlock"]
    refused = ["invoice", "lock", "unlock"]
    paying = ["invoice", "lock", "melt", "unlock"]
    assert cycle.events == [*look, *refused, *refused, *paying]


@pytest.mark.asyncio
@pytest.mark.parametrize("left", [[500], [100] * 10])
async def test_refund_is_not_cut_to_what_others_left_in_the_wallet(
    left: list[int],
) -> None:
    from cashu.core.settings import settings as cashu_settings

    cycle = _PayoutCycle([200])

    # A melt takes five inputs here, so ten coins of 100 can pay only 500.
    with (
        patch.object(cashu_settings, "mint_max_request_length", 5),
        pytest.raises(NoSpendableMint),
    ):
        await _refund(cycle, left)

    assert cycle.events == ["lock", "unlock", "invoice", "lock", "unlock"]


@pytest.mark.asyncio
async def test_refund_asks_for_a_new_invoice_when_its_quote_expired_meanwhile() -> None:
    cycle = _PayoutCycle([200, 200, 200])
    record_quote = AsyncMock()

    # The first quote is about to expire once the wallet is free; an expiry of
    # None or 0 means a quote does not expire.
    paid = await _refund(
        cycle,
        [1000],
        [1000],
        [1000],
        lifetimes=[20, None, 0],
        lock_wait=15,
        on_melt_quote=record_quote,
    )

    assert paid == 999_000
    look = ["lock", "unlock"]
    refused = ["invoice", "lock", "unlock"]
    paying = ["invoice", "lock", "melt", "unlock"]
    assert cycle.events == [*look, *refused, *refused, *paying]
    assert cycle.amounts == ["1000000", "1000000", "999000"]
    record_quote.assert_awaited_once_with("q3", "https://mint.test")


@pytest.mark.asyncio
async def test_refund_gives_up_before_recording_quotes_that_keep_expiring() -> None:
    cycle = _PayoutCycle([200, 200, 200])
    record_quote = AsyncMock()

    with pytest.raises(LNURLError, match="expired"):
        await _refund(
            cycle,
            [1000],
            [1000],
            [1000],
            lifetimes=[20, 20, 20],
            lock_wait=15,
            on_melt_quote=record_quote,
        )

    refused = ["invoice", "lock", "unlock"]
    assert cycle.events == ["lock", "unlock", *refused, *refused, *refused]
    record_quote.assert_not_awaited()


@pytest.mark.asyncio
async def test_refund_melts_at_once_on_a_mint_whose_quotes_outlive_no_margin() -> None:
    """Quotes of 4 seconds are meant for an immediate melt."""
    cycle = _PayoutCycle([200, 200])

    paid = await _refund(cycle, [1000], [1000], lifetimes=[4, 4])

    assert paid == 999_000
    assert cycle.events[-4:] == ["invoice", "lock", "melt", "unlock"]


@pytest.mark.asyncio
async def test_refund_requotes_a_short_quote_once_waiting_took_half_its_life() -> None:
    cycle = _PayoutCycle([200, 200, 200])

    with pytest.raises(LNURLError, match="expired"):
        await _refund(cycle, [1000], [1000], [1000], lifetimes=[4, 4, 4], lock_wait=3)

    assert "melt" not in cycle.events


@pytest.mark.asyncio
async def test_refund_pays_the_fees_coins_that_arrived_meanwhile_save() -> None:
    # A hundred coins of 10 cost 10 in fees; one of 1000 arrives meanwhile.
    cycle = _PayoutCycle([200, 200])
    paid = await _refund(cycle, [1000], [1000], start=[10] * 100)

    assert paid == 999_000
    look = ["lock", "unlock"]
    refused = ["invoice", "lock", "unlock"]
    paying = ["invoice", "lock", "melt", "unlock"]
    assert cycle.events == [*look, *refused, *paying]
    assert cycle.amounts == ["990000", "999000"]
    # As much as when that coin was there from the start.
    assert paid == await _refund(_PayoutCycle([200, 200]), [1000], [1000])


@pytest.mark.asyncio
async def test_refund_follows_coins_that_cost_more_then_less_in_fees() -> None:
    cycle = _PayoutCycle([200, 200, 200])

    paid = await _refund(cycle, [10] * 100, [1000], [1000])

    assert paid == 999_000
    assert cycle.amounts == ["1000000", "989000", "999000"]
    assert cycle.events.count("melt") == 1


@pytest.mark.asyncio
async def test_refund_gets_back_all_that_dearer_coins_took_off_the_invoice() -> None:
    # Coins of 2 cost 52 in fees for an invoice of 1000, but 49 for the 947 left.
    cycle = _PayoutCycle([200, 200, 200])

    paid = await _refund(cycle, [2] * 600, [1000], [1000])

    assert paid == 999_000
    assert cycle.amounts == ["1000000", "947000", "999000"]


@pytest.mark.asyncio
async def test_refund_asks_no_new_invoice_for_less_than_the_fee_reserve() -> None:
    # Ten coins of 100 cost 1 in fees, as much as the reserve.
    cycle = _PayoutCycle([200, 200])

    paid = await _refund(cycle, [100] * 10, [1000], start=[100] * 10)

    assert paid == 998_000
    assert cycle.amounts == ["999000", "998000"]


@pytest.mark.asyncio
async def test_refund_pays_when_the_node_clock_runs_ahead_of_the_mint() -> None:
    cycle = _PayoutCycle([200, 200])

    paid = await _refund(cycle, [1000], [1000], lifetimes=[-30, -30])

    assert paid == 999_000


@pytest.mark.asyncio
async def test_refund_fails_rather_than_underpay_when_coins_keep_changing() -> None:
    cycle = _PayoutCycle([200] * 5)
    record_quote = AsyncMock()
    cheap, dear = [1000], [10] * 100

    with pytest.raises(LNURLError, match="kept changing"):
        await _refund(
            cycle,
            cheap,
            dear,
            cheap,
            dear,
            cheap,
            start=dear,
            on_melt_quote=record_quote,
        )

    refused = ["invoice", "lock", "unlock"]
    assert cycle.events == ["lock", "unlock", *refused * 5]
    assert cycle.amounts == ["990000", "999000", "989000", "999000", "989000"]
    record_quote.assert_not_awaited()


@pytest.mark.asyncio
async def test_refund_does_not_wait_for_a_cooling_mint() -> None:
    cycle = _PayoutCycle([200])
    MintRateGuard.get("https://mint.test").apply_cooldown(60)
    try:
        with pytest.raises(MintCooldownError):
            async with asyncio.timeout(1):
                await _refund(cycle)
    finally:
        MintRateGuard._guards.clear()

    assert cycle.events == ["lock", "unlock", "invoice"]
