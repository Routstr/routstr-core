import asyncio
import hashlib
import math
import time
import uuid
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Optional

from fastapi import HTTPException
from sqlalchemy import case, inspect
from sqlmodel import col, select, update

from .core import get_logger
from .core.db import (
    ApiKey,
    AsyncSession,
    ReservationRelease,
    accumulate_routstr_fee,
    create_session,
)
from .core.errors import build_payment_required_error
from .core.settings import settings
from .core.terminal_outcomes import (
    TerminalOutcomeContext,
    mark_terminal_outcome_unknown,
    record_terminal_outcome,
)
from .payment.cost_calculation import (
    CostData,
    CostDataError,
    MaxCostData,
    calculate_cost,
    unpriced_cost,
)
from .payment.usage import UsageFieldPresence, usage_field_presence
from .redemption_cache import (
    TERMINAL_REDEMPTION_CODES,
    CachedRedemptionFailure,
    redemption_negative_cache,
)
from .wallet import (
    SWAP_BUSY_RETRY_AFTER_SECONDS,
    classify_redemption_error,
    credit_balance,
    deserialize_token_from_string,
    resolve_trusted_source_mint,
    wallet_operation_guard,
)

if TYPE_CHECKING:
    from .payment.models import Model

logger = get_logger(__name__)
payments_logger = get_logger("routstr.payments")

# Routstr platform fee constants
ROUTSTR_FEE_PERCENT: float = 2.1
ROUTSTR_LN_ADDRESS: str = "routstr-fees@rizful.com"
ROUTSTR_FEE_PAYOUT_INTERVAL_SECONDS: int = 900
# Minimum accrued fee (in sats) before the payout loop sends anything. This is a
# floor, not a fixed amount: once reached, the whole accumulated balance is paid.
ROUTSTR_FEE_DEFAULT_PAYOUT: int = 500


def _format_msat_amount(amount: int) -> str:
    sats = f"{amount / 1000:.3f}".rstrip("0").rstrip(".")
    return f"{sats} sats ({amount} msats)"


def _model_balance_error(
    required: int, available: int, *, reserved_msats: int = 0
) -> dict:
    """Compatibility wrapper for callers without request pricing context."""
    return build_payment_required_error(
        code="insufficient_balance",
        message=(
            f"Insufficient balance: {_format_msat_amount(required)} required "
            f"for this model; {_format_msat_amount(available)} available."
        ),
        required_msats=required,
        balance_msats=available + reserved_msats,
        reserved_msats=reserved_msats,
    )


@dataclass(frozen=True)
class ReservationSnapshot:
    release_id: str
    key_hash: str
    billing_key_hash: str
    reserved_msats: int


_current_reservation: ContextVar[ReservationSnapshot | None] = ContextVar(
    "current_billing_reservation", default=None
)


def _clear_current_reservation(snapshot: ReservationSnapshot) -> None:
    current = _current_reservation.get()
    if current is not None and current.release_id == snapshot.release_id:
        _current_reservation.set(None)


# TODO: implement prepaid api key (not like it was before)
# PREPAID_API_KEY = os.environ.get("PREPAID_API_KEY", None)
# PREPAID_BALANCE = int(os.environ.get("PREPAID_BALANCE", "0")) * 1000  # Convert to msats


def redemption_error_to_http_exception(error: Exception) -> HTTPException:
    """Map a Cashu token redemption failure to a sanitized client-facing error.

    Thin wrapper over the shared :func:`classify_redemption_error` so the bearer
    path stays identical to the X-Cashu and top-up paths.
    """
    classified = classify_redemption_error(error)
    if classified is None:
        return HTTPException(
            status_code=500,
            detail={
                "error": {
                    "message": "Internal error during token redemption",
                    "type": "api_error",
                    "code": "internal_error",
                }
            },
        )
    error_type, status_code, message, error_code = classified
    return HTTPException(
        status_code=status_code,
        detail={
            "error": {
                "message": message,
                "type": error_type,
                "code": error_code,
            }
        },
        headers=(
            {"Retry-After": str(SWAP_BUSY_RETRY_AFTER_SECONDS)}
            if error_code == "cashu_swap_busy"
            else None
        ),
    )


def _cached_failure_to_http_exception(
    failure: CachedRedemptionFailure,
) -> HTTPException:
    """Rebuild the exact error envelope the original mint-backed failure produced."""
    return HTTPException(
        status_code=failure.status_code,
        detail={
            "error": {
                "message": failure.message,
                "type": failure.error_type,
                "code": failure.code,
            }
        },
    )


def _maybe_cache_terminal_redemption_failure(hashed_key: str, error: Exception) -> None:
    """Record a redemption failure in the negative cache if it can never succeed.

    Transient classifications (mint unreachable, rate-limited) are never
    cached — only codes in TERMINAL_REDEMPTION_CODES, which are permanent
    properties of the token itself.
    """
    classified = classify_redemption_error(error)
    if classified is None:
        return
    error_type, status_code, message, code = classified
    if code not in TERMINAL_REDEMPTION_CODES:
        return
    redemption_negative_cache.put(
        hashed_key,
        CachedRedemptionFailure(
            status_code=status_code,
            error_type=error_type,
            message=message,
            code=code,
        ),
    )
    logger.info(
        "Cached terminal redemption failure; further attempts rejected locally",
        extra={"key_hash": hashed_key[:8] + "...", "code": code},
    )


def _validate_existing_cashu_key(
    existing_key: ApiKey,
    refund_address: Optional[str],
    key_expiry_time: Optional[int],
    min_cost: int,
) -> ApiKey:
    logger.info(
        "Existing Cashu token found",
        extra={
            "key_hash": existing_key.hashed_key[:8] + "...",
            "balance": existing_key.balance,
            "total_requests": existing_key.total_requests,
        },
    )

    if key_expiry_time is not None:
        existing_key.key_expiry_time = key_expiry_time
        logger.debug(
            "Updated key expiry time for existing Cashu key",
            extra={
                "key_hash": existing_key.hashed_key[:8] + "...",
                "expiry_time": key_expiry_time,
            },
        )

    if refund_address is not None:
        existing_key.refund_address = refund_address
        logger.debug(
            "Updated refund address for existing Cashu key",
            extra={
                "key_hash": existing_key.hashed_key[:8] + "...",
                "refund_address_preview": refund_address[:20] + "..."
                if len(refund_address) > 20
                else refund_address,
            },
        )

    # Early check: Billing balance check
    if min_cost > 0 and existing_key.total_balance < min_cost:
        raise HTTPException(
            status_code=402,
            detail=_model_balance_error(
                min_cost,
                existing_key.total_balance,
                reserved_msats=existing_key.reserved_balance,
            ),
        )

    return existing_key


def _decode_cashu_token(bearer_key: str) -> Any:
    try:
        return deserialize_token_from_string(bearer_key)
    except Exception as decode_error:
        # A malformed token is a bad token (400 invalid_cashu_token via the
        # shared taxonomy), not an auth failure (401) — otherwise it would
        # fall through to the generic "Invalid API key" handler.
        raise redemption_error_to_http_exception(
            ValueError(f"Invalid Cashu token: could not decode token ({decode_error})")
        ) from decode_error


