from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import socket
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from contextvars import ContextVar
from typing import Any, TypedDict

import httpx
from cashu.core.base import MeltQuote, MeltQuoteState
from cashu.core.settings import settings as cashu_settings
from cashu.wallet.wallet import Proof, Wallet

from ..cashu_compat import (
    install_cashu_httpx_shim,
    install_cashu_melt_quote_expiry,
    install_cashu_mint_compat,
)
from ..mint import (
    is_mint_rate_limited,
    run_mint_operation,
)
from .melt_change import (
    forget_melt_change_outputs,
    record_melt_change_outputs,
    recover_melt_change,
)

# cashu 0.21 compat for httpx>=0.28 and older mints; see routstr.cashu_compat.
# Installed at import so no mint call can run before the patches.
install_cashu_httpx_shim()
install_cashu_mint_compat()
install_cashu_melt_quote_expiry()

try:
    from bech32 import bech32_decode, convertbits  # type: ignore
except ModuleNotFoundError:  # pragma: no cover – allow runtime miss
    bech32_decode = None  # type: ignore
    convertbits = None  # type: ignore


# Neither a lost POST response nor an early UNPAID poll rules out payment.
protected_melt: ContextVar[bool] = ContextVar("protected_melt", default=False)


async def _with_reserved_inputs(operation: Awaitable[Any]) -> Any:
    token = protected_melt.set(True)
    try:
        return await operation
    finally:
        protected_melt.reset(token)


class LNURLData(TypedDict):
    """LNURL payRequest data."""

    callback_url: str
    min_sendable: int  # millisatoshi
    max_sendable: int  # millisatoshi


class LNURLError(Exception):
    """LNURL related errors."""


class MeltOutcomeAmbiguousError(LNURLError):
    """A melt was dispatched but its final outcome could not be confirmed.

    Callers must NOT treat this as a clean failure: the payment may still
    settle, so debits backing it must be kept until reconciliation confirms
    the true outcome.
    """


class MeltUnpaidError(LNURLError):
    """The mint answered the melt request itself with ``unpaid``.

    Unlike :class:`MeltOutcomeAmbiguousError` this is proof that no Lightning
    payment was made, so callers may restore what they debited.
    """


class InvoiceRateLimitedError(httpx.HTTPStatusError):
    """The LNURL server answered an invoice request with HTTP 429.

    Raised before any melt quote or melt for that invoice, so the send is
    safe to rerun. It stays an ``HTTPStatusError`` so callers that do not
    retry handle it like any other failed LNURL request.
    """


_MAX_LNURL_REDIRECTS = 3
_MAX_LNURL_RESPONSE_BYTES = 64 * 1024
_NON_PUBLIC_HOST_SUFFIXES = (".localhost", ".local", ".internal")


# LNURL servers may rate-limit invoices without Retry-After (Minibits: 1/10s).
_INVOICE_REQUEST_SPACING = 11.0
# time.monotonic() of the last invoice request per LNURL host.
_LAST_INVOICE_REQUEST: dict[str, float] = {}

# A melt is not sent on a quote that expires sooner: the payment needs time.
_MELT_QUOTE_EXPIRY_MARGIN_SECONDS = 10
_MAX_EXPIRED_MELT_QUOTES = 3
# New invoices asked for because coins that arrived meanwhile cost less in fees.
_MAX_INVOICE_RAISES = 2

# Last melt quote per mint as (amount, fee_reserve), to size the next invoice
# so a payout normally needs a single invoice request.
_LAST_MELT_FEE_RESERVE: dict[str, tuple[int, int]] = {}


