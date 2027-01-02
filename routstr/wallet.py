import asyncio
import fcntl
import json
import os
import shutil
import tempfile
import time
import typing
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncGenerator, Awaitable, Callable, TypedDict
from urllib.parse import urlsplit, urlunsplit

import httpx
from cashu.core.base import MeltQuote, Proof, Token
from cashu.core.mint_info import MintInfo as _CashuMintInfo
from cashu.core.settings import settings as cashu_settings
from cashu.wallet.crud import get_keysets as get_cashu_keysets
from cashu.wallet.crud import update_proof
from cashu.wallet.helpers import deserialize_token_from_string
from cashu.wallet.wallet import Wallet as _CashuWallet
from pydantic_core import PydanticUndefined
from sqlmodel import col, select, update

from .cashu_compat import install_cashu_httpx_shim
from .checkstate import filter_unspent_proofs
from .coinselect import select_coins
from .core import db, get_logger
from .core.settings import settings
from .deposits import Deposit
from .mint import (
    MINT_TRANSPORT_EXCEPTIONS,
    MintError,
    MintRateGuard,
    MintRateLimitedError,
    fail_fast_mint_operations,
    is_mint_rate_limited,
    mint_cooldown_reason,
    mint_cooldown_remaining,
    passive_mint_reads,
    run_mint_operation,
)
from .payment.lnurl import (
    InvoiceRateLimitedError,
    MeltUnpaidError,
    protected_melt,
    raw_send_to_lnurl,
    wait_for_invoice_request_spacing,
)
from .payment.melt_change import (
    forget_melt_change_outputs,
    record_melt_change_outputs,
    recover_melt_change,
)

# cashu 0.21.x passes the `proxies` kwarg httpx removed in 0.28; see the module
# docstring. Installed at import so no mint call can run before the patch.
install_cashu_httpx_shim()

# Backwards-compatible aliases for callers/tests that imported the former
# wallet-local policy. Production modules use the public routstr.mint API.
_MintRateGuard = MintRateGuard
_mint_operation = run_mint_operation
_mint_cooldown_remaining = mint_cooldown_remaining
_mint_cooldown_reason = mint_cooldown_reason
_is_mint_rate_limited = is_mint_rate_limited

# cashu still declares Optional[X] without explicit defaults on MintInfo.
# Under pydantic v2 those are required, but real mints omit many of them.
# Default Optional fields to None at import time so balance fetches don't 422.
for _name, _field in _CashuMintInfo.model_fields.items():
    _annot = _field.annotation
    _is_optional = typing.get_origin(_annot) is typing.Union and type(
        None
    ) in typing.get_args(_annot)
    if _is_optional and _field.default is PydanticUndefined:
        _field.default = None
_CashuMintInfo.model_rebuild(force=True)

logger = get_logger(__name__)

# Preserve the real scheduler yield even when payout tests patch asyncio.sleep.
_scheduler_sleep = asyncio.sleep
_WALLET_OPERATION_LOCK = Path(".wallet") / ".routstr-operation.lock"
_wallet_operation_depth: ContextVar[int] = ContextVar(
    "wallet_operation_depth", default=0
)


class WalletBusyError(Exception):
    """The wallet operation lock was not acquired within the caller's bound."""

    def __init__(self, waited_seconds: float) -> None:
        self.waited_seconds = waited_seconds
        super().__init__(
            f"wallet operation lock not acquired within {waited_seconds:.1f}s"
        )