async def validate_bearer_key(
    bearer_key: str,
    session: AsyncSession,
    refund_address: Optional[str] = None,
    key_expiry_time: Optional[int] = None,
    min_cost: int = 0,
    wallet_lock_timeout_s: Optional[float] = None,
) -> ApiKey:
    """``wallet_lock_timeout_s`` bounds the wait for the wallet lock before a
    first-use Cashu token is redeemed (``wallet.WalletBusyError`` past it);
    ``None`` waits as long as it takes."""
    if bearer_key.startswith("cashu"):
        hashed_key = hashlib.sha256(bearer_key.encode()).hexdigest()
        with session.no_autoflush:
            existing_key = await session.get(ApiKey, hashed_key)
        if existing_key is not None:
            return _validate_existing_cashu_key(
                existing_key, refund_address, key_expiry_time, min_cost
            )
        if cached_failure := redemption_negative_cache.get(hashed_key):
            raise _cached_failure_to_http_exception(cached_failure)

        # Finish the lookup transaction before waiting for the wallet lock;
        # concurrent creation must not hold SQLite writes while waiting to
        # mutate proofs. The locked path re-checks existence before redeeming.
        await session.commit()
        # Decoding touches no proofs: a token that does not decode is refused
        # here, with the error the locked path would give, without queueing
        # for the lock.
        _decode_cashu_token(bearer_key)
        guard = (
            wallet_operation_guard()
            if wallet_lock_timeout_s is None
            else wallet_operation_guard(acquire_timeout_s=wallet_lock_timeout_s)
        )
        async with guard:
            return await _validate_bearer_key_locked(
                bearer_key,
                session,
                refund_address,
                key_expiry_time,
                min_cost,
            )
    return await _validate_bearer_key_locked(
        bearer_key, session, refund_address, key_expiry_time, min_cost
    )


async def _validate_bearer_key_locked(
    bearer_key: str,
    session: AsyncSession,
    refund_address: Optional[str] = None,
    key_expiry_time: Optional[int] = None,
    min_cost: int = 0,
) -> ApiKey:
    """
    Validates the provided API key using SQLModel.
    If it's a cashu key, it redeems it and stores its hash and balance.
    Otherwise checks if the hash of the key exists.
    Checks the key's available balance against min_cost when required.
    """
    logger.debug(
        "Starting bearer key validation",
        extra={
            "key_preview": bearer_key[:20] + "..."
            if len(bearer_key) > 20
            else bearer_key,
            "has_refund_address": bool(refund_address),
            "has_expiry_time": bool(key_expiry_time),
            "min_cost": min_cost,
        },
    )

    if not bearer_key:
        logger.error("Empty bearer key provided")
        raise HTTPException(
            status_code=401,
            detail={
                "error": {
                    "message": "API key or Cashu token required",
                    "type": "invalid_request_error",
                    "code": "missing_api_key",
                }
            },
        )

    if bearer_key.startswith("sk-"):
        logger.debug(
            "Processing sk- prefixed API key",
            extra={"key_preview": bearer_key[:10] + "..."},
        )

        if existing_key := await session.get(ApiKey, bearer_key[3:]):
            logger.info(
                "Existing sk- API key found",
                extra={
                    "key_hash": existing_key.hashed_key[:8] + "...",
                    "balance": existing_key.balance,
                    "total_requests": existing_key.total_requests,
                },
            )

            if key_expiry_time is not None:
                existing_key.key_expiry_time = key_expiry_time
                logger.debug(
                    "Updated key expiry time",
                    extra={
                        "key_hash": existing_key.hashed_key[:8] + "...",
                        "expiry_time": key_expiry_time,
                    },
                )

            if refund_address is not None:
                existing_key.refund_address = refund_address
                logger.debug(
                    "Updated refund address",
                    extra={
                        "key_hash": existing_key.hashed_key[:8] + "...",
                        "refund_address_preview": refund_address[:20] + "..."
                        if len(refund_address) > 20
                        else refund_address,
                    },
                )

            # Early check: Billing balance check
            if min_cost > 0 and existing_key.total_balance < min_cost:
                logger.warning(
                    "Insufficient billing balance during validation",
                    extra={
                        "key_hash": existing_key.hashed_key[:8] + "...",
                        "balance": existing_key.total_balance,
                        "required": min_cost,
                    },
                )
                raise HTTPException(
                    status_code=402,
                    detail=_model_balance_error(
                        min_cost,
                        existing_key.total_balance,
                        reserved_msats=existing_key.reserved_balance,
                    ),
                )

            return existing_key
        else:
            logger.warning(
                "sk- API key not found in database",
                extra={"key_preview": bearer_key[:10] + "..."},
            )
            # Keep the "Key not found." prefix verbatim: @routstr/sdk (<=0.4.6)
            # detects a dead key with a case-sensitive `body.includes("Key not
            # found")` probe, and uses it to purge the key from its store. The
            # refund path in balance.py already relies on the same prefix.
            raise HTTPException(
                status_code=401,
                detail={
                    "error": {
                        "message": "Key not found. Deposit first via /v1/wallet/create to get a key on this node.",
                        "type": "invalid_request_error",
                        "code": "key_not_found",
                    }
                },
            )

    if bearer_key.startswith("cashu"):
        logger.debug(
            "Processing Cashu token",
            extra={
                "token_preview": bearer_key[:20] + "...",
                "token_type": bearer_key[:6] if len(bearer_key) >= 6 else bearer_key,
            },
        )

        try:
            hashed_key = hashlib.sha256(bearer_key.encode()).hexdigest()
            token_obj = _decode_cashu_token(bearer_key)
            logger.debug(
                "Generated token hash", extra={"hash_preview": hashed_key[:16] + "..."}
            )

            if existing_key := await session.get(ApiKey, hashed_key):
                return _validate_existing_cashu_key(
                    existing_key, refund_address, key_expiry_time, min_cost
                )

            if cached_failure := redemption_negative_cache.get(hashed_key):
                logger.info(
                    "Rejecting known-dead Cashu token from negative cache",
                    extra={
                        "key_hash": hashed_key[:8] + "...",
                        "code": cached_failure.code,
                    },
                )
                raise _cached_failure_to_http_exception(cached_failure)

            logger.info(
                "Creating new Cashu token entry",
                extra={
                    "hash_preview": hashed_key[:16] + "...",
                    "has_refund_address": bool(refund_address),
                    "has_expiry_time": bool(key_expiry_time),
                },
            )
            token_mint = resolve_trusted_source_mint(token_obj.mint) or token_obj.mint
            if (
                token_mint == settings.primary_mint
                and token_obj.unit != settings.primary_mint_unit
            ):
                raise redemption_error_to_http_exception(
                    ValueError(
                        "Cashu token unit does not match the configured primary "
                        f"mint unit: expected {settings.primary_mint_unit}, "
                        f"got {token_obj.unit}"
                    )
                )
            refund_currency = token_obj.unit
            refund_mint_url = token_mint

            new_key = ApiKey(
                hashed_key=hashed_key,
                balance=0,
                refund_address=refund_address,
                key_expiry_time=key_expiry_time,
                refund_currency=refund_currency,
                refund_mint_url=refund_mint_url,
            )
            # No flush: the INSERT is written together with the credit, after the
            # mint replies. Flushing here would hold the SQLite write lock across
            # mint I/O and stall every other request's reservation. The wallet
            # lock and the re-check above already make this the only creator.
            session.add(new_key)

            logger.debug(
                "New key created, starting token redemption",
                extra={"key_hash": hashed_key[:8] + "..."},
            )

            logger.debug(
                "AUTH: About to call credit_balance",
                extra={"token_preview": bearer_key[:50]},
            )
            try:
                msats = await credit_balance(bearer_key, new_key, session)
                logger.debug(
                    "AUTH: credit_balance returned successfully", extra={"msats": msats}
                )
            except Exception as credit_error:
                classification = classify_redemption_error(credit_error)
                expected_codes = {
                    "cashu_token_already_spent",
                    "cashu_source_mint_unreachable",
                    "cashu_mint_unreachable",
                    "cashu_mint_rate_limited",
                    "cashu_mint_timeout",
                }
                log = (
                    logger.info
                    if classification is not None
                    and classification[3] in expected_codes
                    else logger.error
                )
                log(
                    "AUTH: credit_balance failed",
                    extra={
                        "error": str(credit_error),
                        "error_type": type(credit_error).__name__,
                        "error_code": classification[3] if classification else None,
                    },
                )
                await session.rollback()
                _maybe_cache_terminal_redemption_failure(hashed_key, credit_error)
                raise redemption_error_to_http_exception(credit_error) from credit_error

            if msats <= 0:
                logger.error(
                    "Token redemption returned zero or negative amount",
                    extra={"msats": msats, "key_hash": hashed_key[:8] + "..."},
                )
                # Defense-in-depth: credit_balance already raises
                # ValueError("Redeemed token amount must be positive…") before
                # returning (wallet.py), so this branch is only reachable if a
                # zero/negative row was somehow persisted; drop it so we never
                # leave an orphan zero-balance key. Reuse the shared taxonomy
                # (cashu_error) so the envelope matches the mapper above.
                await session.delete(new_key)
                await session.commit()
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": {
                            "message": "Failed to redeem Cashu token: token yielded no value",
                            "type": "cashu_error",
                            "code": "cashu_token_zero_value",
                        }
                    },
                )

            await session.refresh(new_key)
            await session.commit()

            logger.info(
                "New Cashu token successfully redeemed and stored",
                extra={
                    "key_hash": hashed_key[:8] + "...",
                    "redeemed_msats": msats,
                    "final_balance": new_key.balance,
                },
            )

            return new_key
        except HTTPException:
            raise
        except Exception as e:
            await session.rollback()
            logger.error(
                "Cashu token redemption failed",
                extra={
                    "error": str(e),
                    "error_type": type(e).__name__,
                    "token_preview": bearer_key[:20] + "..."
                    if len(bearer_key) > 20
                    else bearer_key,
                },
            )
            raise HTTPException(
                status_code=401,
                detail={
                    "error": {
                        "message": "Invalid or expired Cashu key",
                        "type": "invalid_request_error",
                        "code": "invalid_api_key",
                    }
                },
            )

    key_preview = bearer_key[:10] + "..." if len(bearer_key) > 10 else bearer_key
    logger.error(
        f"Invalid API key format: preview={key_preview!r} length={len(bearer_key)} "
        f"(expected 'sk-...' or 'cashu...' token)",
        extra={
            "key_preview": key_preview,
            "key_length": len(bearer_key),
        },
    )

    raise HTTPException(
        status_code=401,
        detail={
            "error": {
                "message": "Invalid API key format. Expected an 'sk-...' API key or a 'cashu...' token.",
                "type": "invalid_request_error",
                "code": "invalid_api_key",
            }
        },
    )