async def _require_public_https_destination(url: httpx.URL) -> None:
    """Reject anything that is not a public HTTPS endpoint.

    LNURL destinations and their redirect targets are attacker-influenced, so
    every hop has to be re-checked: a single ``https://`` origin says nothing
    about where a 302 points. A bare hostname check is not enough either: a
    public-looking name can resolve to a loopback/link-local/private address
    (SSRF), so DNS is resolved here and every resulting address must be global.
    """
    if url.scheme != "https":
        raise LNURLError("LNURL destination must be an HTTPS URL")

    host = (url.host or "").rstrip(".").lower()
    if not host:
        raise LNURLError("LNURL destination has no host")

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None

    if literal is not None:
        if not literal.is_global:
            raise LNURLError("LNURL destination is not a public host")
        return

    if host == "localhost" or host.endswith(_NON_PUBLIC_HOST_SUFFIXES):
        raise LNURLError("LNURL destination is not a public host")

    port = url.port or 443
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, proto=socket.IPPROTO_TCP
        )
    except socket.gaierror as e:
        raise LNURLError("LNURL destination could not be resolved") from e
    if not infos:
        raise LNURLError("LNURL destination could not be resolved")
    for info in infos:
        try:
            resolved = ipaddress.ip_address(info[4][0])
        except ValueError as e:
            raise LNURLError("LNURL destination resolved to an invalid address") from e
        if not resolved.is_global:
            raise LNURLError("LNURL destination is not a public host")


async def _fetch_lnurl_json(
    url: str, params: dict[str, int] | None = None
) -> dict[str, Any]:
    """GET an LNURL endpoint, validating the destination at every redirect.

    Response bodies are never echoed: an LNURL service is untrusted, and its
    payload would otherwise reach operator logs through raised errors.
    """
    try:
        target = httpx.URL(url, params=params) if params else httpx.URL(url)
    except httpx.InvalidURL as e:
        raise LNURLError("LNURL destination is not a usable URL") from e
    await _require_public_https_destination(target)

    raw: bytes | None = None
    async with httpx.AsyncClient() as client:
        for _ in range(_MAX_LNURL_REDIRECTS + 1):
            async with client.stream(
                "GET", target, follow_redirects=False, timeout=10
            ) as response:
                if response.is_redirect:
                    target = target.join(response.headers.get("location", ""))
                    await _require_public_https_destination(target)
                    continue
                response.raise_for_status()
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > _MAX_LNURL_RESPONSE_BYTES:
                        raise LNURLError("LNURL response exceeded the size limit")
                raw = bytes(chunks)
            break
        else:
            raise LNURLError("LNURL destination exceeded the redirect limit")

    if raw is None:
        raise LNURLError("LNURL destination exceeded the redirect limit")

    try:
        data = json.loads(raw)
    except ValueError as e:
        raise LNURLError("LNURL response was not valid JSON") from e

    if not isinstance(data, dict):
        raise LNURLError("LNURL response was not a JSON object")
    return data


async def decode_lnurl(lnurl: str) -> str:
    """Decode LNURL to get the actual URL.

    Handles:
    - lightning: prefix
    - user@host format
    - bech32 encoded lnurl
    - direct HTTPS URLs

    Args:
        lnurl: LNURL string in any supported format

    Returns:
        The decoded HTTPS URL

    Raises:
        LNURLError: If the LNURL format is invalid
    """
    # Remove lightning: prefix if present
    if lnurl.startswith("lightning:"):
        lnurl = lnurl[10:]

    # Handle user@host format (Lightning Address)
    if "@" in lnurl and len(lnurl.split("@")) == 2:
        user, host = lnurl.split("@")
        return f"https://{host}/.well-known/lnurlp/{user}"

    # Handle bech32 encoded LNURL
    if lnurl.lower().startswith("lnurl"):
        if bech32_decode is None or convertbits is None:
            raise ImportError(
                "bech32 library is required for LNURL bech32 decoding. "
                "Install it with: pip install bech32"
            )

        try:
            hrp, data = bech32_decode(lnurl)
            if data is None:
                raise LNURLError("Invalid bech32 data in LNURL")

            decoded_data = convertbits(data, 5, 8, False)
            if decoded_data is None:
                raise LNURLError("Failed to convert LNURL bits")

            return bytes(decoded_data).decode("utf-8")
        except Exception as e:
            raise LNURLError(f"Failed to decode LNURL: {e}") from e

    # Assume it's a direct URL
    if not lnurl.startswith("https://"):
        raise LNURLError("Direct LNURL must use HTTPS")

    return lnurl