@asynccontextmanager
async def wallet_operation_guard(
    acquire_timeout_s: float | None = None,
) -> AsyncGenerator[None, None]:
    """Serialize proof mutation and owner payout across local worker processes.

    ``acquire_timeout_s`` bounds only the wait for the lock (``None``: wait as
    long as it takes). Past it, ``WalletBusyError`` is raised before anything
    ran under the lock, so the caller may refuse and let its client retry.
    """
    depth = _wallet_operation_depth.get()
    if depth:
        token = _wallet_operation_depth.set(depth + 1)
        try:
            yield
        finally:
            _wallet_operation_depth.reset(token)
        return

    _WALLET_OPERATION_LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(_WALLET_OPERATION_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    depth_token = None
    deadline = (
        None if acquire_timeout_s is None else time.monotonic() + acquire_timeout_s
    )
    contended = False
    try:
        while not acquired:
            if contended and deadline is not None and time.monotonic() >= deadline:
                raise WalletBusyError(acquire_timeout_s or 0.0) from None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                contended = True
                wait_s = 0.05
                if deadline is not None:
                    remaining_s = deadline - time.monotonic()
                    if remaining_s <= 0:
                        raise WalletBusyError(acquire_timeout_s or 0.0) from None
                    wait_s = min(wait_s, remaining_s)
                await _scheduler_sleep(wait_s)
            if contended and acquired and deadline is not None:
                if time.monotonic() >= deadline:
                    raise WalletBusyError(acquire_timeout_s or 0.0) from None
        depth_token = _wallet_operation_depth.set(1)
        async with fail_fast_mint_operations():
            yield
    finally:
        if depth_token is not None:
            _wallet_operation_depth.reset(depth_token)
            # Proofs may have changed (payouts, melts, sends, credits); a cached
            # scan would keep showing funds that already left the wallet.
            invalidate_balance_cache()
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _sats_to_msats(amount: int) -> int:
    return amount * 1000


def _msats_to_sats(amount: int) -> int:
    return amount // 1000


def _msats_to_sats_ceil(amount: int) -> int:
    """Round liabilities up so fractional sats are never treated as owner funds."""
    return (amount + 999) // 1000


def _mints_to_inspect() -> list[str]:
    """Return configured mints plus the primary mint, without duplicates."""
    mint_urls = list(dict.fromkeys(settings.cashu_mints))
    if settings.primary_mint and settings.primary_mint not in mint_urls:
        mint_urls.append(settings.primary_mint)
    return mint_urls


_WALLET_PROOF_RELOAD_MIN_INTERVAL_SECONDS = 30
_WALLET_MINT_RELOAD_MIN_INTERVAL_SECONDS = 300
_mint_metadata_last_load: dict[str, float] = {}
_mint_metadata_load_locks: dict[str, asyncio.Lock] = {}


class Wallet(_CashuWallet):
    """Cashu adapter for Routstr's mint policy and for wallets with many coins."""

    def coinselect(
        self,
        proofs: list[Proof],
        amount_to_send: int | float,
        *,
        include_fees: bool = False,
    ) -> list[Proof]:
        """Select what cashu selects, without blocking the loop on many coins.

        A selection the mint would refuse as too long raises ``RecursionError``,
        as cashu's per-coin recursion does at about the same size.
        """
        selected = select_coins(
            proofs,
            amount_to_send,
            input_fee_ppk=(
                (lambda proof: self.get_fees_for_proofs_ppk([proof]))
                if include_fees
                else None
            ),
        )
        if len(selected) > cashu_settings.mint_max_request_length:
            raise RecursionError(f"Coin selection needs {len(selected)} inputs")
        return selected

    async def set_reserved_for_melt(
        self, proofs: list[Proof], reserved: bool, quote_id: str | None
    ) -> None:
        if not reserved and protected_melt.get():
            # Only the LNURL caller can distinguish a definitive rejection.
            return
        await super().set_reserved_for_melt(proofs, reserved, quote_id)

    @staticmethod
    def raise_on_error_request(resp: httpx.Response) -> None:
        if resp.status_code == 429:
            raise MintRateLimitedError(
                "Cashu mint rate limited",
                request=resp.request,
                response=resp,
            )
        if resp.status_code in {413, 500} and resp.request.url.path.endswith(
            "/v1/checkstate"
        ):
            # Preserve size/HTTP diagnostics even when a proxy or mint returns
            # JSON with a detail field. Mutation error handling stays unchanged.
            resp.raise_for_status()
        try:
            response_data = resp.json()
        except json.JSONDecodeError:
            response_data = None
        if isinstance(response_data, dict) and "detail" in response_data:
            raise MintError(response_data["detail"], response_data.get("code"))
        _CashuWallet.raise_on_error_request(resp)

    async def load_mint(
        self,
        keyset_id: str = "",
        force_old_keysets: bool = False,
        *,
        force_refresh: bool = False,
    ) -> None:
        mint_url = str(self.url)
        lock = _mint_metadata_load_locks.setdefault(mint_url, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            last = _mint_metadata_last_load.get(mint_url)
            if (
                not force_refresh
                and last is not None
                and now - last < _WALLET_MINT_RELOAD_MIN_INTERVAL_SECONDS
            ):
                try:
                    await self.load_keysets_from_db()
                    await self.activate_keyset(keyset_id)
                    await self.load_mint_info(reload=False)
                    return
                except Exception:
                    pass

            await self.load_mint_keysets(force_old_keysets)
            await self.load_mint_info(reload=True)
            # Arm on the fetch, not the activation: a unit the mint does not
            # serve makes ``activate_keyset`` raise, and arming after it would
            # refetch keysets on every call.
            _mint_metadata_last_load[mint_url] = time.monotonic()
            await self.activate_keyset(keyset_id)

    async def load_proofs(
        self,
        reload: bool = False,
        all_keysets: bool = False,
        *,
        include_reserved: bool = False,
    ) -> None:
        """Skip reserved coins unless a recovery asks for them.

        A coin handed out in a token stays reserved in the table for good, so
        building all of them froze the node longer with every refund it paid.
        """
        if all_keysets:
            await super().load_proofs(reload, all_keysets)
            return
        if self.proofs and not reload:
            return
        await self.load_keysets_from_db()
        # Swapped in once at the end: a concurrent reload must not leave a
        # recovery reading another load's half-built or spendable-only list.
        query = "SELECT * FROM proofs WHERE id = :id"
        if not include_reserved:
            query += " AND reserved IS NOT TRUE"
        proofs = []
        async with self.db.connect() as conn:
            for keyset_id in self.keysets:
                rows = await conn.fetchall(query, {"id": keyset_id})
                proofs += [Proof.from_dict(dict(row)) for row in rows]
        self.proofs: list[Proof] = proofs


class MintConnectionError(Exception):
    """The mint could not be reached (network transport failure).

    Maps to a 503, not a 4xx: the token is fine, the mint is just unavailable.
    """


class SourceMintConnectionError(MintConnectionError):
    """The mint that issued the incoming proofs cannot be reached."""


class UntrustedSourceMintError(ValueError):
    """The token names a mint outside primary_mint/cashu_mints."""


class ForeignMintSwapError(ValueError):
    """A cross-mint swap was refused before any proof was spent.

    The token is still fully usable by its holder: fees exceeded its value, the
    unit is unsupported, or the issuing mint rejected the quote.
    """


class ForeignMintUnavailableError(MintConnectionError):
    """The issuing mint did not answer within the foreign-mint budget.

    Nothing was spent. Unlike trusted mints there is no retry: the sender, not
    the operator, picked this mint.
    """


class ForeignMintBusyError(ForeignMintUnavailableError):
    """Another swap holds this foreign mint's slot. Nothing was spent; retry."""


SWAP_BUSY_RETRY_AFTER_SECONDS = 5


class SwapPendingError(Exception):
    """The swap's Lightning leg was dispatched but its outcome is not yet known.

    The token must not be retried: its proofs may already be spent. The journal
    row keeps the quote ids and the reconciler credits or fails it later.
    """


class TokenConsumedError(Exception):
    """A failure that happened AFTER the token's proofs were spent (melt
    succeeded, or redemption already returned) — e.g. minting on the primary
    mint or the DB credit then failed.

    Non-retryable: the same token will not work again. Seals the cause chain so
    a transport error underneath is never re-surfaced as a retryable
    mint_unreachable.
    """


_MINT_TIMEOUT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    httpx.TimeoutException,
    asyncio.TimeoutError,
)


def _exception_chain(error: BaseException) -> typing.Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def is_mint_timeout(error: BaseException) -> bool:
    """True if the mint accepted the connection but did not answer in time."""
    for current in _exception_chain(error):
        if isinstance(current, TokenConsumedError):
            return False
        if isinstance(current, _MINT_TIMEOUT_EXCEPTIONS):
            return True
    return False


def is_swap_busy(error: BaseException) -> bool:
    return any(isinstance(e, ForeignMintBusyError) for e in _exception_chain(error))


def is_source_mint_connection_error(error: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, SourceMintConnectionError):
            return True
        current = current.__cause__ or current.__context__
    return False


def is_mint_connection_error(error: BaseException) -> bool:
    """True if ``error`` (or anything in its cause/context chain) is a mint
    transport failure. Walks the chain because some sites re-raise transport
    errors wrapped in ValueError/MintConnectionError; matches on TYPE, not text.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, TokenConsumedError):
            # Sealed: the token was already spent, so whatever transport error
            # sits underneath must not make this look retryable.
            return False
        if isinstance(current, MintConnectionError):
            return True
        if isinstance(current, MINT_TRANSPORT_EXCEPTIONS):
            return True
        current = current.__cause__ or current.__context__
    return False


# Redemption ``code`` values whose token is spent/consumed/unusable — the
# X-Cashu path must NOT echo the original token for these (echoing invites a
# retry with a token that can never succeed again).
SPENT_TOKEN_CODES: frozenset[str] = frozenset(
    {
        "cashu_token_already_spent",
        "cashu_token_consumed",
        "cashu_token_zero_value",
        "internal_error",
    }
)


def classify_redemption_error(
    error: Exception,
) -> tuple[str, int, str, str] | None:
    """Map a token-redemption failure to ``(type, status, message, code)``.

    Single source of truth for every endpoint that redeems a token (bearer,
    X-Cashu, top-up) so the same failure yields the same taxonomy everywhere.
    ``type`` and ``code`` are stable client contract; ``message`` is sanitized
    (raw error text stays in logs). Returns None for an unclassified internal
    fault — the caller emits a generic 500.
    """
    if isinstance(error, TokenConsumedError):
        return (
            "token_consumed",
            500,
            "Token was redeemed but could not be credited; do not retry",
            "cashu_token_consumed",
        )
    if isinstance(error, UntrustedSourceMintError):
        return (
            "untrusted_mint",
            400,
            "Cashu token was issued by a mint this node does not accept",
            "cashu_untrusted_source_mint",
        )
    if isinstance(error, SwapPendingError):
        return (
            "swap_pending",
            409,
            "Cross-mint swap was dispatched and is awaiting confirmation; keep "
            "this token and resend it to the same key in a few minutes if the "
            "balance is not credited by then, it is never credited twice",
            "cashu_swap_pending",
        )
    if isinstance(error, ForeignMintSwapError):
        return (
            "mint_error",
            422,
            "Cashu token cannot be swapped into this node's mint; nothing was spent",
            "cashu_foreign_mint_swap_failed",
        )
    if isinstance(error, ForeignMintBusyError):
        return (
            "swap_busy",
            503,
            "Cross-mint swaps are busy (this token's mint or the node-wide "
            "limit); nothing was spent, retry in a few seconds",
            "cashu_swap_busy",
        )
    if isinstance(error, ForeignMintUnavailableError):
        return (
            "mint_unreachable",
            503,
            "The mint that issued this Cashu token did not answer in time; retry later",
            "cashu_source_mint_unreachable",
        )
    if is_mint_rate_limited(error):
        return (
            "mint_rate_limited",
            503,
            "Cashu mint is rate-limiting requests; retry later",
            "cashu_mint_rate_limited",
        )
    if is_mint_timeout(error):
        return (
            "mint_timeout",
            503,
            "Cashu mint did not respond in time; retry later",
            "cashu_mint_timeout",
        )
    if is_source_mint_connection_error(error):
        return (
            "mint_unreachable",
            503,
            "The mint that issued this Cashu token is unreachable; retry later",
            "cashu_source_mint_unreachable",
        )
    if is_mint_connection_error(error):
        return (
            "mint_unreachable",
            503,
            "Cashu mint is unreachable; retry later",
            "cashu_mint_unreachable",
        )
    lowered = str(error).lower()
    if "already spent" in lowered:
        return (
            "token_already_spent",
            400,
            "Cashu token already spent",
            "cashu_token_already_spent",
        )
    if (
        "insufficient" in lowered
        or "melt fee" in lowered
        or "exceed token amount" in lowered
        or "estimate fees" in lowered
    ):
        return (
            "mint_error",
            422,
            "Token value is too small to cover swap fees",
            "cashu_token_swap_fees_exceed_amount",
        )
    if ("invalid" in lowered or "decode" in lowered) and "token" in lowered:
        # Anchored to "token" so internal faults whose text merely contains
        # "invalid"/"decode" fall through to the 500 branch, not a token error.
        return (
            "invalid_token",
            400,
            "Invalid Cashu token",
            "invalid_cashu_token",
        )
    if "must be positive" in lowered or "yielded no value" in lowered:
        # Redeemed to <= 0 (empty/dust token, or value fully consumed by fees).
        # Consumed, so non-retryable, but its own code — not the generic bucket.
        return (
            "cashu_error",
            400,
            "Failed to redeem Cashu token: token yielded no value",
            "cashu_token_zero_value",
        )
    if isinstance(error, ValueError):
        return (
            "cashu_error",
            400,
            "Failed to redeem Cashu token",
            "cashu_token_redemption_failed",
        )
    return None


async def get_balance(unit: str) -> int:
    wallet = await get_wallet(settings.primary_mint, unit)
    return wallet.available_balance.amount


async def _load_and_resolve_token_proofs(
    wallet: Wallet, token_obj: Token, *, op_name: str
) -> list[Proof]:
    """Load mint keysets and return the proof list used for redemption.

    ``TokenV4.proofs`` rebuilds its list on each access, so callers must reuse
    this list after Cashu expands short keyset IDs in place.
    """
    try:
        await run_mint_operation(
            lambda: wallet.load_mint_keysets(),
            op_name=op_name,
            mint_url=token_obj.mint,
        )
    except Exception as error:
        if is_mint_connection_error(error) or is_mint_rate_limited(error):
            raise
        raise MintConnectionError("Cashu mint keysets are unavailable") from error
    try:
        await wallet.activate_keyset()
    except Exception as error:
        # Cashu raises plain Exception when no active keyset exists.
        raise MintConnectionError("Cashu mint has no active keyset") from error

    proofs = token_obj.proofs
    try:
        # Cashu's TokenV4 receive helper uses this resolver after load_mint().
        await wallet._expand_short_keyset_ids(proofs)
    except (KeyError, ValueError) as error:
        raise ValueError(
            "Cashu token references an unknown or ambiguous keyset"
        ) from error

    return proofs


async def _redeem_same_mint(
    wallet: Wallet, token_obj: Token, deposit: Deposit | None = None
) -> tuple[int, str, str]:  # amount, unit, mint_url
    """Redeem proofs at their own issuing mint (no cross-mint swap).

    split() re-mints the incoming proofs into fresh ones we own so the sender
    can't double-spend them. With include_fees=True the mint deducts its NUT-02
    per-proof input fee, so we end up holding only `amount - input_fees`. Credit
    that, not the face value, or routstr over-credits the user and its wallet
    drifts insolvent.
    """
    try:
        proofs = await _load_and_resolve_token_proofs(
            wallet,
            token_obj,
            op_name="redeem_load_mint",
        )
    except Exception as error:
        if is_mint_connection_error(error):
            logger.warning(
                "Same-mint redemption failed before swap dispatch",
                extra={
                    "event": "cashu_same_mint_redemption_failed",
                    "source_mint": token_obj.mint,
                    "source_unit": token_obj.unit,
                    "source_amount": token_obj.amount,
                    "cross_mint_fallback_attempted": False,
                    "action": "retry_with_token_from_another_mint",
                    "error": str(error),
                    "error_type": type(error).__name__,
                },
            )
            raise SourceMintConnectionError(
                "Issuing Cashu mint is unreachable"
            ) from error
        raise

    wallet.verify_proofs_dleq(proofs)
    input_fees = wallet.get_fees_for_proofs(proofs)
    if deposit is not None:
        amount = await deposit.redeem(
            wallet,
            proofs,
            resolve_trusted_source_mint(token_obj.mint) or str(wallet.url),
            token_obj.unit,
            input_fees,
        )
        return amount, token_obj.unit, token_obj.mint
    try:
        await run_mint_operation(
            lambda: wallet.split(proofs=proofs, amount=0, include_fees=True),
            op_name="redeem_split",
            mint_url=token_obj.mint,
            retry_timeouts=False,
        )
    except Exception as error:
        if isinstance(error, httpx.ConnectError):
            raise SourceMintConnectionError(
                "Issuing Cashu mint is unreachable"
            ) from error
        if is_mint_connection_error(error):
            logger.critical(
                "Same-mint swap outcome is ambiguous; sealing source token",
                extra={
                    "event": "cashu_same_mint_redemption_ambiguous",
                    "source_mint": token_obj.mint,
                    "source_unit": token_obj.unit,
                    "source_amount": token_obj.amount,
                    "action": "manual_reconciliation_required",
                    "error": str(error),
                    "error_type": type(error).__name__,
                },
            )
            raise TokenConsumedError(
                "Same-mint swap outcome is ambiguous; reconciliation required"
            ) from error
        raise

    return int(token_obj.amount) - input_fees, token_obj.unit, token_obj.mint


async def recieve_token(
    token: str,
    destination_unit: str | None = None,
    *,
    deposit: Deposit | None = None,
) -> tuple[int, str, str]:  # amount, unit, mint_url
    """Redeem a token on its own (trusted) mint while serializing proof mutation."""
    async with wallet_operation_guard():
        return await _recieve_token_locked(token, destination_unit, deposit=deposit)


def _normalized_mint_url(mint_url: str) -> str:
    """Fold cosmetic URL differences for trust comparison; keep path case,
    userinfo, non-default port, query and fragment so hosts never alias."""
    stripped = mint_url.strip()
    if any(char in stripped for char in "\t\r\n"):
        return stripped
    try:
        parts = urlsplit(stripped)
        port = parts.port
    except ValueError:
        return stripped
    scheme = parts.scheme.lower()
    if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        port = None
    netloc = (parts.hostname or "").lower()
    if parts.username is not None or parts.password is not None:
        netloc = f"{parts.username or ''}:{parts.password or ''}@{netloc}"
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit(
        (scheme, netloc, parts.path.rstrip("/"), parts.query, parts.fragment)
    )


def resolve_trusted_source_mint(mint_url: str) -> str | None:
    """Return the operator's spelling of ``mint_url`` if it is a trusted mint."""
    normalized = _normalized_mint_url(mint_url)
    if not normalized:
        return None
    for candidate in _trusted_destination_candidates():
        if candidate and _normalized_mint_url(candidate) == normalized:
            return candidate
    return None


def is_trusted_source_mint(mint_url: str) -> bool:
    """True if ``mint_url`` is the primary mint or one of the configured mints."""
    return resolve_trusted_source_mint(mint_url) is not None


async def _recieve_token_locked(
    token: str,
    destination_unit: str | None = None,
    *,
    deposit: Deposit | None = None,
) -> tuple[int, str, str]:
    """Redeem on the issuing mint; only trusted mints are accepted, never swapped."""
    token_obj = deserialize_token_from_string(token)
    mint_url = resolve_trusted_source_mint(token_obj.mint)
    if mint_url is None:
        raise UntrustedSourceMintError(f"Untrusted source mint: {token_obj.mint}")
    if destination_unit is not None and token_obj.unit != destination_unit:
        raise ValueError(
            "Cashu token unit does not match the API key liability unit: "
            f"expected {destination_unit}, got {token_obj.unit}"
        )

    wallet = await get_wallet(mint_url, token_obj.unit, load=False)
    logger.info(
        "Trying same-mint Cashu redemption",
        extra={
            "event": "cashu_same_mint_redemption",
            "source_mint": mint_url,
            "source_unit": token_obj.unit,
            "source_amount": token_obj.amount,
            "cross_mint_fallback_on_connection_failure": False,
        },
    )
    amount, unit, _ = await _redeem_same_mint(wallet, token_obj, deposit)
    return amount, unit, mint_url


def _largest_proofs_first(
    wallet: Wallet, proofs: list[Proof], amount: int
) -> list[Proof]:
    """Try exact coins first, then a largest-first candidate covering the swap fee."""
    eligible = sorted(
        wallet.active_proofs(proofs), key=lambda p: p.amount, reverse=True
    )
    limit = cashu_settings.mint_max_request_length
    selected: list[Proof] = []
    remaining = amount
    # Binary denominations admit greedy exact selection; custom amounts may miss
    # an exact combination and fall through to the swap candidate below.
    for proof in eligible:
        if len(selected) >= limit:
            break
        if proof.amount <= remaining:
            selected.append(proof)
            remaining -= proof.amount
            if remaining == 0:
                return selected

    selected = []
    total = 0
    for proof in eligible[:limit]:
        selected.append(proof)
        total += proof.amount
        if total == amount or total >= amount + wallet.get_fees_for_proofs(selected):
            return selected
    raise ValueError(
        "Too many small coins: selected proofs cover "
        f"{total - wallet.get_fees_for_proofs(selected)} {wallet.unit.name} "
        "after swap fees"
    )


async def send(amount: int, unit: str, mint_url: str | None = None) -> tuple[int, str]:
    """Create a token from the preferred mint or another funded trusted mint."""
    async with wallet_operation_guard():
        return await _send_locked(amount, unit, mint_url)


async def _send_locked(
    amount: int, unit: str, mint_url: str | None = None
) -> tuple[int, str]:
    effective_mint_url = await find_trusted_mint_with_funds(
        amount, unit, mint_url, force_reload=True
    )
    wallet = await get_wallet(effective_mint_url, unit)
    proofs = get_proofs_per_mint_and_unit(
        wallet, effective_mint_url, unit, not_reserved=True
    )
    proofs_for_mint = sum(proof.amount for proof in proofs)

    all_mint_urls = list({k.mint_url for k in wallet.keysets.values()})
    proof_summary = {
        f"{k.mint_url}/{k.unit.name}": sum(
            p.amount for p in wallet.proofs if p.id == k.id
        )
        for k in wallet.keysets.values()
    }
    # Show ALL proofs in DB by keyset_id, regardless of whether the loaded wallet
    # knows about that keyset. This reveals proofs orphaned under stale keysets.
    raw_proofs_by_keyset: dict[str, int] = {}
    for p in wallet.proofs:
        raw_proofs_by_keyset[p.id] = raw_proofs_by_keyset.get(p.id, 0) + p.amount
    logger.info(
        f"send: proof inventory | mint={effective_mint_url} unit={unit} amount={amount} "
        f"primary_mint={settings.primary_mint} liquid_proofs_for_mint={proofs_for_mint} "
        f"all_mints={all_mint_urls} by_keyset={proof_summary} "
        f"raw_proofs_by_keyset_id={raw_proofs_by_keyset} "
        f"total_wallet_proofs={sum(p.amount for p in wallet.proofs)}"
    )

    # Reserve proofs only after serialization succeeds — if serialize_proofs or
    # swap_to_send fails mid-way, proofs stay unreserved so dashboard balance
    # doesn't go negative.
    try:
        send_proofs, _ = await wallet.select_to_send(
            proofs, amount, set_reserved=False, include_fees=False
        )
    except RecursionError:
        # Covering the amount this way takes more inputs than a mint accepts;
        # swapping the largest coins may still fit.
        send_proofs = _largest_proofs_first(wallet, proofs, amount)
        if sum(proof.amount for proof in send_proofs) != amount:
            _, send_proofs = await wallet.split(send_proofs, amount)
    return amount, await _reserve_send_token(wallet, send_proofs)


_ADMIN_SEND = "admin-pending:"


async def _reserve_admin_token(wallet: Wallet, proofs: list[Proof], token: str) -> None:
    # Ordinary sends may already be in someone else’s hands.
    send_id = _ADMIN_SEND + db.cashu_transaction_id("out", token)
    async with wallet.db.connect() as conn:
        for proof in proofs:
            await update_proof(proof, reserved=True, send_id=send_id, conn=conn)
    for proof in proofs:
        proof.reserved = True
        proof.send_id = send_id


async def reconcile_admin_withdrawals() -> None:
    async with wallet_operation_guard():
        # Trusted wallets share the proofs DB. No keyset or mint load is needed.
        wallet = await get_wallet(settings.primary_mint, "sat", load=False)
        rows = await wallet.db.fetchall(
            "SELECT DISTINCT send_id FROM proofs WHERE reserved AND melt_id IS NULL "
            "AND send_id LIKE :prefix",
            {"prefix": _ADMIN_SEND + "%"},
        )
        for row in rows:
            send_id = str(row["send_id"])
            tx_id = send_id.removeprefix(_ADMIN_SEND)
            recorded = await db._cashu_transaction_exists(tx_id)
            # Only a committed audit permits returning the bearer token.
            await wallet.db.execute(
                "UPDATE proofs SET reserved = :recorded, send_id = :final "
                "WHERE send_id = :pending AND reserved AND melt_id IS NULL",
                {
                    "recorded": recorded,
                    "final": tx_id if recorded else None,
                    "pending": send_id,
                },
            )
        if rows:
            _wallet_last_load.clear()


async def _reserve_send_token(
    wallet: Wallet, proofs: list[Proof], *, admin_withdrawal: bool = False
) -> str:
    try:
        token = await wallet.serialize_proofs(
            proofs, include_dleq=False, legacy=False, memo=None
        )
    except Exception:
        await wallet.set_reserved_for_send(proofs, reserved=False)
        raise
    if admin_withdrawal:
        await _reserve_admin_token(wallet, proofs, token)
    else:
        await wallet.set_reserved_for_send(proofs, reserved=True)
    return token


async def send_token(amount: int, unit: str, mint_url: str | None = None) -> str:
    _, token = await send(amount, unit, mint_url)
    return token


class InsufficientOwnerCashuBalance(ValueError):
    """No trusted mint can fund the send and any split fee from owner surplus."""


async def send_token_from_owner_locked(
    amount: int,
    unit: str,
    mint_url: str | None = None,
    *,
    fallback_on_owner_shortfall: bool = False,
    admin_withdrawal: bool = False,
) -> str:
    """Select and reserve an owner-funded token under the caller's wallet lock."""
    selection_error: ValueError | None = None
    async for mint, wallet, proofs in _trusted_wallets_for_send(
        unit, mint_url, force_reload=True
    ):
        if sum(p.amount for p in proofs) < amount:
            continue
        try:
            proofs = await slow_filter_spend_proofs(
                proofs, wallet, retry_on_rate_limit=False
            )
        except Exception as error:
            if not (is_mint_connection_error(error) or is_mint_rate_limited(error)):
                raise
            if not fallback_on_owner_shortfall:
                break
            continue
        surplus = await _owner_balance_for_mint_and_unit(
            mint, unit, sum(p.amount for p in proofs)
        )
        if surplus < amount:
            if not fallback_on_owner_shortfall:
                break
            continue
        try:
            send_proofs = _largest_proofs_first(wallet, proofs, amount)
        except ValueError as error:
            selection_error = error
            if not fallback_on_owner_shortfall:
                break
            continue
        if sum(p.amount for p in send_proofs) != amount:
            # A split burns the input fee out of the node's kept proofs.
            if amount + wallet.get_fees_for_proofs(send_proofs) > surplus:
                if not fallback_on_owner_shortfall:
                    break
                continue
            _, send_proofs = await wallet.split(send_proofs, amount)
        return await _reserve_send_token(
            wallet, send_proofs, admin_withdrawal=admin_withdrawal
        )
    if selection_error is not None:
        raise selection_error
    raise InsufficientOwnerCashuBalance("Insufficient withdrawable owner balance")


class Bolt11PaymentNotAttempted(Exception):
    """The invoice was definitively not paid, so the attempt can be retried.

    Raised only where the mint's own answer rules out a settlement: coin
    selection never reached ``melt``, or ``melt`` returned an explicit unpaid
    state. Any proofs reserved along the way are released before this is
    raised.
    """


class Bolt11PaymentAmbiguous(Exception):
    """The payment may or may not have settled, so it must not be retried.

    Raised when ``melt`` errored, timed out, or came back pending. The selected
    proofs stay reserved: the mint may still complete the payment with them,
    and spending them elsewhere would be a double spend.
    """


@dataclass
class Bolt11PaymentPlan:
    invoice: str
    wallet: Wallet
    proofs: list[Proof]
    quote: MeltQuote
    mint_url: str
    unit: str

    @property
    def invoice_amount_sats(self) -> int:
        amount = int(self.quote.amount)
        return amount if self.unit == "sat" else (amount + 999) // 1000

    @property
    def maximum_spend_sats(self) -> int:
        maximum = (
            int(self.quote.amount)
            + int(self.quote.fee_reserve)
            + int(self.wallet.get_fees_for_proofs(self.proofs))
        )
        return maximum if self.unit == "sat" else (maximum + 999) // 1000


def _to_msats(amount: int, unit: str) -> int:
    return _sats_to_msats(amount) if unit == "sat" else amount


async def _other_wallets_unreserved_msats(mint_url: str, unit: str) -> int:
    """Sum unreserved proofs of every other trusted wallet, in msats.

    Every wallet shares one db, so two queries answer for all of them. Loading
    a wallet per mint and unit instead refetched keysets from each mint on
    every call and rate-limited them.

    Read fresh, not from a wallet's snapshot: this total only ever raises the
    payout ceiling, and a snapshot up to 30s stale could hide another
    process's reservation.
    """
    wallet = await get_wallet(mint_url, unit, load=False)
    trusted = set(_mints_to_inspect())
    origins: dict[str, tuple[str, str]] = {}
    for keyset in await get_cashu_keysets(db=wallet.db):
        keyset_unit = keyset.unit if isinstance(keyset.unit, str) else keyset.unit.name
        origin = (keyset.mint_url, keyset_unit)
        if origin == (mint_url, unit):
            continue
        if keyset.mint_url in trusted and keyset_unit in ("sat", "msat"):
            origins[keyset.id] = origin
    rows = await wallet.db.fetchall(
        "SELECT id, SUM(amount) AS amount FROM proofs"
        " WHERE reserved IS NOT TRUE GROUP BY id"
    )
    return sum(
        _to_msats(row["amount"], origins[row["id"]][1])
        for row in rows
        if row["id"] in origins
    )


def _routstr_fee_owed_msats(fee: db.RoutstrFee) -> int:
    """The platform fee the node still owes: accrued plus any payout in flight."""
    return fee.accumulated_msats + fee.payout_in_progress_msats


async def _owner_balance_for_mint_and_unit(
    mint_url: str,
    unit: str,
    proofs_balance: int,
    *,
    reserve_routstr_fee: bool = False,
) -> int:
    """Return owner funds in one wallet, in that wallet's unit.

    A key's refund mint is a preference, not funding provenance: a key topped
    up from a second mint keeps its original refund mint. Hence two bounds —
    the per-mint one keeps refunds serviceable from the mint they name, the
    global one stops misattributed customer funds being paid out as profit.

    With ``reserve_routstr_fee`` the platform fee still owed counts as a
    liability as well, so the operator payout cannot spend the surplus the fee
    payout is waiting for. The fee payout melts from the primary mint's sat
    wallet, so the fee is a liability of that wallet's per-mint bound and of
    the global bound. The fee payout itself leaves it off: it may spend its
    own reservation.

    The in-flight part is deliberately cautious: while a fee melt awaits
    reconciliation its proofs may already be reserved or spent, so they are
    missing from the assets and reserved again here. The operator payout is
    then short by at most the in-flight amount until the quote reconciles.
    """
    others_msats = await _other_wallets_unreserved_msats(mint_url, unit)
    async with db.create_session() as session:
        mint_liability = await db.user_liability_for_mint_and_unit(
            session, mint_url, unit
        )
        total_liability = await db.total_user_liability(session)
        fee_owed = (
            _routstr_fee_owed_msats(await db.get_routstr_fee(session))
            if reserve_routstr_fee
            else 0
        )
    if mint_url == settings.primary_mint and unit == "sat":
        mint_liability += fee_owed
    proofs_msats = _to_msats(proofs_balance, unit)
    return _owner_surplus(
        unit,
        proofs_msats,
        proofs_msats + others_msats,
        mint_liability,
        total_liability + fee_owed,
    )


def _owner_surplus(
    unit: str,
    proofs_msats: int,
    total_proofs_msats: int,
    mint_liability_msats: int,
    total_liability_msats: int,
) -> int:
    surplus = min(
        proofs_msats - mint_liability_msats,
        total_proofs_msats - total_liability_msats,
    )
    return max(0, _msats_to_sats(surplus) if unit == "sat" else surplus)


async def maximum_owner_cashu_balance_sats() -> int:
    """Return the largest conservatively owner-funded mint/unit balance."""
    details, _, _, _ = await get_cached_balances()
    async with db.create_session() as session:
        liability_sats = _msats_to_sats_ceil(await db.total_user_liability(session))
    balances = [
        (
            detail["wallet_balance"]
            if detail["unit"] == "sat"
            else _msats_to_sats(detail["wallet_balance"])
        )
        - liability_sats
        for detail in details
        if not detail.get("error")
    ]
    return max([0, *balances])


async def prepare_bolt11_payment(invoice: str) -> Bolt11PaymentPlan:
    """Choose the sufficiently funded configured mint with most owner funds.

    Candidate discovery reads balances, user liabilities, and melt quotes. Coin
    selection, which may split proofs, is deferred until the winner is known.

    Runs under ``wallet_operation_guard``: the plan snapshots live proof state,
    which another worker process could otherwise mutate mid-read. Callers that
    go on to execute the plan should hold the guard across both calls so the
    snapshot stays valid.
    """
    async with wallet_operation_guard():
        return await _prepare_bolt11_payment(invoice)


async def _prepare_bolt11_payment(invoice: str) -> Bolt11PaymentPlan:
    mint_urls = list(dict.fromkeys([*settings.cashu_mints, settings.primary_mint]))
    candidates: list[tuple[int, Wallet, list[Proof], MeltQuote, str, str]] = []
    failures: list[dict[str, str]] = []
    evaluated = 0

    for mint_url in mint_urls:
        if not mint_url:
            continue
        for unit in ("sat", "msat"):
            try:
                # force_reload: the guard's flock only serializes access — a
                # cached wallet can still hold proof state from before another
                # process's reservation landed on disk.
                wallet = await get_wallet(mint_url, unit, force_reload=True)
                proofs = get_proofs_per_mint_and_unit(
                    wallet, mint_url, unit, not_reserved=True
                )
                proofs = await slow_filter_spend_proofs(proofs, wallet)
                proofs_balance = sum(proof.amount for proof in proofs)
                if proofs_balance <= 0:
                    evaluated += 1
                    continue

                quote = await wallet.melt_quote(invoice=invoice)
                evaluated += 1
                # select_to_send runs with include_fees=True, so the input fee
                # has to be part of sufficiency too. Without it a mint passes
                # this filter and then fails coin selection.
                required = (
                    quote.amount
                    + quote.fee_reserve
                    + wallet.get_fees_for_proofs(proofs)
                )
                owner_balance = await _owner_balance_for_mint_and_unit(
                    mint_url, unit, proofs_balance
                )
                if owner_balance < required:
                    continue
                owner_balance_msats = _to_msats(owner_balance, unit)
                candidates.append(
                    (owner_balance_msats, wallet, proofs, quote, mint_url, unit)
                )
            except Exception as e:
                failures.append({"mint_url": mint_url, "unit": unit, "error": str(e)})
                logger.debug(
                    "Cashu mint cannot fund BOLT11 invoice",
                    extra={"mint_url": mint_url, "unit": unit, "error": str(e)},
                )

    if not candidates:
        if failures:
            logger.warning(
                "No Cashu mint could fund the BOLT11 invoice",
                extra={"evaluated": evaluated, "failures": failures},
            )
        if evaluated == 0 and failures:
            raise RuntimeError("Every configured Cashu mint refused the payment")
        raise ValueError(
            "No configured Cashu mint has enough balance after user liabilities to pay invoice"
        )

    _, wallet, proofs, quote, mint_url, unit = max(candidates, key=lambda item: item[0])
    return Bolt11PaymentPlan(invoice, wallet, proofs, quote, mint_url, unit)


async def execute_bolt11_payment(plan: Bolt11PaymentPlan) -> tuple[int, str, str]:
    """Execute a prepared payment, separating retryable from ambiguous failure.

    Raises ``Bolt11PaymentNotAttempted`` when the invoice provably did not
    settle, and ``Bolt11PaymentAmbiguous`` when the outcome is unknown. Callers
    may safely retry the first and must never retry the second.

    Runs under ``wallet_operation_guard``: coin selection and reservation must
    not race another worker process spending the same proofs.
    """
    async with wallet_operation_guard():
        return await _execute_bolt11_payment(plan)


async def select_melt_inputs(
    wallet: Wallet, proofs: list[Proof], needed: int
) -> list[Proof]:
    """Select proofs covering ``needed`` plus the input fee the mint will charge.

    cashu's coinselect sums fractional per-proof fees and only checks the bare
    amount, so it can return a selection the mint rejects as underfunded.
    """
    target = needed
    for _ in range(3):
        selected, _ = await wallet.select_to_send(
            proofs, target, set_reserved=False, include_fees=True
        )
        shortfall = (
            needed
            + wallet.get_fees_for_proofs(selected)
            - sum(proof.amount for proof in selected)
        )
        if shortfall <= 0:
            return selected
        target += shortfall
    raise ValueError("Coin selection cannot cover the melt and its input fees")


async def _execute_bolt11_payment(plan: Bolt11PaymentPlan) -> tuple[int, str, str]:
    # Select unreserved, mirroring send_token: a selection failure must not
    # strand proofs that were never handed to the mint.
    try:
        selected = await select_melt_inputs(
            plan.wallet, plan.proofs, plan.quote.amount + plan.quote.fee_reserve
        )
    except Exception as e:
        raise Bolt11PaymentNotAttempted(f"Coin selection failed: {e}") from e

    # cashu builds the change only when wallet.melt itself returns paid.
    try:
        await record_melt_change_outputs(
            plan.wallet, plan.quote.quote, plan.quote.fee_reserve
        )
    except Exception as e:
        raise Bolt11PaymentNotAttempted(
            f"Could not record the melt's change outputs: {e}"
        ) from e

    await plan.wallet.set_reserved_for_send(selected, reserved=True)

    try:
        result = await asyncio.wait_for(
            plan.wallet.melt(
                proofs=selected,
                invoice=plan.invoice,
                fee_reserve_sat=plan.quote.fee_reserve,
                quote_id=plan.quote.quote,
            ),
            timeout=60,
        )
    except BaseException as e:
        # The mint may still be settling with these proofs, so they must stay
        # reserved — but cashu's melt() un-reserves them itself on a mint
        # transport error, the exact ambiguous case. Re-reserve with the melt
        # quote id, not as a send: get_melt_quote() finds the proofs to settle
        # by melt_id, so a send-style reservation would strand them — paid
        # proofs never invalidated, unpaid ones never released. BaseException
        # includes task cancellation after the melt was submitted.
        try:
            await asyncio.shield(
                plan.wallet.set_reserved_for_melt(
                    selected, reserved=True, quote_id=plan.quote.quote
                )
            )
        except BaseException:
            logger.critical(
                "Could not re-reserve proofs after an ambiguous melt",
                extra={"mint_url": plan.mint_url, "quote_id": plan.quote.quote},
            )
        if isinstance(e, asyncio.CancelledError):
            raise
        raise Bolt11PaymentAmbiguous(f"Cashu melt did not return: {e}") from e

    raw_state = getattr(result, "state", None)
    state = str(raw_state).lower().rsplit(".", 1)[-1] if raw_state is not None else ""
    if state == "paid" or getattr(result, "paid", None) is True:
        change = getattr(result, "change", None) or []
        paid = sum(proof.amount for proof in selected) - sum(
            int(item.amount) for item in change
        )
        await forget_melt_change_outputs(plan.wallet, plan.quote.quote)
        return paid, plan.mint_url, plan.unit

    if state == "unpaid":
        # The mint is telling us it did not pay, so the proofs are ours again.
        await plan.wallet.set_reserved_for_send(selected, reserved=False)
        await forget_melt_change_outputs(plan.wallet, plan.quote.quote)
        raise Bolt11PaymentNotAttempted("Cashu mint reported the melt as unpaid")

    raise Bolt11PaymentAmbiguous(
        f"Cashu melt did not reach a final state: {state or 'unknown'}"
    )


async def check_bolt11_payment_status(mint_url: str, unit: str, quote_id: str) -> str:
    """Ask the mint what became of an earlier melt attempt.

    Returns ``"paid"``, ``"unpaid"``, ``"pending"``, or ``"unknown"``. This is
    the durable reconciliation path for an ambiguous payment: cashu's
    ``get_melt_quote`` also settles the wallet database — invalidating the
    proofs on ``paid`` and releasing their reservation on ``unpaid`` — so a
    caller that sees ``"unpaid"`` may safely retry with the same funds. cashu
    drops the NUT-08 change of a quote it learns as paid here, so that change
    is restored from the blank outputs recorded before the melt.

    Runs under ``wallet_operation_guard`` because of that side effect: it
    mutates proof state and must not race other processes' wallet operations.
    """
    async with wallet_operation_guard():
        return await _check_bolt11_payment_status_locked(mint_url, unit, quote_id)


async def _check_bolt11_payment_status_locked(
    mint_url: str, unit: str, quote_id: str
) -> str:
    """Check a melt quote while the caller holds ``wallet_operation_guard``."""
    try:
        wallet = await get_wallet(mint_url, unit, force_reload=True)
        quote = await wallet.get_melt_quote(quote_id)
    except Exception as e:
        logger.warning(
            "Could not query the mint for a melt quote's status",
            extra={"mint_url": mint_url, "quote_id": quote_id, "error": str(e)},
        )
        return "unknown"
    if quote is None:
        return "unknown"
    state = str(getattr(quote, "state", "")).lower().rsplit(".", 1)[-1]
    if state == "paid":
        # The record outlives "unpaid": a mint can still pay after saying so.
        await recover_melt_change(wallet, quote_id)
    if state in ("paid", "unpaid", "pending"):
        return state
    return "unknown"


async def release_token_reservation(token: str) -> None:
    """Release a token that was created locally but never handed off."""
    async with wallet_operation_guard():
        token_obj = deserialize_token_from_string(token)
        wallet = await get_wallet(token_obj.mint, token_obj.unit, load=False)
        # This is a local wallet-DB refresh; reservation release must still work
        # while the mint is unavailable or cooling down.
        await wallet.set_reserved_for_send(token_obj.proofs, reserved=False)
        await wallet.load_proofs(reload=True)


def token_mint_url(token: str, fallback: str | None = None) -> str:
    try:
        return str(deserialize_token_from_string(token).mint)
    except Exception:
        if fallback is None:
            raise
        return fallback


def preferred_trusted_mint() -> str:
    """Return the first configured trusted mint in operator priority order."""
    for mint_url in settings.cashu_mints:
        candidate = mint_url.strip()
        if candidate:
            return candidate
    raise ValueError("No trusted mint is configured")


class NoSpendableMint(ValueError):
    """Mint selection failed before send touched any proofs."""


async def find_trusted_mint_with_funds(
    amount: int,
    unit: str,
    preferred_mint: str | None = None,
    *,
    force_reload: bool = False,
) -> str:
    """Choose a trusted mint that can cover a refund without waiting on cooldown."""
    balances: dict[str, int] = {}
    async for mint_url, _, proofs in _trusted_wallets_for_send(
        unit, preferred_mint, force_reload=force_reload
    ):
        balances[mint_url] = sum(proof.amount for proof in proofs)
        if balances[mint_url] >= amount:
            return mint_url
    raise NoSpendableMint(
        f"No trusted mint has {amount} {unit} available; balances={balances}"
    )


async def _trusted_wallets_for_send(
    unit: str, preferred_mint: str | None, *, force_reload: bool
) -> AsyncGenerator[tuple[str, Wallet, list[Proof]], None]:
    trusted = list(dict.fromkeys([settings.primary_mint, *settings.cashu_mints]))
    if preferred_mint is not None and preferred_mint in trusted:
        trusted.remove(preferred_mint)
        trusted.insert(0, preferred_mint)
    for mint_url in trusted:
        if not mint_url or mint_cooldown_remaining(mint_url) > 0:
            continue
        try:
            wallet = await get_wallet(
                mint_url,
                unit,
                retry_on_rate_limit=False,
                force_reload=force_reload,
            )
        except Exception as error:
            if is_mint_connection_error(error) or is_mint_rate_limited(error):
                continue
            raise
        proofs = get_proofs_per_mint_and_unit(wallet, mint_url, unit, not_reserved=True)
        yield mint_url, wallet, proofs


def _trusted_destination_candidates(
    candidates: list[str] | None = None,
) -> list[str]:
    trusted = list(dict.fromkeys([settings.primary_mint, *settings.cashu_mints]))
    if candidates is None:
        return trusted
    selected = list(dict.fromkeys(candidates))
    untrusted = [mint_url for mint_url in selected if mint_url not in trusted]
    if untrusted:
        raise ValueError(f"Untrusted destination mint: {untrusted[0]}")
    if not selected:
        raise ValueError("At least one trusted destination mint is required")
    return selected


async def known_credit(
    cashu_token: str, key: db.ApiKey, session: db.AsyncSession
) -> int | None:
    """The msats this deposit already added to ``key``, or None if it did not.

    Lets a caller replay the receipt for a deposit it already made instead of
    redeeming the same token again (which the mint would refuse as already
    spent) or swapping it twice. Read-only.

    A lookup that cannot be answered returns None rather than raising. The
    fallback is the deposit path this node had before the ledger was
    searchable: redeem, and let the mint refuse a spent token. A failure here
    therefore degrades the answer, never the accounting.
    """
    from .topup_status import credited_row_for_token, normalize_token

    try:
        row = await credited_row_for_token(session, normalize_token(cashu_token))
    except Exception as error:
        logger.warning(
            "Could not check whether this deposit was already credited",
            extra={
                "event": "cashu_topup_replay_lookup_failed",
                "key_hash": key.hashed_key[:8],
                "error": str(error),
                "error_type": type(error).__name__,
            },
        )
        return None
    if row is None or row.api_key_hashed_key != key.hashed_key:
        return None
    return _sats_to_msats(row.amount) if row.unit == "sat" else row.amount


async def credit_balance(
    cashu_token: str, key: db.ApiKey, session: db.AsyncSession
) -> int:
    async with wallet_operation_guard():
        return await _credit_balance_locked(cashu_token, key, session)


async def _credit_balance_locked(
    cashu_token: str, key: db.ApiKey, session: db.AsyncSession
) -> int:
    logger.info(
        "Starting Cashu balance credit",
        extra={
            "event": "cashu_credit_started",
            "key_hash": key.hashed_key[:8],
        },
    )

    try:
        deposit = Deposit(cashu_token, key=key)
        amount, unit, mint_url = await recieve_token(
            cashu_token,
            deposit=deposit,
            destination_unit=key.refund_currency
            if isinstance(key.refund_currency, str)
            else None,
        )
        logger.info(
            "credit_balance: Token redeemed successfully",
            extra={"amount": amount, "unit": unit, "mint_url": mint_url},
        )
        return await _apply_credit_locked(
            key,
            session,
            amount=amount,
            unit=unit,
            mint_url=mint_url,
            token=cashu_token,
            deposit_id=deposit.swap_id,
        )
    except Exception as e:
        classification = classify_redemption_error(e)
        expected_codes = {
            "cashu_token_already_spent",
            "cashu_source_mint_unreachable",
            "cashu_mint_unreachable",
            "cashu_mint_rate_limited",
            "cashu_mint_timeout",
        }
        log = (
            logger.info
            if classification is not None and classification[3] in expected_codes
            else logger.error
        )
        log(
            "credit_balance: Token redemption failed",
            extra={
                "error": str(e),
                "error_type": type(e).__name__,
                "error_code": classification[3] if classification else None,
            },
        )
        raise


async def _apply_credit_locked(
    key: db.ApiKey,
    session: db.AsyncSession,
    *,
    amount: int,
    unit: str,
    mint_url: str,
    token: str,
    refund_mint_url: str | None = None,
    swap_id: str | None = None,
    deposit_id: str | None = None,
) -> int:
    """Atomically credit a redeemed amount and record its ledger row.

    ``amount`` is in ``unit``. ``refund_mint_url`` overrides the mint pinned as
    the key's refund destination when the key has none yet. When ``swap_id`` is
    present, the same transaction also claims the swap's ``minted`` state, so
    reconciliation can never apply one minted quote twice.

    The ledger row's primary key is derived from the token, inside this
    transaction, so ``POST .../topup/status`` can find it without scanning and a
    duplicate id would surface as a write failure here rather than as two
    receipts for one deposit.
    """
    original_amount = amount
    if unit == "sat":
        amount = _sats_to_msats(amount)
        logger.info("credit_balance: Converted to msat", extra={"amount_msat": amount})

    if amount <= 0:
        logger.error(
            "credit_balance: Redeemed amount is zero or negative; refusing to credit",
            extra={"amount": amount, "unit": unit, "mint_url": mint_url},
        )
        raise ValueError(f"Redeemed token amount must be positive, got {amount} msats")

    logger.info(
        "credit_balance: Updating balance",
        extra={"old_balance": key.balance, "credit_amount": amount},
    )

    try:
        updates: dict[str, object] = {"balance": db.ApiKey.balance + amount}
        if key.refund_mint_url is None:
            updates["refund_mint_url"] = refund_mint_url or mint_url
        if key.refund_currency is None:
            updates["refund_currency"] = unit
        result = await session.exec(  # type: ignore[call-overload]
            update(db.ApiKey)
            .where(col(db.ApiKey.hashed_key) == key.hashed_key)
            .values(**updates)
        )
        if (getattr(result, "rowcount", 0) or 0) == 0:
            raise TokenConsumedError(
                "Token redeemed but the API key disappeared before the "
                "credit could be recorded"
            )

        if deposit_id is not None:
            await db.claim_deposit(session, deposit_id, "deposit")

        if swap_id is not None:
            claimed = await session.exec(  # type: ignore[call-overload]
                update(db.CashuSwap)
                .where(col(db.CashuSwap.id) == swap_id)
                .where(col(db.CashuSwap.status) == "minted")
                .values(status="credited", error=None, updated_at=int(time.time()))
            )
            if (getattr(claimed, "rowcount", 0) or 0) != 1:
                raise TokenConsumedError(
                    "Swapped funds were already credited or their journal vanished"
                )

        from .topup_status import deposit_row_id, normalize_token

        session.add(
            db.CashuTransaction(
                id=deposit_row_id(normalize_token(token)),
                token=token,
                amount=original_amount,
                unit=unit,
                mint_url=mint_url,
                type="in",
                source="apikey",
                api_key_hashed_key=key.hashed_key,
            )
        )
        await session.flush()
        await session.refresh(key)
        await session.commit()
    except TokenConsumedError:
        await session.rollback()
        raise
    except Exception as db_error:
        await session.rollback()
        raise TokenConsumedError(
            "Token redeemed but crediting the balance failed"
        ) from db_error

    logger.info(
        "credit_balance: Balance updated successfully",
        extra={"new_balance": key.balance},
    )
    logger.debug(
        "Cashu token successfully redeemed and stored",
        extra={"amount": amount, "unit": unit, "mint_url": mint_url},
    )
    return amount


_wallets: dict[str, Wallet] = {}
# Proofs require a shorter refresh interval than remote mint metadata.
_wallet_last_load: dict[str, float] = {}
_wallet_last_mint_load: dict[str, float] = {}
# Metadata loads the mint answered but that left the wallet unusable, replayed
# for the reload interval so the failure costs one request, not one per call.
_wallet_mint_load_errors: dict[str, tuple[float, Exception]] = {}
_wallet_load_locks: dict[str, asyncio.Lock] = {}


async def get_wallet(
    mint_url: str,
    unit: str = "sat",
    load: bool = True,
    retry_on_rate_limit: bool = True,
    force_reload: bool = False,
    load_proofs: bool = True,
    force_reload_proofs: bool = False,
) -> Wallet:
    global _wallets, _wallet_last_load, _wallet_last_mint_load, _wallet_load_locks
    id = f"{mint_url}_{unit}"
    lock = _wallet_load_locks.setdefault(id, asyncio.Lock())
    # A deposit may wait for this lock with the wallet lock in hand.
    async with lock, fail_fast_mint_operations():
        if id not in _wallets:
            _wallets[id] = await Wallet.with_db(mint_url, db=".wallet", unit=unit)

        if load:
            now = time.monotonic()
            last_mint_load = _wallet_last_mint_load.get(id)
            if (
                force_reload
                or last_mint_load is None
                or now - last_mint_load >= _WALLET_MINT_RELOAD_MIN_INTERVAL_SECONDS
            ):
                cached_error = _wallet_mint_load_errors.get(id)
                if (
                    not force_reload
                    and cached_error is not None
                    and now - cached_error[0] < _WALLET_MINT_RELOAD_MIN_INTERVAL_SECONDS
                ):
                    raise cached_error[1]
                try:
                    await run_mint_operation(
                        lambda: (
                            _wallets[id].load_mint(force_refresh=True)
                            if force_reload
                            else _wallets[id].load_mint()
                        ),
                        op_name="load_mint",
                        mint_url=mint_url,
                        retry_on_rate_limit=retry_on_rate_limit,
                    )
                except Exception as error:
                    # Transport failures and 429s stay retryable; the rate
                    # guard owns those. Anything else means the mint answered
                    # and still cannot serve this wallet.
                    if not (
                        is_mint_connection_error(error) or _is_mint_rate_limited(error)
                    ):
                        _wallet_mint_load_errors[id] = (time.monotonic(), error)
                    raise
                _wallet_mint_load_errors.pop(id, None)
                _wallet_last_mint_load[id] = time.monotonic()

            if load_proofs:
                last_proof_load = _wallet_last_load.get(id)
                if (
                    force_reload
                    or force_reload_proofs
                    or last_proof_load is None
                    or now - last_proof_load
                    >= _WALLET_PROOF_RELOAD_MIN_INTERVAL_SECONDS
                ):
                    await run_mint_operation(
                        lambda: _wallets[id].load_proofs(reload=True),
                        op_name="load_proofs",
                        mint_url=mint_url,
                        retry_on_rate_limit=retry_on_rate_limit,
                    )
                    _wallet_last_load[id] = time.monotonic()
        return _wallets[id]


_FOREIGN_WALLET_PREFIX = "routstr-foreign-"
# Far longer than any operation on a foreign mint may take.
_FOREIGN_WALLET_ABANDONED_SECONDS = 3600


def remove_abandoned_foreign_wallets() -> None:
    """Delete throwaway wallets whose process was killed before it could."""
    cutoff = time.time() - _FOREIGN_WALLET_ABANDONED_SECONDS
    for path in Path(tempfile.gettempdir()).glob(f"{_FOREIGN_WALLET_PREFIX}*"):
        try:
            if path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


@asynccontextmanager
async def foreign_wallet(mint_url: str, unit: str) -> AsyncGenerator[Wallet, None]:
    """Open a throwaway wallet for a mint the operator does not trust.

    cashu keys proofs by secret and derivation counters by keyset id, with no
    mint column, so on the trusted database a hostile mint could reuse a trusted
    keyset id to release or delete trusted proofs. This wallet has its own
    database and seed and both are deleted on exit. Anything a swap needs later
    must be on its ``CashuSwap`` row.
    """
    with tempfile.TemporaryDirectory(
        prefix=_FOREIGN_WALLET_PREFIX, ignore_cleanup_errors=True
    ) as directory:
        wallet = await Wallet.with_db(mint_url, db=directory, unit=unit)
        try:
            yield wallet
        finally:
            await wallet.db.engine.dispose()


def get_proofs_per_mint_and_unit(
    wallet: Wallet, mint_url: str, unit: str, not_reserved: bool = False
) -> list[Proof]:
    valid_keyset_ids = [
        k.id
        for k in wallet.keysets.values()
        if k.mint_url == mint_url and k.unit.name == unit
    ]
    proofs = [p for p in wallet.proofs if p.id in valid_keyset_ids]
    if not_reserved:
        proofs = [p for p in proofs if not p.reserved]
    return proofs


async def slow_filter_spend_proofs(
    proofs: list[Proof],
    wallet: Wallet,
    *,
    retry_on_rate_limit: bool = True,
) -> list[Proof]:
    return await filter_unspent_proofs(
        proofs, wallet, retry_on_rate_limit=retry_on_rate_limit
    )


class BalanceDetail(TypedDict, total=False):
    mint_url: str
    unit: str
    wallet_balance: int
    user_balance: int
    owner_balance: int
    withdrawable_balance: int
    error: str
    error_code: str
    retry_after_seconds: float


async def with_withdrawable_balances(
    details: list[BalanceDetail],
) -> list[BalanceDetail]:
    """Project owner limits from checked proofs; issuing a token rechecks under lock."""
    trusted = set(_mints_to_inspect())
    available = {
        (row["mint_url"], row["unit"]): _to_msats(row["wallet_balance"], row["unit"])
        for row in details
        if not row.get("error")
        and row["mint_url"] in trusted
        and row["unit"] in ("sat", "msat")
        and row["wallet_balance"] > 0
    }
    total_available = sum(available.values())
    limits: dict[tuple[str, str], int] = {}
    if available:
        async with db.create_session() as session:
            total_liability = await db.total_user_liability(session)
            for (mint, unit), proofs in available.items():
                liability = await db.user_liability_for_mint_and_unit(
                    session, mint, unit
                )
                limits[mint, unit] = _owner_surplus(
                    unit, proofs, total_available, liability, total_liability
                )
    return [
        {**row, "withdrawable_balance": limits.get((row["mint_url"], row["unit"]), 0)}
        for row in details
    ]


_BALANCE_FETCH_RETRY_SECONDS = 60.0
_BALANCE_CACHE_SECONDS = 60.0
_BALANCE_FORCED_REFRESH_MIN_SECONDS = 10.0
_MINT_UNITS_CACHE_SECONDS = 300.0
_balance_fetch_failures: dict[tuple[str, str], tuple[float, str, str]] = {}
_balance_rate_limits: dict[str, tuple[float, str]] = {}
_balance_cache: tuple[float, tuple[list[BalanceDetail], int, int, int]] | None = None
_balance_cache_lock = asyncio.Lock()
_balance_cache_generation = 0
_balance_fetch_locks: dict[str, asyncio.Lock] = {}
_mint_supported_units: dict[tuple[str, str | None], tuple[float, list[str]]] = {}


def _bolt11_units(wallet: Wallet, nut_number: int) -> set[str] | None:
    mint_info = wallet.mint_info
    nuts = mint_info.nuts if mint_info is not None else None
    nut = (nuts.get(nut_number) or nuts.get(str(nut_number))) if nuts else None
    if not isinstance(nut, dict) or "methods" not in nut:
        return None
    if nut.get("disabled") is True:
        return set()
    methods = nut.get("methods")
    if not isinstance(methods, list):
        return set()
    return {
        str(method.get("unit"))
        for method in methods
        if isinstance(method, dict)
        and method.get("method") == "bolt11"
        and method.get("unit")
        and method.get("disabled") is not True
    }


async def get_supported_mint_units(
    mint_url: str, *, bolt11_operation: str | None = None
) -> list[str]:
    """Discover active units without activating a unit-specific wallet."""
    if bolt11_operation not in (None, "mint", "melt"):
        raise ValueError(f"Unsupported Bolt11 operation: {bolt11_operation}")
    cache_key = (mint_url, bolt11_operation)
    now = time.monotonic()
    cached = _mint_supported_units.get(cache_key)
    if cached is not None and now < cached[0]:
        return cached[1]

    # Wallet construction requires a unit, but keyset discovery does not. Avoid
    # load_mint(), which activates that bootstrap unit before we know the mint's
    # supported units.
    wallet = await get_wallet(mint_url, "sat", load=False)
    lock = _mint_metadata_load_locks.setdefault(mint_url, asyncio.Lock())
    async with lock:
        last = _mint_metadata_last_load.get(mint_url)
        metadata_fresh = (
            last is not None
            and time.monotonic() - last < _WALLET_MINT_RELOAD_MIN_INTERVAL_SECONDS
        )
        # Share the fetch with Wallet.load_mint(): both read every keyset and
        # the mint info, so whichever runs first serves the other from the DB.
        if metadata_fresh:
            if bolt11_operation is not None:
                await wallet.load_mint_info(reload=False)
        else:
            await run_mint_operation(
                wallet.load_mint_keysets,
                op_name="discover_mint_keysets",
                mint_url=mint_url,
                retry_on_rate_limit=False,
            )
            await run_mint_operation(
                lambda: wallet.load_mint_info(reload=True),
                op_name="discover_mint_info",
                mint_url=mint_url,
                retry_on_rate_limit=False,
            )
            _mint_metadata_last_load[mint_url] = time.monotonic()

    keysets = await get_cashu_keysets(mint_url=wallet.url, db=wallet.db)
    units: list[str] = []
    for keyset in keysets:
        if not keyset.active or keyset.unit is None:
            continue
        unit = keyset.unit if isinstance(keyset.unit, str) else keyset.unit.name
        if unit and unit not in units:
            units.append(unit)

    if bolt11_operation is not None:
        nut_number = 4 if bolt11_operation == "mint" else 5
        bolt11_units = _bolt11_units(wallet, nut_number)
        if bolt11_units is not None:
            units = [unit for unit in units if unit in bolt11_units]

    _mint_supported_units[cache_key] = (
        time.monotonic() + _MINT_UNITS_CACHE_SECONDS,
        units,
    )
    return units


async def _get_supported_mint_units(mint_url: str) -> list[str]:
    units = await get_supported_mint_units(mint_url)
    if not units:
        return [settings.primary_mint_unit]
    if settings.primary_mint_unit in units:
        units = [settings.primary_mint_unit, *units]
        units = list(dict.fromkeys(units))
    return units


def _balance_error(
    mint_url: str,
    unit: str,
    error: str,
    *,
    error_code: str,
    retry_after_seconds: float | None = None,
) -> BalanceDetail:
    detail: BalanceDetail = {
        "mint_url": mint_url,
        "unit": unit,
        "wallet_balance": 0,
        "user_balance": 0,
        "owner_balance": 0,
        "error": error,
        "error_code": error_code,
    }
    if retry_after_seconds is not None:
        detail["retry_after_seconds"] = round(max(0.0, retry_after_seconds), 2)
    return detail


def _balance_rate_limit_error(mint_url: str, unit: str) -> BalanceDetail | None:
    backoff = _balance_rate_limits.get(mint_url)
    if backoff is None:
        return None
    remaining = backoff[0] - time.monotonic()
    if remaining <= 0:
        _balance_rate_limits.pop(mint_url, None)
        return None
    return _balance_error(
        mint_url,
        unit,
        backoff[1],
        error_code="rate_limited",
        retry_after_seconds=remaining,
    )


def invalidate_balance_cache() -> None:
    global _balance_cache, _balance_cache_generation
    _balance_cache = None
    # A scan already in flight may predate the wallet change; drop its result.
    _balance_cache_generation += 1


async def get_cached_balances(
    *, force_refresh: bool = False
) -> tuple[list[BalanceDetail], int, int, int]:
    """Return mint balances, sharing one scan across dashboard tabs and loops.

    Every scan sends ``/v1/checkstate`` for all proofs of every mint, so polling
    clients and background checks reuse a recent result. A forced refresh still
    reuses a scan younger than ``_BALANCE_FORCED_REFRESH_MIN_SECONDS``.
    """
    global _balance_cache
    async with _balance_cache_lock:
        cached = _balance_cache
        if cached is not None:
            age = time.monotonic() - cached[0]
            max_age = (
                _BALANCE_FORCED_REFRESH_MIN_SECONDS
                if force_refresh
                else _BALANCE_CACHE_SECONDS
            )
            if age < max_age:
                return cached[1]
        generation = _balance_cache_generation
        result = await fetch_all_balances()
        if generation == _balance_cache_generation:
            _balance_cache = (time.monotonic(), result)
        return result


async def fetch_all_balances(
    units: list[str] | None = None,
) -> tuple[list[BalanceDetail], int, int, int]:
    """Fetch balances for all trusted mints without holding DB connections during I/O."""
    async with passive_mint_reads():
        return await _fetch_all_balances(units)


async def _fetch_all_balances(
    units: list[str] | None,
) -> tuple[list[BalanceDetail], int, int, int]:
    mint_urls = _mints_to_inspect()

    mint_units: dict[str, list[str]] = {}
    discovery_errors: list[BalanceDetail] = []
    if units is not None:
        mint_units = {mint_url: units for mint_url in mint_urls}
    else:
        for mint_url in mint_urls:
            backoff = _balance_rate_limit_error(mint_url, settings.primary_mint_unit)
            if backoff is not None:
                discovery_errors.append(backoff)
                mint_units[mint_url] = []
                continue
            try:
                mint_units[mint_url] = await _get_supported_mint_units(mint_url)
            except Exception as error:
                connection_failure = is_mint_connection_error(error)
                rate_limited = is_mint_rate_limited(error)
                error_code = (
                    "rate_limited"
                    if rate_limited
                    else "unreachable"
                    if connection_failure
                    else "mint_error"
                )
                if connection_failure:
                    MintRateGuard.get(mint_url).apply_cooldown(
                        _BALANCE_FETCH_RETRY_SECONDS, reason="unreachable"
                    )
                retry_delay = max(
                    _BALANCE_FETCH_RETRY_SECONDS,
                    mint_cooldown_remaining(mint_url),
                )
                if rate_limited:
                    _balance_rate_limits[mint_url] = (
                        time.monotonic() + retry_delay,
                        str(error),
                    )
                discovery_errors.append(
                    _balance_error(
                        mint_url,
                        settings.primary_mint_unit,
                        str(error),
                        error_code=error_code,
                        retry_after_seconds=retry_delay,
                    )
                )
                mint_units[mint_url] = []
                if not connection_failure and not rate_limited:
                    logger.warning(
                        "Unable to discover mint units",
                        extra={
                            "mint_url": mint_url,
                            "error": str(error),
                            "error_type": type(error).__name__,
                        },
                    )

    # Read all liabilities in one short-lived transaction, then release the
    # connection before starting concurrent mint network requests.
    user_balances: dict[tuple[str, str], int] = {}
    liabilities_error: str | None = None
    query_units = list(
        dict.fromkeys(unit for mint_url in mint_urls for unit in mint_units[mint_url])
    )
    try:
        async with db.create_session() as session:
            user_balances = await db.balances_by_mint_and_unit(
                session, mint_urls, query_units
            )
    except Exception as error:
        logger.error("Error reading user balances", extra={"error": str(error)})
        liabilities_error = str(error)

    mint_check_limit = asyncio.Semaphore(settings.mint_operation_concurrency)

    async def fetch_balance(mint_url: str, unit: str) -> BalanceDetail:
        key = (mint_url, unit)
        lock = _balance_fetch_locks.setdefault(mint_url, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            failure = _balance_fetch_failures.get(key)
            if failure is not None and now < failure[0]:
                return _balance_error(
                    mint_url,
                    unit,
                    failure[1],
                    error_code=failure[2],
                    retry_after_seconds=failure[0] - now,
                )

            backoff = _balance_rate_limit_error(mint_url, unit)
            if backoff is not None:
                return backoff

            cooldown = mint_cooldown_remaining(mint_url)
            if cooldown > 0:
                error_code = mint_cooldown_reason(mint_url) or "cooldown"
                error = {
                    "rate_limited": "Mint is rate limited",
                    "unreachable": "Mint is unreachable",
                }.get(error_code, "Mint cooldown is active")
                _balance_fetch_failures[key] = (now + cooldown, error, error_code)
                return _balance_error(
                    mint_url,
                    unit,
                    error,
                    error_code=error_code,
                    retry_after_seconds=cooldown,
                )

            try:
                async with mint_check_limit:
                    wallet = await get_wallet(mint_url, unit, retry_on_rate_limit=False)
                    proofs = get_proofs_per_mint_and_unit(
                        wallet, mint_url, unit, not_reserved=True
                    )
                    proofs = await slow_filter_spend_proofs(proofs, wallet)
            except Exception as error:
                connection_failure = is_mint_connection_error(error)
                rate_limited = is_mint_rate_limited(error)
                error_code = (
                    "rate_limited"
                    if rate_limited
                    else "unreachable"
                    if connection_failure
                    else "mint_error"
                )
                if connection_failure:
                    MintRateGuard.get(mint_url).apply_cooldown(
                        _BALANCE_FETCH_RETRY_SECONDS, reason=error_code
                    )
                retry_delay = max(
                    _BALANCE_FETCH_RETRY_SECONDS,
                    mint_cooldown_remaining(mint_url),
                )
                if rate_limited:
                    # Back off only this dashboard read for the whole mint;
                    # the shared cooldown would also stall payments.
                    _balance_rate_limits[mint_url] = (
                        time.monotonic() + retry_delay,
                        str(error),
                    )
                _balance_fetch_failures[key] = (
                    time.monotonic() + retry_delay,
                    str(error),
                    error_code,
                )
                logger.warning(
                    "Unable to refresh mint balance",
                    extra={
                        "mint_url": mint_url,
                        "unit": unit,
                        "error": str(error),
                        "connection_failure": connection_failure,
                        "rate_limited": rate_limited,
                        "mint_cooldown_applied": connection_failure,
                        "retry_seconds": round(retry_delay, 2),
                    },
                )
                return _balance_error(
                    mint_url,
                    unit,
                    str(error),
                    error_code=error_code,
                    retry_after_seconds=retry_delay,
                )

            _balance_fetch_failures.pop(key, None)
            user_balance = user_balances.get((mint_url, unit), 0)
            if unit == "sat":
                user_balance = _msats_to_sats_ceil(user_balance)
            proofs_balance = sum(proof.amount for proof in proofs)
            return {
                "mint_url": mint_url,
                "unit": unit,
                "wallet_balance": proofs_balance,
                "user_balance": user_balance,
                "owner_balance": proofs_balance - user_balance,
            }

    tasks = [
        fetch_balance(mint_url, unit)
        for mint_url in mint_urls
        for unit in mint_units[mint_url]
    ]
    balance_details = discovery_errors + list(await asyncio.gather(*tasks))

    total_wallet_balance_sats = 0
    total_user_balance_sats = 0
    for detail in balance_details:
        if detail.get("error"):
            continue
        unit = detail["unit"]
        total_wallet_balance_sats += (
            detail["wallet_balance"]
            if unit == "sat"
            else _msats_to_sats(detail["wallet_balance"])
        )
        if liabilities_error is None:
            total_user_balance_sats += (
                detail["user_balance"]
                if unit == "sat"
                else _msats_to_sats_ceil(detail["user_balance"])
            )

    if liabilities_error is None:
        owner_balance = total_wallet_balance_sats - total_user_balance_sats
    else:
        owner_balance = 0
        for detail in balance_details:
            detail["user_balance"] = 0
            detail["owner_balance"] = 0
            detail.setdefault("error", liabilities_error)

    return (
        balance_details,
        total_wallet_balance_sats,
        total_user_balance_sats,
        owner_balance,
    )


PAYOUT_HISTORY_STALE_SECONDS = 600


async def _record_payout_history(
    *,
    quote_id: str,
    bolt11: str,
    amount_sats: int,
    mint_url: str,
    destination: str,
) -> None:
    """Best-effort history insert; a history failure must never block a payout."""
    try:
        async with db.create_session() as session:
            await db.record_lightning_payout(
                session,
                quote_id=quote_id,
                bolt11=bolt11,
                amount_sats=amount_sats,
                mint_url=mint_url,
                destination=destination,
            )
    except Exception as e:
        logger.error(
            "Failed to record Lightning payout history",
            extra={
                "error": str(e),
                "error_type": type(e).__name__,
                "quote_id": quote_id,
                "mint_url": mint_url,
            },
        )


async def _reconcile_stale_payout_history(mint_url: str, unit: str) -> None:
    """Resolve payout rows left pending by a crash or an ambiguous melt.

    Runs under ``wallet_operation_guard``. Only writes what the mint asserts
    (paid/unpaid); quotes still pending or unreachable are left for later.
    """
    try:
        cutoff = int(time.time()) - PAYOUT_HISTORY_STALE_SECONDS
        async with db.create_session() as session:
            stale = await db.list_unsettled_lightning_payouts(
                session, mint_url, created_before=cutoff
            )
        for payout in stale:
            quote_state = await _check_bolt11_payment_status_locked(
                mint_url, unit, payout.payment_hash
            )
            if quote_state == "paid":
                await _settle_payout_history(payout.payment_hash, status="paid")
            elif quote_state == "unpaid":
                await _settle_payout_history(payout.payment_hash, status="failed")
            else:
                continue
            logger.info(
                "Reconciled stale Lightning payout history",
                extra={
                    "quote_id": payout.payment_hash,
                    "mint_url": mint_url,
                    "quote_state": quote_state,
                },
            )
    except Exception as e:
        logger.error(
            "Failed to reconcile Lightning payout history",
            extra={
                "error": str(e),
                "error_type": type(e).__name__,
                "mint_url": mint_url,
            },
        )


async def _settle_payout_history(
    quote_id: str, *, status: str, amount_sats: int | None = None
) -> None:
    """Best-effort history update after the external payment outcome is known."""
    try:
        async with db.create_session() as session:
            await db.settle_lightning_payout(
                session, quote_id, status=status, amount_sats=amount_sats
            )
    except Exception as e:
        logger.error(
            "Failed to update Lightning payout history",
            extra={
                "error": str(e),
                "error_type": type(e).__name__,
                "quote_id": quote_id,
                "status": status,
            },
        )


def _one_melt_amount(proofs: list[Proof]) -> int:
    """The most one melt can carry: a mint takes a limited number of coins.

    A payout asks for no more and sends the rest next time. Asking for more
    needs a second invoice, which some servers refuse.
    """
    largest = sorted((proof.amount for proof in proofs), reverse=True)
    return sum(largest[: cashu_settings.mint_max_request_length])


async def _payout_mint_and_unit(mint_url: str, unit: str) -> bool:
    """Send only conservatively proven owner funds for one wallet.

    Returns True when the LNURL server rate limited the invoice request, so
    the caller can rerun the payout once it has released the wallet lock.
    """
    try:
        # Runs under wallet_operation_guard; a cached wallet may carry a proof
        # snapshot up to 30s stale from another process's reservation, so the
        # cross-process lock is only safe with fresh local proofs, not a
        # forced network refresh of every keyset.
        wallet = await get_wallet(mint_url, unit, force_reload_proofs=True)
        proofs = get_proofs_per_mint_and_unit(wallet, mint_url, unit, not_reserved=True)
        min_amount = (
            settings.min_payout_sat
            if unit == "sat"
            else _sats_to_msats(settings.min_payout_sat)
        )
        if sum(proof.amount for proof in proofs) <= min_amount:
            return False
        proofs = await slow_filter_spend_proofs(proofs, wallet)
        await asyncio.sleep(5)
    except Exception as e:
        logger.error(
            f"Error sending payout: {type(e).__name__}",
            extra={"error": str(e), "mint_url": mint_url, "unit": unit},
        )
        return False

    # Read liabilities and the other wallets' proofs after this wallet's proofs
    # snapshot and settle delay, while the wallet operation guard excludes
    # concurrent proof mutation and crediting.
    try:
        available_balance = await _owner_balance_for_mint_and_unit(
            mint_url,
            unit,
            sum(proof.amount for proof in proofs),
            reserve_routstr_fee=True,
        )
    except Exception as e:
        logger.error(
            f"Error in periodic payout cycle: {type(e).__name__}",
            extra={"error": str(e), "mint_url": mint_url, "unit": unit},
        )
        return False

    try:
        max_amount = (
            settings.max_payout_sat
            if unit == "sat"
            else _sats_to_msats(settings.max_payout_sat)
        )
        if available_balance > min_amount:
            payout_amount = min(available_balance, max_amount, _one_melt_amount(proofs))
            payout_quote_id: str | None = None

            async def record_payout(
                quote_id: str, bolt11: str, _sent: int, _cost: int
            ) -> None:
                nonlocal payout_quote_id
                payout_quote_id = quote_id
                await _record_payout_history(
                    quote_id=quote_id,
                    bolt11=bolt11,
                    amount_sats=(
                        payout_amount
                        if unit == "sat"
                        else _msats_to_sats(payout_amount)
                    ),
                    mint_url=mint_url,
                    destination=settings.receive_ln_address,
                )

            try:
                amount_received = await raw_send_to_lnurl(
                    wallet,
                    proofs,
                    settings.receive_ln_address,
                    unit,
                    amount=payout_amount,
                    on_melt_quote=record_payout,
                    scale_fee_reserve=True,
                )
            except Exception as e:
                if payout_quote_id is not None:
                    await _settle_payout_history(
                        payout_quote_id,
                        status=(
                            "failed"
                            if isinstance(e, MeltUnpaidError)
                            else "reconciliation_required"
                        ),
                    )
                raise
            if payout_quote_id is not None:
                await _settle_payout_history(
                    payout_quote_id,
                    status="paid",
                    amount_sats=_msats_to_sats(amount_received),
                )
            logger.info(
                "Payout sent successfully",
                extra={
                    "mint_url": mint_url,
                    "unit": unit,
                    "balance": available_balance,
                    "amount": payout_amount,
                    "amount_received": amount_received,
                },
            )
    except InvoiceRateLimitedError:
        logger.warning(
            "Payout invoice request was rate limited; the payout will be retried",
            extra={"mint_url": mint_url, "unit": unit},
        )
        return True
    except Exception as e:
        logger.error(
            f"Error sending payout: {type(e).__name__}",
            extra={"error": str(e), "mint_url": mint_url, "unit": unit},
        )
    return False


async def _payout_units(mint_url: str) -> list[str]:
    """Only sat and msat are payable: raw_send_to_lnurl rejects other units."""
    try:
        units = await _get_supported_mint_units(mint_url)
    except Exception as e:
        logger.warning(
            "Unable to discover payout units, falling back to primary unit",
            extra={
                "mint_url": mint_url,
                "error": str(e),
                "error_type": type(e).__name__,
            },
        )
        units = [settings.primary_mint_unit]
    return [unit for unit in units if unit in ("sat", "msat")]


async def periodic_payout() -> None:
    while True:
        await asyncio.sleep(settings.payout_interval_seconds)
        try:
            if not settings.receive_ln_address:
                continue

            for mint_url in _mints_to_inspect():
                for unit in await _payout_units(mint_url):
                    # A rate-limited payout is rerun once per cycle: it has
                    # already learned the fee reserve, so the rerun sizes its
                    # invoice in a single request.
                    for _ in range(2):
                        # Outside the lock: paid requests must not wait on an
                        # LNURL rate limit.
                        await wait_for_invoice_request_spacing(
                            settings.receive_ln_address
                        )
                        # Proof mutation, liability observation, and sending are
                        # one cross-process critical section. Credits take the
                        # same lock.
                        async with wallet_operation_guard():
                            await _reconcile_stale_payout_history(mint_url, unit)
                            rate_limited = await _payout_mint_and_unit(mint_url, unit)
                        if not rate_limited:
                            break
        except Exception as e:
            logger.error(
                f"Error in periodic payout cycle: {type(e).__name__}",
                extra={"error": str(e)},
            )


async def _set_refund_sweep_state(
    refund_id: str,
    *,
    predicates: tuple[typing.Any, ...] = (),
    **values: object,
) -> int:
    async with db.create_session() as session:
        result = await session.exec(  # type: ignore[call-overload]
            update(db.CashuTransaction)
            .where(col(db.CashuTransaction.id) == refund_id, *predicates)
            .values(**values)
        )
        await session.commit()
        return int(result.rowcount or 0)


async def _refund_sweep_once(cutoff: int) -> None:
    claim_cutoff = int(time.time()) - settings.refund_sweep_claim_timeout_seconds
    claim_available = col(db.CashuTransaction.sweep_started_at).is_(None) | (
        col(db.CashuTransaction.sweep_started_at) < claim_cutoff
    )
    async with db.create_session() as session:
        stmt = select(db.CashuTransaction).where(
            db.CashuTransaction.type == "out",
            db.CashuTransaction.collected == False,  # noqa: E712
            db.CashuTransaction.swept == False,  # noqa: E712
            # PPQ rows describe a Lightning spend or claim lock, not a
            # refundable Cashu token. Preserve legacy rows without a source.
            col(db.CashuTransaction.source).is_(None)
            | col(db.CashuTransaction.source).notin_(
                ["ppq_auto_topup", "ppq_auto_topup_claim"]
            ),
            db.CashuTransaction.created_at < cutoff,
            claim_available,
        )
        results = await session.exec(stmt)
        refunds = results.all()

    for refund in refunds:
        if refund.mint_url and resolve_trusted_source_mint(refund.mint_url) is None:
            continue
        reclaimed_stale_claim = refund.sweep_started_at is not None
        claim_started_at = int(time.time())
        claimed = await _set_refund_sweep_state(
            refund.id,
            predicates=(
                col(db.CashuTransaction.swept) == False,  # noqa: E712
                col(db.CashuTransaction.collected) == False,  # noqa: E712
                claim_available,
            ),
            sweep_started_at=claim_started_at,
        )
        if claimed != 1:
            continue

        claim_owned = col(db.CashuTransaction.sweep_started_at) == claim_started_at
        redeemed = False
        try:
            async with wallet_operation_guard():
                await recieve_token(refund.token)
            redeemed = True
            finalized = await _set_refund_sweep_state(
                refund.id,
                predicates=(claim_owned,),
                swept=True,
                sweep_started_at=None,
            )
            if finalized == 1:
                logger.info(
                    "Swept uncollected refund",
                    extra={
                        "id": refund.id,
                        "amount": refund.amount,
                        "unit": refund.unit,
                    },
                )
            else:
                logger.critical(
                    "Refund token swept after claim ownership changed; manual reconciliation required",
                    extra={"id": refund.id},
                )
        except BaseException as e:
            if redeemed or isinstance(e, TokenConsumedError):
                # The token was spent, or the redemption outcome is known to be
                # post-spend. Retain the claim so a stale retry classifies
                # "already spent" as swept, never as a client collection.
                logger.critical(
                    "Refund token spent but sweep checkpoint was not completed; manual reconciliation required",
                    extra={"id": refund.id},
                    exc_info=isinstance(e, Exception),
                )
                if not isinstance(e, Exception):
                    raise
                continue

            error_msg = str(e).lower()
            if isinstance(e, Exception) and "already spent" in error_msg:
                if reclaimed_stale_claim:
                    # A prior worker may have redeemed the token and crashed
                    # before finalizing. Treat the ambiguous stale claim as a
                    # completed sweep rather than misreporting client collection.
                    updated = await _set_refund_sweep_state(
                        refund.id,
                        predicates=(claim_owned,),
                        swept=True,
                        sweep_started_at=None,
                    )
                else:
                    updated = await _set_refund_sweep_state(
                        refund.id,
                        predicates=(claim_owned,),
                        collected=True,
                        swept=False,
                        sweep_started_at=None,
                    )
                if updated == 1:
                    logger.info(
                        "Refund token was already spent",
                        extra={
                            "id": refund.id,
                            "reclaimed_stale_claim": reclaimed_stale_claim,
                        },
                    )
                else:
                    logger.warning(
                        "Refund claim ownership changed before spent-token checkpoint",
                        extra={"id": refund.id},
                    )
            else:
                # Once redemption starts, an exception cannot prove the token
                # was not spent (for example, a melt may land before the
                # response is lost). Retain the claim so a stale retry treats
                # an "already spent" result as a completed sweep.
                logger.critical(
                    "Refund token redemption outcome is unknown; retaining sweep claim for reconciliation",
                    extra={"id": refund.id, "error": str(e)},
                    exc_info=isinstance(e, Exception),
                )
                if not isinstance(e, Exception):
                    raise


async def refund_sweep_once() -> None:
    """Sweep eligible uncollected refund tokens once."""
    cutoff = int(time.time()) - settings.refund_sweep_ttl_seconds
    await _refund_sweep_once(cutoff)


async def periodic_refund_sweep() -> None:
    while True:
        try:
            if _WALLET_OPERATION_LOCK.parent.exists():
                await reconcile_admin_withdrawals()
        except Exception:
            logger.exception("Could not reconcile pending admin withdrawals")
        await asyncio.sleep(60 * 60)  # every hour
        try:
            await refund_sweep_once()
        except Exception as e:
            logger.error(
                "Error in periodic refund sweep",
                extra={"error": str(e), "error_type": type(e).__name__},
            )


class _RoutstrFeePayoutAlreadyClaimed(Exception):
    """Another worker claimed the fee balance before melt dispatch."""


async def periodic_routstr_fee_payout() -> None:
    from .auth import (
        ROUTSTR_FEE_DEFAULT_PAYOUT,
        ROUTSTR_FEE_PAYOUT_INTERVAL_SECONDS,
        ROUTSTR_LN_ADDRESS,
    )

    if not ROUTSTR_LN_ADDRESS:
        logger.info("ROUTSTR_LN_ADDRESS not set, skipping fee payout")
        return
    while True:
        await asyncio.sleep(ROUTSTR_FEE_PAYOUT_INTERVAL_SECONDS)
        try:
            async with db.create_session() as session:
                fee = await db.get_routstr_fee(session)
                payout_in_progress_msats = fee.payout_in_progress_msats
                accumulated_sats = _msats_to_sats(fee.accumulated_msats)

            if payout_in_progress_msats:
                # Dispatch holds the same guard from before checkpoint creation
                # through melt completion. Re-read after taking it so a second
                # worker cannot reconcile the quote between checkpoint and melt.
                async with wallet_operation_guard():
                    async with db.create_session() as session:
                        fee = await db.get_routstr_fee(session)
                        payout_in_progress_msats = fee.payout_in_progress_msats
                        payout_started_at = fee.payout_started_at
                        payout_quote_id = getattr(fee, "payout_quote_id", None)
                        payout_mint_url = getattr(fee, "payout_mint_url", None)
                        payout_unit = getattr(fee, "payout_unit", None)

                    if not payout_in_progress_msats:
                        continue
                    if not (payout_quote_id and payout_mint_url and payout_unit):
                        logger.critical(
                            "Routstr fee payout lacks reconciliation metadata",
                            extra={
                                "payout_in_progress_msats": payout_in_progress_msats,
                                "payout_started_at": payout_started_at,
                            },
                        )
                        continue

                    quote_state = await _check_bolt11_payment_status_locked(
                        payout_mint_url, payout_unit, payout_quote_id
                    )
                    if quote_state == "paid":
                        async with db.create_session() as session:
                            completed = await db.complete_routstr_fee_payout(
                                session,
                                payout_in_progress_msats,
                                payout_quote_id,
                                payout_mint_url,
                                payout_unit,
                            )
                        if completed:
                            await _settle_payout_history(payout_quote_id, status="paid")
                            logger.info(
                                "Routstr fee payout reconciled as paid",
                                extra={"payout_quote_id": payout_quote_id},
                            )
                    elif quote_state == "unpaid":
                        async with db.create_session() as session:
                            restored = await db.restore_routstr_fee_payout(
                                session,
                                payout_in_progress_msats,
                                payout_quote_id,
                                payout_mint_url,
                                payout_unit,
                            )
                        if restored:
                            await _settle_payout_history(
                                payout_quote_id, status="failed"
                            )
                            logger.warning(
                                "Routstr fee payout reconciled as unpaid and restored for retry",
                                extra={"payout_quote_id": payout_quote_id},
                            )
                    else:
                        logger.warning(
                            "Routstr fee payout is still awaiting reconciliation",
                            extra={
                                "payout_quote_id": payout_quote_id,
                                "quote_state": quote_state,
                            },
                        )
                continue

            if accumulated_sats < ROUTSTR_FEE_DEFAULT_PAYOUT:
                continue

            # Outside the lock: paid requests must not wait on an LNURL limit.
            await wait_for_invoice_request_spacing(ROUTSTR_LN_ADDRESS)
            # Serialize proof refresh, quote creation, checkpointing, sending,
            # and finalization with every other wallet mutation across workers.
            async with wallet_operation_guard():
                wallet = await get_wallet(
                    settings.primary_mint, "sat", force_reload=True
                )
                proofs = get_proofs_per_mint_and_unit(
                    wallet, settings.primary_mint, "sat", not_reserved=True
                )
                proofs = await slow_filter_spend_proofs(proofs, wallet)
                proofs_balance = sum(proof.amount for proof in proofs)
                # The platform fee is a claim on owner funds only. Cap the run
                # at the same conservative owner surplus the operator payout
                # path uses (_payout_mint_and_unit), so paying the dev cut can
                # never melt proofs that back user balances and drive a mint's
                # owner balance negative. Whatever is left stays accrued and is
                # retried once the surplus covers it. The operator payout
                # reserves the fee owed out of that surplus; this run spends
                # the reservation, so it does not subtract it.
                owner_surplus_sats = await _owner_balance_for_mint_and_unit(
                    settings.primary_mint, "sat", proofs_balance
                )
                payout_sats = min(accumulated_sats, owner_surplus_sats)
                if payout_sats < ROUTSTR_FEE_DEFAULT_PAYOUT:
                    logger.info(
                        "Routstr fee payout held: owner surplus below payout floor",
                        extra={
                            "accumulated_sats": accumulated_sats,
                            "owner_surplus_sats": owner_surplus_sats,
                        },
                    )
                    continue
                payout_sats = min(payout_sats, _one_melt_amount(proofs))
                paid_msats = 0
                attempt_quote_id: str | None = None

                async def checkpoint_quote(
                    quote_id: str, bolt11: str, sent_sats: int, cost_sats: int
                ) -> None:
                    nonlocal attempt_quote_id, paid_msats
                    # Book what this melt costs, its fees included. What it
                    # does not carry stays accrued for a later run.
                    paid_msats = _sats_to_msats(cost_sats)
                    async with db.create_session() as session:
                        checkpointed = await db.reset_routstr_fee(
                            session,
                            paid_msats,
                            quote_id,
                            settings.primary_mint,
                            "sat",
                        )
                    if not checkpointed:
                        raise _RoutstrFeePayoutAlreadyClaimed
                    attempt_quote_id = quote_id
                    await _record_payout_history(
                        quote_id=quote_id,
                        bolt11=bolt11,
                        amount_sats=sent_sats,
                        mint_url=settings.primary_mint,
                        destination=ROUTSTR_LN_ADDRESS,
                    )

                try:
                    amount_received = await raw_send_to_lnurl(
                        wallet,
                        proofs,
                        ROUTSTR_LN_ADDRESS,
                        "sat",
                        amount=payout_sats,
                        on_melt_quote=checkpoint_quote,
                        scale_fee_reserve=True,
                    )
                except _RoutstrFeePayoutAlreadyClaimed:
                    logger.warning("Routstr fee payout was already claimed")
                    continue
                except InvoiceRateLimitedError:
                    logger.warning(
                        "Routstr fee payout invoice request was rate limited; "
                        "it will be retried next cycle",
                        extra={"payout_msats": _sats_to_msats(payout_sats)},
                    )
                    continue
                except BaseException as e:
                    if attempt_quote_id is None:
                        logger.error(
                            "Routstr fee payout failed before melt dispatch",
                            extra={"payout_msats": _sats_to_msats(payout_sats)},
                            exc_info=isinstance(e, Exception),
                        )
                    else:
                        logger.critical(
                            "Routstr fee payout outcome is unknown; awaiting quote reconciliation",
                            extra={"payout_in_progress_msats": paid_msats},
                            exc_info=isinstance(e, Exception),
                        )
                        await _settle_payout_history(
                            attempt_quote_id, status="reconciliation_required"
                        )
                    if not isinstance(e, Exception):
                        raise
                    continue

                assert attempt_quote_id is not None
                try:
                    async with db.create_session() as session:
                        payout_completed = await db.complete_routstr_fee_payout(
                            session,
                            paid_msats,
                            attempt_quote_id,
                            settings.primary_mint,
                            "sat",
                        )
                except BaseException as e:
                    logger.critical(
                        "Routstr fee payout sent but checkpoint was not completed; awaiting quote reconciliation",
                        extra={"payout_in_progress_msats": paid_msats},
                        exc_info=isinstance(e, Exception),
                    )
                    await _settle_payout_history(
                        attempt_quote_id, status="reconciliation_required"
                    )
                    if not isinstance(e, Exception):
                        raise
                    continue
                if not payout_completed:
                    logger.critical(
                        "Routstr fee payout sent but checkpoint was not completed; awaiting quote reconciliation",
                        extra={"payout_in_progress_msats": paid_msats},
                    )
                    await _settle_payout_history(
                        attempt_quote_id, status="reconciliation_required"
                    )
                    continue

                await _settle_payout_history(
                    attempt_quote_id,
                    status="paid",
                    amount_sats=_msats_to_sats(amount_received),
                )

                logger.info(
                    "Routstr fee payout sent",
                    extra={
                        "accumulated_sats": accumulated_sats,
                        "payout_sats": payout_sats,
                        "paid_msats": paid_msats,
                        "owner_surplus_sats": owner_surplus_sats,
                        "amount_received": amount_received,
                    },
                )
        except Exception as e:
            logger.error(
                f"Error in Routstr fee payout: {type(e).__name__}",
                extra={"error": str(e)},
            )


def _quote_callback(
    notify: Callable[[str, str], Awaitable[None]], mint: str
) -> Callable[[str, str, int, int], Awaitable[None]]:
    async def callback(quote_id: str, _bolt11: str, _sent: int, _cost: int) -> None:
        await notify(quote_id, mint)

    return callback


async def send_to_lnurl(
    amount: int,
    unit: str,
    mint: str,
    address: str,
    *,
    on_melt_quote: Callable[[str, str], Awaitable[None]] | None = None,
) -> int:
    """``on_melt_quote`` gets the quote id and the mint that issued it, since
    fallback may pick a different mint than requested."""
    async with wallet_operation_guard():
        mint = await find_trusted_mint_with_funds(amount, unit, mint, force_reload=True)
        wallet = await get_wallet(mint, unit)
        available = get_proofs_per_mint_and_unit(wallet, mint, unit, not_reserved=True)

    @asynccontextmanager
    async def lock_proofs() -> AsyncGenerator[list[Proof], None]:
        async with wallet_operation_guard():
            await get_wallet(mint, unit, force_reload_proofs=True)
            left = get_proofs_per_mint_and_unit(wallet, mint, unit, not_reserved=True)
            # With less than the amount the user would be paid less.
            if _one_melt_amount(left) < amount:
                raise NoSpendableMint(f"{mint} no longer has {amount} {unit}")
            yield left

    async with fail_fast_mint_operations():
        # Hand over unreserved proofs: raw_send_to_lnurl reserves only once the
        # destination, the invoice amount and the melt quote have all been
        # accepted, so a rejected refund cannot strand locked proofs.
        return await raw_send_to_lnurl(
            wallet,
            available,
            address,
            unit,
            amount=amount,
            on_melt_quote=(
                None if on_melt_quote is None else _quote_callback(on_melt_quote, mint)
            ),
            lock_proofs=lock_proofs,
        )


# class Payment:
#     """
#     Stores all cashu payment related data
#     """

#     def __init__(self, token: str) -> None:
#         self.initial_token = token
#         amount, unit, mint_url = self.parse_token(token)
#         self.amount = amount
#         self.unit = unit
#         self.mint_url = mint_url

#         self.claimed_proofs = redeem_to_proofs(token)

#     def parse_token(self, token: str) -> tuple[int, CurrencyUnit, str]:
#         raise NotImplementedError

#     def refund_full(self) -> None:
#         raise NotImplementedError

#     def refund_partial(self, amount: int) -> None:
#         raise NotImplementedError