async def pay_for_request(
    key: ApiKey,
    cost_per_request: int,
    session: AsyncSession,
    *,
    model: str | None = None,
    pricing: dict | None = None,
    exact: bool = False,
) -> ReservationSnapshot:
    """Reserve funds and return the durable identity for this request.

    ``exact`` reserves the amount as given: a price the client was quoted,
    which the whole reservation may be charged for."""
    if not exact:
        # Ensure cost_per_request is at least the minimum allowed request cost
        cost_per_request = max(cost_per_request, settings.min_request_msat)

    billing_key = key

    logger.info(
        "Processing payment for request",
        extra={
            "key_hash": key.hashed_key[:8] + "...",
            "billing_key_hash": billing_key.hashed_key[:8] + "...",
            "current_balance": billing_key.balance,
            "required_cost": cost_per_request,
            "sufficient_balance": billing_key.balance >= cost_per_request,
        },
    )

    if billing_key.total_balance < cost_per_request:
        logger.warning(
            "Insufficient balance for request",
            extra={
                "key_hash": key.hashed_key[:8] + "...",
                "billing_key_hash": billing_key.hashed_key[:8] + "...",
                "balance": billing_key.balance,
                "reserved_balance": billing_key.reserved_balance,
                "required": cost_per_request,
                "shortfall": cost_per_request - billing_key.total_balance,
            },
        )

        raise HTTPException(
            status_code=402,
            detail=build_payment_required_error(
                code="insufficient_balance",
                message=f"Insufficient balance: {cost_per_request} mSats required. {billing_key.total_balance} available. (reserved: {billing_key.reserved_balance})",
                required_msats=cost_per_request,
                balance_msats=billing_key.balance,
                reserved_msats=billing_key.reserved_balance,
                model=model,
                pricing=pricing,
            ),
        )

    # Check validity date
    if key.validity_date is not None:
        if time.time() > key.validity_date:
            logger.warning(
                "Key validity date expired",
                extra={
                    "key_hash": key.hashed_key[:8] + "...",
                    "validity_date": key.validity_date,
                    "current_time": time.time(),
                },
            )
            raise HTTPException(
                status_code=403,
                detail={
                    "error": {
                        "message": "API key has expired (validity date reached).",
                        "type": "invalid_request_error",
                        "code": "key_expired",
                    }
                },
            )

    logger.debug(
        "Charging base cost for request",
        extra={
            "key_hash": key.hashed_key[:8] + "...",
            "billing_key_hash": billing_key.hashed_key[:8] + "...",
            "cost": cost_per_request,
            "balance_before": billing_key.balance,
        },
    )

    # Create the durable reservation identity before changing aggregate balances.
    # The row and balance updates commit together, so every reserved amount has one
    # owner that can reach exactly one terminal state.
    reservation = ReservationSnapshot(
        release_id=uuid.uuid4().hex,
        key_hash=key.hashed_key,
        billing_key_hash=billing_key.hashed_key,
        reserved_msats=cost_per_request,
    )

    # Charge the base cost for the request atomically to avoid race conditions
    from .core.lifecycle import request_lifetime

    lifetime = request_lifetime.get()
    remaining_lifetime = (
        max(0, lifetime.deadline - asyncio.get_running_loop().time())
        if lifetime is not None
        else settings.max_request_lifetime_seconds
    )
    reserved_at_now = int(time.time())
    stmt = (
        update(ApiKey)
        .where(col(ApiKey.hashed_key) == billing_key.hashed_key)
        .where(col(ApiKey.balance) - col(ApiKey.reserved_balance) >= cost_per_request)
        .values(
            reserved_balance=col(ApiKey.reserved_balance) + cost_per_request,
            reserved_at=reserved_at_now,
            total_requests=col(ApiKey.total_requests) + 1,
        )
    )
    result = await session.exec(stmt)  # type: ignore[call-overload]

    if result.rowcount == 0:
        await session.refresh(billing_key)
        total_balance = billing_key.balance
        reserved_balance = billing_key.reserved_balance
        available_balance = max(0, total_balance - reserved_balance)
        logger.warning(
            "Concurrent request depleted available balance",
            extra={
                "key_hash": key.hashed_key[:8] + "...",
                "billing_key_hash": billing_key.hashed_key[:8] + "...",
                "required_cost": cost_per_request,
                "total_balance": total_balance,
                "reserved_balance": reserved_balance,
                "available_balance": available_balance,
            },
        )

        detail = build_payment_required_error(
            code="insufficient_balance",
            message=f"Insufficient balance: {cost_per_request} mSats required. {available_balance} available.",
            required_msats=cost_per_request,
            balance_msats=total_balance,
            reserved_msats=reserved_balance,
            model=model,
            pricing=pricing,
        )
        # Preserve the original alias at error.available_balance.
        detail["error"]["available_balance"] = available_balance
        raise HTTPException(status_code=402, detail=detail)

    session.add(
        ReservationRelease(
            id=reservation.release_id,
            key_hash=reservation.key_hash,
            billing_key_hash=reservation.billing_key_hash,
            reserved_msats=reservation.reserved_msats,
            status="active",
            started_at=reserved_at_now,
            # reserved_at_now floors to the second; add 1s margin so a
            # finalizer finishing right at the nominal deadline isn't fenced
            # out by truncation.
            expires_at=reserved_at_now
            + math.ceil(remaining_lifetime + settings.request_cleanup_timeout_seconds)
            + 1,
        )
    )
    # Publish the identity before commit. If the commit succeeds but its
    # acknowledgement is interrupted, exact cleanup can still recover the
    # durable row. A definitely failed commit is harmless because every
    # terminal transition validates that row before touching balances.
    _current_reservation.set(reservation)
    try:
        await session.commit()
    except BaseException:
        # The database may have committed even if acknowledgement was cancelled
        # or the connection failed. Reconcile using a fresh transaction and the
        # exact durable identity; no upstream request has started yet.
        try:
            await session.rollback()
        except Exception:
            pass
        try:
            async with create_session() as cleanup_session:
                record = await cleanup_session.get(
                    ReservationRelease, reservation.release_id
                )
                if record is not None and record.status == "active":
                    await _transition_reservation_to_released(
                        reservation,
                        cleanup_session,
                        decrement_requests=True,
                        idempotent_success=True,
                    )
        except Exception:
            logger.exception(
                "Failed to reconcile ambiguous reservation commit",
                extra={"reservation_id": reservation.release_id},
            )
        finally:
            _clear_current_reservation(reservation)
        raise

    # The reservation is durable; keep its lease fresh for the whole request
    # lifetime (upstream header waits, non-streaming and streaming alike).
    _start_reservation_heartbeat(reservation)

    try:
        await session.refresh(billing_key)
    except Exception:
        # The reservation transaction is already committed and durable. Logging
        # refresh failures must not make the caller treat it as unreserved.
        logger.exception(
            "Reservation committed but post-commit refresh failed",
            extra={"reservation_id": reservation.release_id},
        )

    try:
        # Identity checks only: this call just committed the reservation, so the
        # stale-reservation sweeper may legitimately have released it already.
        # Release is a terminal state that settlement handles; it is not a
        # mismatch between the record and the request.
        await _validate_reservation_snapshot(
            key, reservation, session, require_active=False
        )
    except BaseException:
        released = False
        try:
            released = await _transition_reservation_to_released(
                reservation,
                session,
                decrement_requests=True,
                idempotent_success=True,
            )
        except BaseException:
            try:
                await session.rollback()
            except BaseException:
                pass

        if not released:
            try:
                async with create_session() as cleanup_session:
                    released = await _transition_reservation_to_released(
                        reservation,
                        cleanup_session,
                        decrement_requests=True,
                        idempotent_success=True,
                    )
            except BaseException:
                logger.exception(
                    "Failed to release invalid billing reservation",
                    extra={"reservation_id": reservation.release_id},
                )

        if not released:
            logger.error(
                "Invalid billing reservation could not be released",
                extra={"reservation_id": reservation.release_id},
            )
            await _stop_reservation_heartbeat(reservation.release_id)
            _clear_current_reservation(reservation)
        raise

    logger.info(
        "Payment processed successfully",
        extra={
            "key_hash": key.hashed_key[:8] + "...",
            "billing_key_hash": billing_key.hashed_key[:8] + "...",
            "charged_amount": cost_per_request,
            "new_balance": billing_key.balance,
            "total_spent": billing_key.total_spent,
            "total_requests": billing_key.total_requests,
        },
    )
    payments_logger.info(
        "RESERVE",
        extra={
            "event": "reserve",
            "key_hash": key.hashed_key[:8] + "...",
            "billing_key_hash": billing_key.hashed_key[:8] + "...",
            "cost_reserved": cost_per_request,
            "balance": billing_key.balance,
            "reserved_balance": billing_key.reserved_balance,
            "total_spent": billing_key.total_spent,
        },
    )

    return reservation