async def get_lnurl_data(lnurl: str) -> LNURLData:
    """Fetch LNURL payRequest data.

    Args:
        lnurl: LNURL string in any supported format

    Returns:
        LNURLData with callback URL and sendable amounts

    Raises:
        LNURLError: If the LNURL data is invalid
        httpx.HTTPError: If the HTTP request fails
    """
    url = await decode_lnurl(lnurl)
    lnurl_data = await _fetch_lnurl_json(url)

    # Validate payRequest data
    if lnurl_data.get("tag") != "payRequest":
        raise LNURLError("Invalid LNURL tag: expected 'payRequest'")

    callback_url = lnurl_data.get("callback")
    if not isinstance(callback_url, str):
        raise LNURLError("Invalid LNURL payRequest: missing callback URL")
    try:
        callback_target = httpx.URL(callback_url)
    except httpx.InvalidURL as e:
        raise LNURLError("Invalid LNURL callback URL") from e
    await _require_public_https_destination(callback_target)

    min_sendable = lnurl_data.get("minSendable", 1000)  # Default 1 sat
    max_sendable = lnurl_data.get("maxSendable", 1000000000)  # Default 1000 BTC
    if not isinstance(min_sendable, int) or not isinstance(max_sendable, int):
        raise LNURLError("Invalid LNURL payRequest: non-integer sendable limits")

    return LNURLData(
        callback_url=callback_url,
        min_sendable=min_sendable,
        max_sendable=max_sendable,
    )


async def _lnurl_host(lnurl: str) -> str | None:
    """Host serving an LNURL or Lightning address, None if undecodable.

    Never raises: an unusable address is reported by the send itself.
    """
    try:
        return httpx.URL(await decode_lnurl(lnurl)).host
    except (LNURLError, ImportError, httpx.InvalidURL):
        return None


async def wait_for_invoice_request_spacing(lnurl: str) -> None:
    """Sleep until the LNURL host's invoice rate limit allows another request.

    Call this before taking ``wallet_operation_guard``, never inside it: paid
    requests need that lock and must not stall behind an LNURL rate limit.
    """
    host = await _lnurl_host(lnurl)
    last_request = _LAST_INVOICE_REQUEST.get(host) if host else None
    if last_request is None:
        return
    delay = last_request + _INVOICE_REQUEST_SPACING - time.monotonic()
    if delay > 0:
        await asyncio.sleep(delay)


