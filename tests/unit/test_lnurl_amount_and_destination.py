"""LNURL payments must verify the invoice amount and the destination.

Findings 4 and 5 ship together: the amount check is what makes it safe to
hand an LNURL a set of unreserved proofs, and reserving only after that check
is what stops a pre-dispatch failure from stranding proofs.
"""

import math
import socket
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from cashu.core.base import MeltQuoteState

from routstr.payment import lnurl as lnurl_module
from routstr.payment.lnurl import (
    LNURLError,
    get_lnurl_data,
    get_lnurl_invoice,
    raw_send_to_lnurl,
)

LNURL_DATA = {
    "callback_url": "https://ln.tld/cb",
    "min_sendable": 1_000,
    "max_sendable": 100_000_000,
}

EXPECTED_QUOTE_SAT = 999


@pytest.fixture(autouse=True)
def _reset_invoice_rate_limits() -> None:
    lnurl_module._INVOICE_REQUEST_LOCKS.clear()
    lnurl_module._INVOICE_LAST_REQUEST.clear()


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
            MagicMock(fee_reserve=10, quote="q1", amount=500),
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
    checkpoint.assert_awaited_once_with("q2", "lnbc1...")
    wallet.select_to_send.assert_not_called()
    selected = wallet.melt.await_args.kwargs["proofs"]
    assert sum(proof.amount for proof in selected) == 500
    assert 485 + 10 + wallet.get_fees_for_proofs(selected) == 500


@pytest.mark.asyncio
async def test_raw_send_to_lnurl_retries_rate_limited_fee_adjusted_invoice() -> None:
    wallet, proofs = _wallet()
    amounts: list[str] = []
    sleep = AsyncMock()

    def handler(request: httpx.Request) -> httpx.Response:
        amounts.append(request.url.params["amount"])
        if len(amounts) == 2:
            return httpx.Response(429)
        if len(amounts) == 3:
            sleep.assert_awaited_once_with(11)
        return httpx.Response(200, json={"pr": f"invoice-{len(amounts)}"})

    with (
        patch.object(lnurl_module, "get_lnurl_data", return_value=LNURL_DATA),
        patch.object(lnurl_module, "_require_public_https_destination"),
        patch.object(lnurl_module.asyncio, "sleep", sleep),
        _mock_client(handler),
    ):
        paid = await raw_send_to_lnurl(
            wallet, proofs, "owner@ln.tld", "sat", amount=1000
        )

    assert amounts == ["1000000", "999000", "999000"]
    assert paid == 999_000
    assert wallet.melt_quote.await_count == 2
    wallet.melt.assert_awaited_once()
    assert wallet.melt.await_args.kwargs["invoice"] == "invoice-3"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "retry_after", "delay"),
    [
        (429, None, 11),
        (429, "3", 3),
        (429, "30", 30),
        (429, "31", None),
        (429, "Thu, 01 Jan 1970 00:01:57 GMT", 17),
        (429, "invalid", 11),
        (429, "-1", 11),
        (429, "NaN", 11),
        (500, "3", None),
    ],
)
async def test_get_lnurl_invoice_limits_retries(
    status: int, retry_after: str | None, delay: int | None
) -> None:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    handler = MagicMock(side_effect=lambda _: httpx.Response(status, headers=headers))
    with (
        patch.object(lnurl_module.time, "time", return_value=100),
        patch.object(lnurl_module, "_require_public_https_destination"),
        patch.object(lnurl_module.asyncio, "sleep", AsyncMock()) as sleep,
        _mock_client(handler),
        pytest.raises(httpx.HTTPStatusError) as exc,
    ):
        await get_lnurl_invoice("https://ln.tld/cb", 1000)

    assert exc.value.response.status_code == status
    if delay is None:
        assert handler.call_count == 1
        sleep.assert_not_awaited()
    else:
        assert handler.call_count == 2
        sleep.assert_awaited_once_with(delay)


def test_lnurl_invoice_policy_lookup() -> None:
    minibits = lnurl_module._INVOICE_POLICY_OVERRIDES["minibits.cash"]

    assert lnurl_module._invoice_policy_for_host("minibits.cash") is minibits
    assert lnurl_module._invoice_policy_for_host("pay.minibits.cash") is minibits
    assert (
        lnurl_module._invoice_policy_for_host("notminibits.cash")
        is lnurl_module._DEFAULT_INVOICE_POLICY
    )
    assert (
        lnurl_module._invoice_policy_for_host("unknown.example")
        is lnurl_module._DEFAULT_INVOICE_POLICY
    )


@pytest.mark.asyncio
async def test_get_lnurl_invoice_spaces_minibits_requests_per_host() -> None:
    handler = MagicMock(return_value=httpx.Response(200, json={"pr": "invoice"}))
    sleep = AsyncMock()

    with (
        patch.object(lnurl_module.time, "monotonic", return_value=100),
        patch.object(lnurl_module, "_require_public_https_destination"),
        patch.object(lnurl_module.asyncio, "sleep", sleep),
        _mock_client(handler),
    ):
        await get_lnurl_invoice("https://pay.minibits.cash/cb", 1000)
        await get_lnurl_invoice("https://pay.minibits.cash/cb", 1000)
        await get_lnurl_invoice("https://other.example/cb", 1000)

    sleep.assert_awaited_once_with(11)
    assert handler.call_count == 3


@pytest.mark.asyncio
async def test_get_lnurl_invoice_respects_policy_max_retries() -> None:
    policy = lnurl_module.LNURLInvoicePolicy(default_retry_delay=0, max_retries=2)
    handler = MagicMock(return_value=httpx.Response(429))

    with (
        patch.dict(lnurl_module._INVOICE_POLICY_OVERRIDES, {"retry.test": policy}),
        patch.object(lnurl_module, "_require_public_https_destination"),
        patch.object(lnurl_module.asyncio, "sleep", AsyncMock()) as sleep,
        _mock_client(handler),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await get_lnurl_invoice("https://retry.test/cb", 1000)

    assert handler.call_count == 3
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_lnurl_invoice_rejects_delay_over_policy_maximum() -> None:
    policy = lnurl_module.LNURLInvoicePolicy(max_retry_delay=5)
    handler = MagicMock(return_value=httpx.Response(429, headers={"Retry-After": "6"}))

    with (
        patch.dict(lnurl_module._INVOICE_POLICY_OVERRIDES, {"limited.test": policy}),
        patch.object(lnurl_module, "_require_public_https_destination"),
        patch.object(lnurl_module.asyncio, "sleep", AsyncMock()) as sleep,
        _mock_client(handler),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await get_lnurl_invoice("https://limited.test/cb", 1000)

    assert handler.call_count == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_lnurl_invoice_rejects_spacing_over_policy_maximum() -> None:
    policy = lnurl_module.LNURLInvoicePolicy(max_retry_delay=5, min_request_interval=6)
    handler = MagicMock(return_value=httpx.Response(200, json={"pr": "invoice"}))

    with (
        patch.dict(lnurl_module._INVOICE_POLICY_OVERRIDES, {"slow.test": policy}),
        patch.object(lnurl_module.time, "monotonic", return_value=100),
        patch.object(lnurl_module, "_require_public_https_destination"),
        patch.object(lnurl_module.asyncio, "sleep", AsyncMock()) as sleep,
        _mock_client(handler),
    ):
        await get_lnurl_invoice("https://slow.test/cb", 1000)
        with pytest.raises(LNURLError, match="delay"):
            await get_lnurl_invoice("https://slow.test/cb", 1000)

    assert handler.call_count == 1
    sleep.assert_not_awaited()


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