async def revert_pay_for_request(
    key: ApiKey,
    session: AsyncSession,
    cost_per_request: int,
    reservation_snapshot: ReservationSnapshot | None = None,
) -> bool:
    """Revert the current request's durable reservation exactly once."""
    snapshot = reservation_snapshot or await get_reservation_snapshot(key, session)
    await _validate_reservation_snapshot(key, snapshot, session, require_active=False)
    if cost_per_request != snapshot.reserved_msats:
        return False
    return await _transition_reservation_to_released(
        snapshot,
        session,
        decrement_requests=True,
        idempotent_success=False,
    )


async def _validate_reservation_snapshot(
    key: ApiKey,
    snapshot: ReservationSnapshot,
    session: AsyncSession,
    *,
    require_active: bool = True,
) -> None:
    """Reject cross-request or forged reservation handles before any mutation."""
    state = inspect(key)
    identity = state.identity if state is not None else None
    key_hash = str(identity[0]) if identity else key.__dict__.get("hashed_key")
    if snapshot.key_hash != key_hash:
        raise RuntimeError("Billing reservation does not belong to this key")

    persisted_key = await session.get(ApiKey, snapshot.key_hash)
    if persisted_key is None:
        raise RuntimeError("Billing reservation key no longer exists")

    record = await session.get(ReservationRelease, snapshot.release_id)
    if (
        record is None
        or (require_active and record.status != "active")
        or record.key_hash != snapshot.key_hash
        or record.billing_key_hash != snapshot.billing_key_hash
        or record.reserved_msats != snapshot.reserved_msats
    ):
        raise RuntimeError("Billing reservation record does not match the request")


async def renew_reservation(
    snapshot: ReservationSnapshot, session: AsyncSession
) -> bool:
    """Push an active reservation's lease forward so the sweeper skips it.

    ``ReservationRelease.created_at`` doubles as the lease timestamp: the
    stale-reservation sweeper releases reservations whose ``created_at`` is
    older than the timeout, so a long-lived stream must renew it periodically
    or lose its reservation mid-flight (and finish uncharged, since release is
    terminal). Returns False once the reservation reached a terminal state.
    """
    result = await session.exec(  # type: ignore[call-overload]
        update(ReservationRelease)
        .where(col(ReservationRelease.id) == snapshot.release_id)
        .where(col(ReservationRelease.status) == "active")
        .where(
            (col(ReservationRelease.expires_at).is_(None))
            | (col(ReservationRelease.expires_at) > int(time.time()))
        )
        .values(created_at=int(time.time()))
    )
    await session.commit()
    return bool(result.rowcount == 1)