async def get_lnurl_invoice(
    callback_url: str, amount_msat: int
) -> tuple[str, dict[str, object]]:
    """Request a Lightning invoice from LNURL callback.

    Args:
        callback_url: The LNURL callback URL
        amount_msat: Amount in millisatoshi

    Returns:
        Tuple of (bolt11_invoice, full_response_data)

    Raises:
        LNURLError: If the response is invalid
        InvoiceRateLimitedError: If the LNURL server answers 429
        httpx.HTTPError: If the HTTP request fails
    """
    try:
        invoice_data = await _fetch_lnurl_json(
            callback_url, params={"amount": amount_msat}
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 429:
            raise
        raise InvoiceRateLimitedError(
            str(exc), request=exc.request, response=exc.response
        ) from exc

    if not isinstance(invoice_data.get("pr"), str):
        raise LNURLError("LNURL callback returned no invoice")

    return invoice_data["pr"], invoice_data


def _select_melt_proofs(
    wallet: Wallet,
    proofs: list[Proof],
    *,
    quote_amount: int,
    fee_reserve: int,
    gross_budget: int,
) -> tuple[list[Proof] | None, int]:
    """Select proofs that cover the quote and exact NUT-02 input fees.

    Cashu 0.20's ``select_to_send`` may recursively swap when asked to spend a
    wallet's full balance. Melts accept overpayment and return change, so a
    bounded, largest-first selection is both safer and minimizes input fees.

    Mints reject a melt carrying more than ``mint_max_request_length`` inputs,
    so a dust-heavy wallet can only pay what its largest inputs cover; the
    caller lowers the amount and the rest goes out on later payouts.
    """
    selected: list[Proof] = []
    selected_amount = 0
    required = quote_amount + fee_reserve
    spendable = [
        proof
        for proof in sorted(proofs, key=lambda item: item.amount, reverse=True)
        if getattr(proof, "reserved", False) is not True
    ]
    for proof in spendable[: cashu_settings.mint_max_request_length]:
        selected.append(proof)
        selected_amount += proof.amount
        input_fees = int(wallet.get_fees_for_proofs(selected))
        required = quote_amount + fee_reserve + input_fees
        if selected_amount >= required:
            if required <= gross_budget:
                return selected, 0
            # Covered but over budget; more proofs only raise input fees.
            break
    return None, max(1, required - min(selected_amount, gross_budget))


def _melt_input_fees(
    wallet: Wallet, proofs: list[Proof], *, quote_amount: int, fee_reserve: int
) -> int:
    """Input fees of the proofs ``_select_melt_proofs`` takes for a quote,
    whatever the budget; of every input a melt may take if they fall short."""
    # No covering selection can exceed the proofs' total.
    selected, _ = _select_melt_proofs(
        wallet,
        proofs,
        quote_amount=quote_amount,
        fee_reserve=fee_reserve,
        gross_budget=sum(proof.amount for proof in proofs),
    )
    if selected is None:
        selected = [
            proof
            for proof in sorted(proofs, key=lambda item: item.amount, reverse=True)
            if getattr(proof, "reserved", False) is not True
        ][: cashu_settings.mint_max_request_length]
    return int(wallet.get_fees_for_proofs(selected)) if selected else 0


def _estimate_payable_amount(
    wallet: Wallet, proofs: list[Proof], budget: int, *, scale_fee_reserve: bool
) -> int:
    """Estimate the largest payable amount before the first invoice request.

    Input fees are exact for the largest-first selection; the fee reserve is
    optionally scaled from this mint's last quote. The quote loop only
    shrinks the amount, so an overestimated reserve is never paid out.
    """
    selected: list[Proof] = []
    selected_amount = 0
    for proof in sorted(proofs, key=lambda item: item.amount, reverse=True):
        if getattr(proof, "reserved", False) is True:
            continue
        selected.append(proof)
        selected_amount += proof.amount
        if selected_amount >= budget:
            break
    input_fees = int(wallet.get_fees_for_proofs(selected)) if selected else 0
    reserve = 0
    if scale_fee_reserve and (last := _LAST_MELT_FEE_RESERVE.get(str(wallet.url))):
        quoted_amount, fee_reserve = last
        reserve = math.ceil(fee_reserve * budget / quoted_amount)
    return budget - input_fees - reserve


async def raw_send_to_lnurl(
    wallet: Wallet,
    proofs: list[Proof],
    lnurl: str,
    unit: str,
    amount: int | None = None,
    *,
    on_melt_quote: Callable[[str, str, int, int], Awaitable[None]] | None = None,
    scale_fee_reserve: bool = False,
    lock_proofs: Callable[[], AbstractAsyncContextManager[list[Proof]]] | None = None,
) -> int:
    """Send funds to an LNURL address.

    Args:
        wallet: Wallet instance
        lnurl: LNURL string (can be lightning:, user@host, bech32, or direct URL)
        amount: Amount to send in the specified currency unit
        on_melt_quote: Awaited before the melt with the quote id, the invoice,
            the invoice amount and what the melt may cost at most: that amount
            plus fee reserve and input fees. Both amounts are in ``unit``; the
            cost is below ``amount`` when one melt cannot carry all of it.
        scale_fee_reserve: Size the first invoice from this mint's last quote.
            Fee reserves have a fixed floor, so scaling can overestimate and
            pay less than the budget allows. Only callers that carry the
            remainder forward (payouts) should enable it.
        lock_proofs: Holds the wallet lock and yields the proofs as they are
            then. Give it when a user chose the address: that server may answer
            as slowly as it likes, so it is never asked under the lock.

    Returns:
        Amount actually paid in the specified currency unit

    Raises:
        WalletError: If amount is outside LNURL limits or insufficient balance
        LNURLError: If LNURL operations fail

    Example:
        # Send 1000 sats to a Lightning Address
        paid = await wallet.send_to_lnurl("user@getalby.com", 1000)
        print(f"Paid {paid} sats")

        # Send USD to Lightning Address
        paid = await wallet.send_to_lnurl("user@getalby.com", 50, unit="usd")
    """
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise ValueError("A positive integer amount is required to send to an LNURL.")
    if sum(proof.amount for proof in proofs) < amount:
        raise ValueError("Amount to send is higher than available proofs.")
    total_balance = amount
    lnurl_data = await get_lnurl_data(lnurl)

    if unit == "sat":
        amount_msat = total_balance * 1000
        min_sendable_sat = lnurl_data["min_sendable"] // 1000
        max_sendable_sat = lnurl_data["max_sendable"] // 1000
    elif unit == "msat":
        amount_msat = (total_balance // 1000) * 1000
        min_sendable_sat = lnurl_data["min_sendable"]
        max_sendable_sat = lnurl_data["max_sendable"]
    else:
        raise ValueError(f"Currency {unit} not supported for LNURL")

    if not (lnurl_data["min_sendable"] <= amount_msat <= lnurl_data["max_sendable"]):
        raise ValueError(
            f"Amount {total_balance} {unit} is outside LNURL limits "
            f"({min_sendable_sat} - {max_sendable_sat} {unit})"
        )

    estimate = _estimate_payable_amount(
        wallet, proofs, amount, scale_fee_reserve=scale_fee_reserve
    )
    estimate_msat = estimate * 1000 if unit == "sat" else (estimate // 1000) * 1000
    # A reserve learned from a quote below its fee floor can leave nothing
    # payable; start from the full amount then, or every payout stays minimal.
    final_amount = (
        min(amount_msat, estimate_msat)
        if estimate_msat >= lnurl_data["min_sendable"]
        else amount_msat
    )
    lnurl_host = await _lnurl_host(lnurl)

    # Find the largest amount covered by the budget after reserve and input fees.
    expired_quotes = 0
    raises = 0
    # The proofs whose input fees sized the current invoice.
    sized_with = proofs
    for _ in range(8):
        if final_amount < lnurl_data["min_sendable"]:
            raise LNURLError("Cashu melt fees leave no payable LNURL amount")
        try:
            bolt11_invoice, _ = await get_lnurl_invoice(
                lnurl_data["callback_url"], final_amount
            )
        finally:
            # Recorded after the response so the spacing counts from when the
            # server has seen the request, including a rejected one.
            if lnurl_host:
                _LAST_INVOICE_REQUEST[lnurl_host] = time.monotonic()
        melt_quote_resp = await run_mint_operation(
            lambda: wallet.melt_quote(invoice=bolt11_invoice),
            op_name="lnurl_melt_quote",
            mint_url=str(wallet.url),
            # Quote creation is unsafe to retry without idempotency.
            retry_timeouts=False,
        )

        quoted_amount = int(melt_quote_resp.amount)
        expected_amount = final_amount // 1000 if unit == "sat" else final_amount
        if quoted_amount != expected_amount:
            raise LNURLError(
                f"LNURL invoice amount does not match the requested amount "
                f"(quoted {quoted_amount} {unit}, expected {expected_amount} {unit})"
            )
        if scale_fee_reserve and quoted_amount > 0:
            _LAST_MELT_FEE_RESERVE[str(wallet.url)] = (
                quoted_amount,
                int(melt_quote_resp.fee_reserve),
            )

        quoted_at = time.time()

        async with lock_proofs() if lock_proofs else nullcontext(proofs) as available:
            # Waiting for the lock can outlast the quote. Ask for a new invoice
            # rather than record a quote whose melt would leave the outcome open.
            if lock_proofs and _melt_quote_expires_soon(melt_quote_resp, quoted_at):
                expired_quotes += 1
                if expired_quotes >= _MAX_EXPIRED_MELT_QUOTES:
                    raise LNURLError("Melt quotes expired while waiting for the wallet")
                continue
            selected_proofs, shortfall = _select_melt_proofs(
                wallet,
                available,
                quote_amount=quoted_amount,
                fee_reserve=int(melt_quote_resp.fee_reserve),
                gross_budget=amount,
            )
            if selected_proofs is not None and lock_proofs:
                fee_reserve = int(melt_quote_resp.fee_reserve)
                input_fees = int(wallet.get_fees_for_proofs(selected_proofs))
                sized_fees = _melt_input_fees(
                    wallet,
                    sized_with,
                    quote_amount=quoted_amount,
                    fee_reserve=fee_reserve,
                )
                unpaid = amount - (quoted_amount + fee_reserve + input_fees)
                # Coins that arrived since the invoice was sized can need fewer
                # inputs; what they save in fees belongs to the user. No more
                # than the reserve is not worth another request: address servers
                # rate limit, and a refused request fails the refund.
                if input_fees < sized_fees and unpaid > fee_reserve:
                    # Failing restores the balance; paying would keep it short.
                    if raises >= _MAX_INVOICE_RAISES:
                        raise LNURLError(
                            "Wallet coins kept changing while sizing the invoice"
                        )
                    raises += 1
                    final_amount += unpaid * (1000 if unit == "sat" else 1)
                    sized_with = available
                    continue
            if selected_proofs is not None:
                return await _pay_invoice(
                    wallet,
                    selected_proofs,
                    bolt11_invoice,
                    melt_quote_resp,
                    final_amount,
                    on_melt_quote,
                )
        sized_with = available
        final_amount -= shortfall * (1000 if unit == "sat" else 1)
    raise LNURLError("Cashu melt fees exceed the requested gross amount")


def _melt_quote_expires_soon(quote: MeltQuote, quoted_at: float) -> bool:
    """An expiry of None or 0 means the quote does not expire.

    A mint whose quotes live shorter than the margin expects an immediate
    melt; such a quote is refused once waiting has taken half its life. One
    that had expired on arrival means the clocks disagree: it says nothing.
    """
    if not quote.expiry or quote.expiry <= quoted_at:
        return False
    margin = min(_MELT_QUOTE_EXPIRY_MARGIN_SECONDS, (quote.expiry - quoted_at) / 2)
    return quote.expiry - time.time() <= margin


async def _pay_invoice(
    wallet: Wallet,
    proofs: list[Proof],
    bolt11_invoice: str,
    melt_quote_resp: MeltQuote,
    final_amount: int,
    on_melt_quote: Callable[[str, str, int, int], Awaitable[None]] | None,
) -> int:
    """Melt ``proofs``; returns ``final_amount`` once the mint says it is paid."""
    quoted_amount = int(melt_quote_resp.amount)
    if on_melt_quote is not None:
        fees = int(melt_quote_resp.fee_reserve) + int(
            wallet.get_fees_for_proofs(proofs)
        )
        await on_melt_quote(
            melt_quote_resp.quote, bolt11_invoice, quoted_amount, quoted_amount + fees
        )

    # Cashu uses this argument only to size blank outputs, not set mint fees.
    change_budget = sum(proof.amount for proof in proofs) - quoted_amount
    await wallet.set_reserved_for_send(proofs, reserved=True)

    async def melt_with_recorded_change() -> Any:
        # cashu builds the change only when wallet.melt itself returns paid.
        # Recorded per attempt: every wallet.melt call derives new blank outputs.
        try:
            await record_melt_change_outputs(
                wallet, melt_quote_resp.quote, change_budget
            )
        except Exception as error:
            await wallet.set_reserved_for_send(proofs, reserved=False)
            raise MeltUnpaidError(
                "Could not record the melt's change outputs; nothing was sent"
            ) from error
        return await _with_reserved_inputs(
            wallet.melt(
                proofs=proofs,
                invoice=bolt11_invoice,
                fee_reserve_sat=change_budget,
                quote_id=melt_quote_resp.quote,
            )
        )

    try:
        melt_response = await run_mint_operation(
            melt_with_recorded_change,
            op_name="lnurl_melt",
            mint_url=str(wallet.url),
            retry_timeouts=False,
        )
    except MeltUnpaidError:
        raise
    except Exception as error:
        if is_mint_rate_limited(error):
            # Cooldown failures happen before dispatch, and HTTP 429 means the
            # mint rejected the request. Neither outcome may keep proofs
            # reserved as though a Lightning payment could still settle.
            await wallet.set_reserved_for_melt(proofs, reserved=False, quote_id=None)
            await wallet.set_reserved_for_send(proofs, reserved=False)
            await forget_melt_change_outputs(wallet, melt_quote_resp.quote)
            raise
        if str(error) == "could not pay invoice." and error.__context__ is None:
            # Cashu raises this exact error for a direct UNPAID response.
            await wallet.set_reserved_for_melt(proofs, reserved=False, quote_id=None)
            raise MeltUnpaidError(
                "Cashu mint confirmed that the melt was unpaid"
            ) from error
        # Cashu clears reservations on transport errors despite an unknown outcome.
        try:
            await wallet.set_reserved_for_melt(
                proofs, reserved=True, quote_id=melt_quote_resp.quote
            )
        except Exception as reservation_error:
            raise MeltOutcomeAmbiguousError(
                "Melt outcome is ambiguous and its proof reservation could not "
                "be restored; proofs must not be retried"
            ) from reservation_error
        melt_response = None
        melt_error: BaseException | None = error
    else:
        melt_error = None

    melt_state = getattr(melt_response, "state", None)
    if melt_state == MeltQuoteState.paid:
        await forget_melt_change_outputs(wallet, melt_quote_resp.quote)
        return final_amount
    if melt_state == MeltQuoteState.unpaid:
        await wallet.set_reserved_for_send(proofs, reserved=False)
        await forget_melt_change_outputs(wallet, melt_quote_resp.quote)
        raise MeltUnpaidError("Cashu mint confirmed that the melt was unpaid")

    try:
        quote = await run_mint_operation(
            lambda: _with_reserved_inputs(wallet.get_melt_quote(melt_quote_resp.quote)),
            op_name="reconcile_lnurl_melt_quote",
            mint_url=str(wallet.url),
            retry_timeouts=False,
            # Reconciliation must bypass the cooldown opened by this failure.
            allow_during_cooldown=True,
        )
    except Exception as reconciliation_error:
        raise MeltOutcomeAmbiguousError(
            "Melt outcome is ambiguous; quote reconciliation failed and proofs "
            "must not be retried"
        ) from reconciliation_error

    if quote is not None and quote.state == MeltQuoteState.paid:
        await recover_melt_change(wallet, melt_quote_resp.quote)
        return final_amount
    if quote is not None and quote.state == MeltQuoteState.unpaid:
        # A just-dispatched quote can briefly report unpaid before transitioning.
        try:
            await wallet.set_reserved_for_melt(
                proofs, reserved=True, quote_id=melt_quote_resp.quote
            )
        except Exception as reservation_error:
            raise MeltOutcomeAmbiguousError(
                "Melt outcome is ambiguous and its proof reservation could not "
                "be restored; proofs must not be retried"
            ) from reservation_error
        raise MeltOutcomeAmbiguousError(
            "Melt outcome is ambiguous; an immediate unpaid state is not final"
        ) from melt_error

    state = getattr(getattr(quote, "state", None), "value", "unknown")
    raise MeltOutcomeAmbiguousError(
        f"Melt outcome is ambiguous; proofs must not be retried (quote_state={state})"
    ) from melt_error