# One heartbeat task per in-flight reservation, keyed by release id. Started
# when the reservation is created and stopped when it reaches a terminal
# state, so every request path — header waits, non-streaming, streaming — is
# covered for its whole lifetime.
_reservation_heartbeats: dict[str, "asyncio.Task[None]"] = {}


def _start_reservation_heartbeat(snapshot: ReservationSnapshot) -> None:
    """Keep an in-flight reservation's lease fresh until it is finalized.

    Spawns a background task that renews the lease every third of the stale
    timeout using its own session, so requests longer than
    ``STALE_RESERVATION_TIMEOUT_SECONDS`` are not swept and finish charged.
    The task stops on its own once the reservation reaches a terminal state
    or its owning request task finishes; terminal transitions also stop it
    explicitly. Binding renewal to the owner's lifetime guarantees the sweeper
    can always recover a reservation whose request died without finalizing —
    a detached heartbeat would otherwise renew it forever and lock the funds.
    """
    interval = max(1, settings.stale_reservation_timeout_seconds // 3)
    owner = asyncio.current_task()
    from .core.lifecycle import request_lifetime

    lifetime = request_lifetime.get()
    deadline = asyncio.get_running_loop().time() + settings.max_request_lifetime_seconds
    if lifetime is not None:
        # A request whose owner set a longer lifetime than the HTTP default
        # (a confidential session) keeps its lease for that whole lifetime.
        deadline = max(deadline, lifetime.deadline)

    async def beat() -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                if (
                    owner is None
                    or owner.done()
                    or (lifetime is not None and lifetime.stopped)
                    or asyncio.get_running_loop().time() >= deadline
                ):
                    # Request control is gone; let the lease expire so the
                    # sweeper can release the reservation if no terminal
                    # transition ever ran.
                    return
                try:
                    async with create_session() as session:
                        if not await renew_reservation(snapshot, session):
                            return
                except Exception:
                    logger.exception(
                        "Failed to renew billing reservation lease",
                        extra={"release_id": snapshot.release_id},
                    )
        finally:
            _reservation_heartbeats.pop(snapshot.release_id, None)

    _reservation_heartbeats[snapshot.release_id] = asyncio.create_task(beat())


async def _stop_reservation_heartbeat(release_id: str) -> None:
    """Cancel and await a reservation's heartbeat so no renewal overlaps
    finalization."""
    task = _reservation_heartbeats.pop(release_id, None)
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


async def get_reservation_snapshot(
    key: ApiKey, session: AsyncSession
) -> ReservationSnapshot:
    """Return the durable reservation created for the current request."""
    snapshot = _current_reservation.get()
    if snapshot is None:
        raise RuntimeError("No billing reservation is associated with this request")
    await _validate_reservation_snapshot(key, snapshot, session)
    return snapshot


async def _repair_corrupt_reservation(
    snapshot: ReservationSnapshot,
    session: AsyncSession,
    *,
    decrement_requests: bool,
) -> bool:
    """Terminalize a reservation without subtracting uncertain aggregates."""
    transition = (
        update(ReservationRelease)
        .where(col(ReservationRelease.id) == snapshot.release_id)
        .where(col(ReservationRelease.status) == "active")
        .where(col(ReservationRelease.key_hash) == snapshot.key_hash)
        .where(col(ReservationRelease.billing_key_hash) == snapshot.billing_key_hash)
        .where(col(ReservationRelease.reserved_msats) == snapshot.reserved_msats)
        .values(status="released")
    )
    result = await session.exec(transition)  # type: ignore[call-overload]
    if result.rowcount != 1:
        await session.rollback()
        return False

    if decrement_requests:
        for key_hash in {snapshot.billing_key_hash, snapshot.key_hash}:
            request_result = await session.exec(  # type: ignore[call-overload]
                update(ApiKey)
                .where(col(ApiKey.hashed_key) == key_hash)
                .values(
                    total_requests=case(
                        (
                            col(ApiKey.total_requests) > 0,
                            col(ApiKey.total_requests) - 1,
                        ),
                        else_=0,
                    )
                )
            )
            if request_result.rowcount != 1:
                await session.rollback()
                return False

    await session.commit()
    logger.error(
        "Released corrupt reservation without aggregate subtraction",
        extra={
            "reservation_id": snapshot.release_id,
            "billing_key_hash": snapshot.billing_key_hash[:8] + "...",
            "reserved_msats": snapshot.reserved_msats,
        },
    )
    await _stop_reservation_heartbeat(snapshot.release_id)
    _clear_current_reservation(snapshot)
    return True


async def _transition_reservation_to_released(
    snapshot: ReservationSnapshot,
    session: AsyncSession,
    *,
    decrement_requests: bool,
    idempotent_success: bool,
) -> bool:
    transition = (
        update(ReservationRelease)
        .where(col(ReservationRelease.id) == snapshot.release_id)
        .where(col(ReservationRelease.status) == "active")
        .where(col(ReservationRelease.key_hash) == snapshot.key_hash)
        .where(col(ReservationRelease.billing_key_hash) == snapshot.billing_key_hash)
        .where(col(ReservationRelease.reserved_msats) == snapshot.reserved_msats)
        .values(status="released")
    )
    transition_result = await session.exec(transition)  # type: ignore[call-overload]
    if transition_result.rowcount != 1:
        await session.rollback()
        existing = await session.get(ReservationRelease, snapshot.release_id)
        already_released = bool(
            idempotent_success
            and existing is not None
            and existing.status == "released"
            and existing.key_hash == snapshot.key_hash
            and existing.billing_key_hash == snapshot.billing_key_hash
            and existing.reserved_msats == snapshot.reserved_msats
        )
        if already_released:
            await _stop_reservation_heartbeat(snapshot.release_id)
        return already_released

    values: dict[str, object] = {
        "reserved_balance": col(ApiKey.reserved_balance) - snapshot.reserved_msats,
        "reserved_at": case(
            (
                col(ApiKey.reserved_balance) - snapshot.reserved_msats > 0,
                col(ApiKey.reserved_at),
            ),
            else_=None,
        ),
    }
    if decrement_requests:
        values["total_requests"] = col(ApiKey.total_requests) - 1

    release_stmt = (
        update(ApiKey)
        .where(col(ApiKey.hashed_key) == snapshot.billing_key_hash)
        .where(col(ApiKey.reserved_balance) >= snapshot.reserved_msats)
        .values(**values)
    )
    result = await session.exec(release_stmt)  # type: ignore[call-overload]
    if result.rowcount != 1:
        await session.rollback()
        return await _repair_corrupt_reservation(
            snapshot, session, decrement_requests=decrement_requests
        )

    await session.commit()
    await _stop_reservation_heartbeat(snapshot.release_id)
    _clear_current_reservation(snapshot)
    return True


async def release_reservation(
    snapshot: ReservationSnapshot,
    session: AsyncSession,
    reserved_msats: int,
    *,
    idempotent_success: bool = True,
) -> bool:
    """Release one durable reservation exactly once without charging."""
    if reserved_msats <= 0 or reserved_msats != snapshot.reserved_msats:
        return False
    return await _transition_reservation_to_released(
        snapshot,
        session,
        decrement_requests=False,
        idempotent_success=idempotent_success,
    )


async def _claim_reservation_for_charge(
    snapshot: ReservationSnapshot, session: AsyncSession
) -> bool:
    """Claim an active reservation in the caller's charge transaction."""
    statement = (
        update(ReservationRelease)
        .where(col(ReservationRelease.id) == snapshot.release_id)
        .where(col(ReservationRelease.status) == "active")
        .where(
            col(ReservationRelease.expires_at).is_(None)
            | (col(ReservationRelease.expires_at) > int(time.time()))
        )
        .where(col(ReservationRelease.key_hash) == snapshot.key_hash)
        .where(col(ReservationRelease.billing_key_hash) == snapshot.billing_key_hash)
        .where(col(ReservationRelease.reserved_msats) == snapshot.reserved_msats)
        .values(status="charged")
    )
    result = await session.exec(statement)  # type: ignore[call-overload]
    if result.rowcount == 1:
        # The claim is not committed yet — the heartbeat must keep running
        # until the surrounding charge transaction commits, or a rollback
        # would restore an active reservation with no lease renewal.
        _clear_current_reservation(snapshot)
        return True

    await session.rollback()
    return False


async def _charge_reservation_rows(
    session: AsyncSession,
    *,
    billing_key_hash: str,
    reserved_msats: int,
    charge_msats: int,
    extra_billing_guards: tuple = (),
) -> bool:
    """Release the reserved amount and record the charge on the key
    inside the caller's transaction.

    Guarded subtraction replaces defensive clamping: the row must still hold
    the full reserved amount, otherwise the whole transaction rolls back and
    nothing is charged. A violated invariant must never silently erase the
    aggregate reservations of sibling requests. Returns False after rollback.
    """
    billing_stmt = (
        update(ApiKey)
        .where(col(ApiKey.hashed_key) == billing_key_hash)
        .where(col(ApiKey.reserved_balance) >= reserved_msats)
        .values(
            reserved_balance=col(ApiKey.reserved_balance) - reserved_msats,
            reserved_at=case(
                (
                    col(ApiKey.reserved_balance) - reserved_msats > 0,
                    col(ApiKey.reserved_at),
                ),
                else_=None,
            ),
            balance=col(ApiKey.balance) - charge_msats,
            total_spent=col(ApiKey.total_spent) + charge_msats,
        )
    )
    for guard in extra_billing_guards:
        billing_stmt = billing_stmt.where(guard)
    result = await session.exec(billing_stmt)  # type: ignore[call-overload]
    if result.rowcount != 1:
        await session.rollback()
        return False

    return True


async def _adjust_payment_for_tokens(
    key: ApiKey,
    response_data: dict,
    session: AsyncSession,
    deducted_max_cost: int,
    model_obj: "Model | None" = None,
    provider_fee: float | None = None,
    reservation_snapshot: ReservationSnapshot | None = None,
    terminal_outcome: TerminalOutcomeContext | None = None,
    usage_presence: UsageFieldPresence | None = None,
    terminal_usage: dict | None = None,
    precomputed_cost: CostData | None = None,
) -> dict:
    """
    Adjusts the payment based on token usage in the response.
    This is called after the initial payment and the upstream request is complete.
    Returns cost data to be included in the response.

    ``model_obj`` is the model that actually served the request; it is passed
    through to ``calculate_cost`` so billing uses the serving candidate's
    pricing instead of re-deriving it from the response's model string.

    The response's usage object is normalized with the default union parser in
    ``calculate_cost``.
    ``terminal_usage`` supplies reported stats without changing that billing input.
    """
    billing_key = key
    reservation = reservation_snapshot or await get_reservation_snapshot(key, session)
    await _validate_reservation_snapshot(
        key, reservation, session, require_active=False
    )
    # The persisted amount is authoritative if request-level minimum pricing
    # changed the caller's original estimate.
    deducted_max_cost = reservation.reserved_msats
    model = response_data.get("model", "unknown")
    # Failure paths log after a rollback has expired the ORM instances, so
    # capture the identifiers as plain strings up front.
    key_log_hash = key.hashed_key[:8] + "..."
    billing_log_hash = billing_key.hashed_key[:8] + "..."

    logger.debug(
        "Starting payment adjustment for tokens",
        extra={
            "key_hash": key.hashed_key[:8] + "...",
            "billing_key_hash": billing_key.hashed_key[:8] + "...",
            "model": model,
            "deducted_max_cost": deducted_max_cost,
            "current_balance": billing_key.balance,
            "has_usage": "usage" in response_data,
        },
    )

    async def release_reservation_only() -> None:
        """Fallback to release this request's reservation without charging."""
        try:
            released = await release_reservation(
                reservation, session, reservation.reserved_msats
            )
            logger.warning(
                "Released reservation without charging (fallback)"
                if released
                else "Reservation was already finalized; fallback skipped",
                extra={
                    "key_hash": key_log_hash,
                    "billing_key_hash": billing_log_hash,
                    "deducted_max_cost": deducted_max_cost,
                },
            )
        except Exception as e:
            logger.error(
                "Failed to release reservation in fallback",
                extra={
                    "error": str(e),
                    "key_hash": key_log_hash,
                    "billing_key_hash": billing_log_hash,
                },
            )

    async def _accumulate_fee(total_cost_msats: int) -> None:
        if total_cost_msats > 0 and ROUTSTR_FEE_PERCENT > 0:
            fee_msats = math.ceil(total_cost_msats * ROUTSTR_FEE_PERCENT / 100)
            try:
                await accumulate_routstr_fee(session, fee_msats)
            except Exception as e:
                logger.warning(
                    "Failed to accumulate Routstr fee",
                    extra={"error": str(e), "fee_msats": fee_msats},
                )

    async def _commit_settlement(cost: CostData, revenue_msats: int) -> None:
        try:
            await session.commit()
        except BaseException:
            if terminal_outcome is not None:
                mark_terminal_outcome_unknown(
                    terminal_outcome, "prepaid_commit_ambiguous"
                )
            raise
        if terminal_outcome is not None:
            recorded_usage = response_data.get("usage")
            context = replace(
                terminal_outcome,
                pricing_source=cost.pricing_source,
                input_source=cost.input_source,
                output_source=cost.output_source,
                cache_read_source=cost.cache_read_source,
                cache_creation_source=cost.cache_creation_source,
            )
            if terminal_usage is not None:
                recorded_usage = terminal_usage
                presence = UsageFieldPresence(
                    input_source=cost.input_source,
                    output_source=cost.output_source,
                    cache_read_source=cost.cache_read_source,
                    cache_creation_source=cost.cache_creation_source,
                ).merged(usage_field_presence(terminal_usage))
                context = replace(context, **presence.sources_dict())
            record_terminal_outcome(
                context,
                input_tokens=cost.input_tokens,
                output_tokens=cost.output_tokens,
                cache_read_input_tokens=cost.cache_read_input_tokens,
                cache_creation_input_tokens=cost.cache_creation_input_tokens,
                revenue_msats=revenue_msats,
                usage=recorded_usage,
            )

    # A flat per-unit charge is priced by the caller; its response carries no
    # usage object for ``calculate_cost`` to read.
    calculated_cost: CostData | CostDataError = (
        precomputed_cost
        if precomputed_cost is not None
        else await calculate_cost(
            response_data,
            deducted_max_cost,
            model_obj,
            provider_fee,
            usage_presence,
        )
    )
    if isinstance(calculated_cost, CostDataError):
        # Content was already served, so release instead of raising a 400.
        logger.error(
            "Cost calculation error during payment adjustment, releasing reservation",
            extra={
                "key_hash": key_log_hash,
                "model": model,
                "error_message": calculated_cost.message,
                "error_code": calculated_cost.code,
            },
        )
        calculated_cost = unpriced_cost(response_data, usage_presence)

    if not await _claim_reservation_for_charge(reservation, session):
        # A prior charge or release already owns this reservation. Returning
        # the calculated metadata is safe; the aggregate balances must not
        # be modified a second time.
        calculated_cost.charged_msats = 0
        return calculated_cost.dict()

    match calculated_cost:
        case MaxCostData() as cost:
            logger.debug(
                "Using max cost data (no token adjustment)",
                extra={
                    "key_hash": key.hashed_key[:8] + "...",
                    "billing_key_hash": billing_key.hashed_key[:8] + "...",
                    "model": model,
                    "max_cost": cost.total_msats,
                },
            )
            # Finalize by releasing the reservation and charging max cost.
            charged = await _charge_reservation_rows(
                session,
                billing_key_hash=billing_key.hashed_key,
                reserved_msats=deducted_max_cost,
                charge_msats=cost.total_msats,
            )
            if charged:
                await _commit_settlement(cost, cost.total_msats)
                await _stop_reservation_heartbeat(reservation.release_id)
            if not charged:
                logger.error(
                    "Failed to finalize max-cost payment - retrying reservation release",
                    extra={
                        "key_hash": key_log_hash,
                        "billing_key_hash": billing_log_hash,
                        "deducted_max_cost": deducted_max_cost,
                        "total_cost": cost.total_msats,
                        "model": model,
                    },
                )
                cost.charged_msats = 0
                await release_reservation_only()
            else:
                cost.charged_msats = cost.total_msats
                await session.refresh(billing_key)
                logger.info(
                    "Max cost payment finalized",
                    extra={
                        "key_hash": key.hashed_key[:8] + "...",
                        "billing_key_hash": billing_key.hashed_key[:8] + "...",
                        "charged_amount": cost.total_msats,
                        "input_tokens": cost.input_tokens,
                        "output_tokens": cost.output_tokens,
                        "new_balance": billing_key.balance,
                        "model": model,
                    },
                )
                await _accumulate_fee(cost.total_msats)
                payments_logger.info(
                    "FINALIZE",
                    extra={
                        "event": "finalize",
                        "key_hash": key.hashed_key[:8] + "...",
                        "billing_key_hash": billing_key.hashed_key[:8] + "...",
                        "model": model,
                        "cost_reserved": deducted_max_cost,
                        "cost_charged": cost.total_msats,
                        "input_tokens": cost.input_tokens,
                        "output_tokens": cost.output_tokens,
                        "balance": billing_key.balance,
                        "reserved_balance": billing_key.reserved_balance,
                        "total_spent": billing_key.total_spent,
                        "finalize_type": "max_cost",
                    },
                )
            return cost.dict()

        case CostData() as cost:
            # If token-based pricing is enabled and base cost is 0, use token-based cost
            # Otherwise, token cost is additional to the base cost
            cost_difference = cost.total_msats - deducted_max_cost
            total_cost_msats: int = math.ceil(cost.total_msats)

            logger.info(
                "Calculated token-based cost",
                extra={
                    "key_hash": key.hashed_key[:8] + "...",
                    "billing_key_hash": billing_key.hashed_key[:8] + "...",
                    "model": model,
                    "token_cost": cost.total_msats,
                    "deducted_max_cost": deducted_max_cost,
                    "cost_difference": cost_difference,
                    "input_msats": cost.input_msats,
                    "output_msats": cost.output_msats,
                    "input_tokens": cost.input_tokens,
                    "output_tokens": cost.output_tokens,
                },
            )

            if cost_difference == 0:
                logger.debug(
                    "Finalizing with exact reserved cost",
                    extra={
                        "key_hash": key.hashed_key[:8] + "...",
                        "billing_key_hash": billing_key.hashed_key[:8] + "...",
                        "model": model,
                    },
                )
                if not await _charge_reservation_rows(
                    session,
                    billing_key_hash=billing_key.hashed_key,
                    reserved_msats=deducted_max_cost,
                    charge_msats=total_cost_msats,
                ):
                    logger.error(
                        "Failed to finalize exact-cost payment - releasing reservation",
                        extra={
                            "key_hash": key_log_hash,
                            "billing_key_hash": billing_log_hash,
                            "deducted_max_cost": deducted_max_cost,
                            "total_cost": total_cost_msats,
                            "model": model,
                        },
                    )
                    cost.charged_msats = 0
                    await release_reservation_only()
                    return cost.dict()

                await _commit_settlement(cost, total_cost_msats)
                await _stop_reservation_heartbeat(reservation.release_id)
                cost.charged_msats = total_cost_msats
                await session.refresh(billing_key)
                await _accumulate_fee(total_cost_msats)
                payments_logger.info(
                    "FINALIZE",
                    extra={
                        "event": "finalize",
                        "key_hash": key.hashed_key[:8] + "...",
                        "billing_key_hash": billing_key.hashed_key[:8] + "...",
                        "model": model,
                        "cost_reserved": deducted_max_cost,
                        "cost_charged": total_cost_msats,
                        "input_tokens": cost.input_tokens,
                        "output_tokens": cost.output_tokens,
                        "balance": billing_key.balance,
                        "reserved_balance": billing_key.reserved_balance,
                        "total_spent": billing_key.total_spent,
                        "finalize_type": "exact",
                    },
                )
                return cost.dict()

            # actual cost exceeded discounted reservation (due to tolerance_percentage)
            if cost_difference > 0:
                # Lock the key row so concurrent finalizations use the same
                # database-determined charge.
                actual_charge_msats = 0
                for attempt in range(5):
                    locked_billing_key = (
                        await session.exec(
                            select(ApiKey)
                            .where(col(ApiKey.hashed_key) == billing_key.hashed_key)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    ).one()
                    observed_balance = locked_billing_key.balance
                    observed_reserved = locked_billing_key.reserved_balance
                    # An overrun may only spend this request's own reservation
                    # plus funds no other in-flight request has reserved.
                    # Charging against the raw balance would consume sibling
                    # reservations and drive the available balance negative.
                    if observed_reserved < deducted_max_cost:
                        # Invariant violated — never clamp and charge anyway,
                        # that would erase sibling reservations. Release only.
                        logger.error(
                            "reserved_balance below reservation on overrun finalization — releasing without charge",
                            extra={
                                "key_hash": key_log_hash,
                                "billing_key_hash": billing_log_hash,
                                "reserved_balance": observed_reserved,
                                "deducted_max_cost": deducted_max_cost,
                                "total_cost_msats": total_cost_msats,
                                "model": model,
                            },
                        )
                        await session.rollback()
                        cost.charged_msats = 0
                        await release_reservation_only()
                        return cost.dict()
                    sibling_reserved = observed_reserved - deducted_max_cost
                    chargeable_msats = max(0, observed_balance - sibling_reserved)
                    actual_charge_msats = min(chargeable_msats, total_cost_msats)
                    if await _charge_reservation_rows(
                        session,
                        billing_key_hash=billing_key.hashed_key,
                        reserved_msats=deducted_max_cost,
                        charge_msats=actual_charge_msats,
                        extra_billing_guards=(
                            col(ApiKey.balance) == observed_balance,
                            col(ApiKey.reserved_balance) == observed_reserved,
                        ),
                    ):
                        break
                    if not await _claim_reservation_for_charge(reservation, session):
                        cost.charged_msats = 0
                        return cost.dict()
                else:
                    await session.rollback()
                    raise RuntimeError("Could not atomically finalize cost overrun")

                await _commit_settlement(cost, actual_charge_msats)
                await _stop_reservation_heartbeat(reservation.release_id)

                await session.refresh(billing_key)
                cost.charged_msats = actual_charge_msats
                if actual_charge_msats < total_cost_msats:
                    logger.warning(
                        "Cost overrun exceeded chargeable funds — shortfall written off",
                        extra={
                            "key_hash": key.hashed_key[:8] + "...",
                            "billing_key_hash": billing_key.hashed_key[:8] + "...",
                            "actual_cost_msats": total_cost_msats,
                            "charged_msats": actual_charge_msats,
                            "shortfall_msats": total_cost_msats - actual_charge_msats,
                            "model": model,
                        },
                    )
                logger.info(
                    "Finalized payment with additional charge",
                    extra={
                        "key_hash": key.hashed_key[:8] + "...",
                        "billing_key_hash": billing_key.hashed_key[:8] + "...",
                        "charged_amount": actual_charge_msats,
                        "new_balance": billing_key.balance,
                        "model": model,
                    },
                )
                await _accumulate_fee(actual_charge_msats)
                payments_logger.info(
                    "FINALIZE",
                    extra={
                        "event": "finalize",
                        "key_hash": key.hashed_key[:8] + "...",
                        "billing_key_hash": billing_key.hashed_key[:8] + "...",
                        "model": model,
                        "cost_reserved": deducted_max_cost,
                        "cost_charged": actual_charge_msats,
                        "input_tokens": cost.input_tokens,
                        "output_tokens": cost.output_tokens,
                        "balance": billing_key.balance,
                        "reserved_balance": billing_key.reserved_balance,
                        "total_spent": billing_key.total_spent,
                        "finalize_type": "overrun",
                    },
                )
            else:
                # Refund some of the base cost
                refund = abs(cost_difference)
                logger.info(
                    "Refunding excess payment",
                    extra={
                        "key_hash": key.hashed_key[:8] + "...",
                        "billing_key_hash": billing_key.hashed_key[:8] + "...",
                        "refund_amount": refund,
                        "current_balance": billing_key.balance,
                        "model": model,
                    },
                )

                charged = await _charge_reservation_rows(
                    session,
                    billing_key_hash=billing_key.hashed_key,
                    reserved_msats=deducted_max_cost,
                    charge_msats=total_cost_msats,
                )
                if charged:
                    await _commit_settlement(cost, total_cost_msats)
                    await _stop_reservation_heartbeat(reservation.release_id)

                if not charged:
                    logger.error(
                        "Failed to finalize payment - releasing reservation",
                        extra={
                            "key_hash": key_log_hash,
                            "billing_key_hash": billing_log_hash,
                            "deducted_max_cost": deducted_max_cost,
                            "total_cost": total_cost_msats,
                            "model": model,
                        },
                    )
                    cost.charged_msats = 0
                    await release_reservation_only()
                else:
                    cost.total_msats = total_cost_msats
                    cost.charged_msats = total_cost_msats
                    await session.refresh(billing_key)

                    logger.info(
                        "Refund processed successfully",
                        extra={
                            "key_hash": key.hashed_key[:8] + "...",
                            "billing_key_hash": billing_key.hashed_key[:8] + "...",
                            "refunded_amount": refund,
                            "new_balance": billing_key.balance,
                            "final_cost": cost.total_msats,
                            "model": model,
                        },
                    )
                    await _accumulate_fee(total_cost_msats)
                    payments_logger.info(
                        "FINALIZE",
                        extra={
                            "event": "finalize",
                            "key_hash": key.hashed_key[:8] + "...",
                            "billing_key_hash": billing_key.hashed_key[:8] + "...",
                            "model": model,
                            "cost_reserved": deducted_max_cost,
                            "cost_charged": total_cost_msats,
                            "refunded": refund,
                            "input_tokens": cost.input_tokens,
                            "output_tokens": cost.output_tokens,
                            "balance": billing_key.balance,
                            "reserved_balance": billing_key.reserved_balance,
                            "total_spent": billing_key.total_spent,
                            "finalize_type": "refund",
                        },
                    )

            return cost.dict()

    # All calculate_cost variants are handled above.
    raise AssertionError("Unreachable: unhandled calculate_cost result")


async def adjust_payment_for_tokens(
    key: ApiKey,
    response_data: dict,
    session: AsyncSession,
    deducted_max_cost: int,
    model_obj: "Model | None" = None,
    provider_fee: float | None = None,
    reservation_snapshot: ReservationSnapshot | None = None,
    terminal_outcome: TerminalOutcomeContext | None = None,
    usage_presence: UsageFieldPresence | None = None,
    terminal_usage: dict | None = None,
    precomputed_cost: CostData | None = None,
) -> dict:
    """Settle payment while exposing latency for every import path."""
    started = time.perf_counter()
    key_log_hash = key.hashed_key[:8] + "..."
    succeeded = False
    try:
        result = await _adjust_payment_for_tokens(
            key,
            response_data,
            session,
            deducted_max_cost,
            model_obj,
            provider_fee,
            reservation_snapshot,
            terminal_outcome,
            usage_presence,
            terminal_usage,
            precomputed_cost,
        )
        succeeded = True
        return result
    finally:
        logger.info(
            "Payment settlement finished",
            extra={
                "key_hash": key_log_hash,
                "model": response_data.get("model", "unknown"),
                "settlement_duration_ms": round(
                    (time.perf_counter() - started) * 1000, 2
                ),
                "settlement_succeeded": succeeded,
            },
        )


async def periodic_dead_key_prune() -> None:
    """Periodically prune dead API keys. Interval <= 0 disables it.

    See ``prune_dead_api_keys`` for eligibility.
    """
    from .core.db import create_session, prune_dead_api_keys

    interval = settings.dead_key_prune_interval_seconds
    if interval <= 0:
        logger.info("Dead-key pruning disabled (interval <= 0)")
        return

    while True:
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            break

        try:
            async with create_session() as session:
                await prune_dead_api_keys(session, settings.dead_key_min_age_seconds)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error in periodic_dead_key_prune: {e}")


STALE_RESERVATION_SWEEP_INTERVAL_SECONDS: int = 60


async def periodic_stale_reservation_sweep() -> None:
    """Background task that releases reservations leaked by client disconnects,
    crashes or abandoned streams.
    """
    from .core.db import create_session, release_stale_reservations

    while True:
        try:
            async with create_session() as session:
                await release_stale_reservations(
                    session, settings.stale_reservation_timeout_seconds
                )
        except Exception:
            logger.exception("Error in periodic_stale_reservation_sweep")

        await asyncio.sleep(STALE_RESERVATION_SWEEP_INTERVAL_SECONDS)
