import hashlib
import time
from contextlib import AsyncExitStack
from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlmodel import col, select, update

from . import refund
from .auth import (
    redemption_error_to_http_exception,
    validate_bearer_key,
)
from .core.db import (
    ApiKey,
    AsyncSession,
    CashuTransaction,
    get_session,
    release_stale_reservations,
)
from .core.logging import get_logger
from .core.settings import settings
from .foreign_mint_swap import swap_in_and_credit
from .lightning import lightning_router
from .payment import x_cashu_settlement
from .topup_status import lookup_topup_status
from .wallet import (
    classify_redemption_error,
    credit_balance,
    is_trusted_source_mint,
    known_credit,
    recieve_token,
    token_mint_url,
)

router = APIRouter()
balance_router = APIRouter(prefix="/v1/balance")

logger = get_logger(__name__)


async def get_key_from_header(
    authorization: Annotated[str, Header(...)],
    session: AsyncSession = Depends(get_session),
) -> ApiKey:
    if authorization.startswith("Bearer "):
        return await validate_bearer_key(authorization[7:], session)

    raise HTTPException(
        status_code=401,
        detail="Invalid authorization. Use 'Bearer <cashu-token>' or 'Bearer <api-key>'",
    )


async def get_balance_info(key: ApiKey, session: AsyncSession) -> dict:
    info = {
        "api_key": "sk-" + key.hashed_key,
        "balance": key.total_balance,
        "reserved": key.reserved_balance,
        "total_requests": key.total_requests,
        "total_spent": key.total_spent,
        "validity_date": key.validity_date,
    }

    return info


# TODO: remove this endpoint when frontend is updated
@router.get("/", include_in_schema=False)
async def account_info(
    key: ApiKey = Depends(get_key_from_header),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await get_balance_info(key, session)


# TODO: Implement POST /v1/wallet/create endpoint
# This endpoint should accept:
# - cashu_token (required): The eCash token to deposit
# - refund_lnurl (optional): LNURL for refunds (instead of refund_address in validate_bearer_key)
# - refund_expiry (optional): Expiry timestamp for the key (maps to key_expiry_time in validate_bearer_key)
# The endpoint should:
# 1. Create a new wallet/API key from the cashu_token
# 2. Store refund_lnurl and refund_expiry in the database
# 3. Return the API key (rstr_...) and balance
# Note: validate_bearer_key already supports refund_address and key_expiry_time params


class BalanceCreateRequest(BaseModel):
    initial_balance_token: str
    validity_date: int | None = None


async def _create_balance(
    initial_balance_token: str,
    validity_date: int | None,
    session: AsyncSession,
) -> dict:
    key = await validate_bearer_key(initial_balance_token, session)

    if validity_date is not None:
        key.validity_date = validity_date
        session.add(key)
        await session.commit()
        await session.refresh(key)

    return {
        "api_key": "sk-" + key.hashed_key,
        "balance": key.balance,
    }


@router.post("/create")
async def create_balance_from_body(
    payload: BalanceCreateRequest,
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await _create_balance(
        payload.initial_balance_token,
        payload.validity_date,
        session,
    )


# The token is in the URL here, where server and proxy logs and browser history
# keep it; POST /create takes it in the body.
@router.get("/create", deprecated=True)
async def create_balance(
    initial_balance_token: str,
    validity_date: int | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await _create_balance(
        initial_balance_token,
        validity_date,
        session,
    )


@router.get("/info")
async def wallet_info(
    key: ApiKey = Depends(get_key_from_header),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await get_balance_info(key, session)


class TopupRequest(BaseModel):
    cashu_token: str


class TopupStatusRequest(BaseModel):
    cashu_token: str = Field(max_length=64 * 1024)


async def _topup_status_requester(
    authorization: Annotated[str | None, Header()] = None,
    x_cashu: Annotated[str | None, Header()] = None,
) -> str:
    """The key hash the caller is asking on behalf of, or a refusal.

    Deliberately not ``get_key_from_header``: that redeems a first-use ``cashu``
    credential (a money movement), rejects a rotated one, and would let a status
    probe touch key state. This dependency only hashes what the caller
    presented, so it cannot create, redeem, prune or invalidate anything and
    needs no database session.

    The hash is used as the ledger scope. Possession of ``sk-<hash>`` *is* the
    credential, so a key whose row was pruned can still be answered for
    deposits it made; and a caller who presents some other credential simply
    matches no deposit of theirs, which is the same ``not_seen`` a miss gets.
    """
    bearer: str | None = None
    if authorization and authorization.startswith("Bearer "):
        bearer = authorization[7:]
    for credential in (bearer, x_cashu):
        if not credential:
            continue
        if credential.startswith("sk-"):
            return credential[3:]
        if credential.startswith("cashu"):
            # Bounded before hashing: reachable pre-authentication.
            if len(credential) > 12 * 1024:
                break
            return hashlib.sha256(credential.encode()).hexdigest()
        break
    raise HTTPException(
        status_code=401,
        detail={
            "error": {
                "message": "Present the API key or Cashu token that made the deposit.",
                "type": "invalid_request_error",
                "code": "missing_api_key",
            }
        },
    )


def _error_chain(error: BaseException) -> list[dict[str, str]]:
    chain: list[dict[str, str]] = []
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append({"type": type(current).__name__, "message": str(current)})
        current = current.__cause__ or current.__context__
    return chain


@router.post("/topup")
async def topup_wallet_endpoint(
    cashu_token: str | None = None,
    topup_request: TopupRequest | None = None,
    key: ApiKey = Depends(get_key_from_header),
    session: AsyncSession = Depends(get_session),
) -> dict[str, int | str]:
    billing_key = key

    if topup_request is not None:
        cashu_token = topup_request.cashu_token
    if cashu_token is None:
        raise HTTPException(status_code=400, detail="A cashu_token is required.")

    cashu_token = cashu_token.replace("\n", "").replace("\r", "").replace("\t", "")
    if len(cashu_token) < 10 or "cashu" not in cashu_token:
        raise HTTPException(status_code=400, detail="Invalid token format")

    source_mint = token_mint_url(cashu_token, "unknown")
    logger.info(
        "Cashu wallet top-up started",
        extra={
            "event": "cashu_topup_started",
            "source_mint": source_mint,
            "trusted_mints": settings.cashu_mints,
            "key_hash": billing_key.hashed_key[:8],
        },
    )
    response: dict[str, int | str] = {}
    try:
        if source_mint != "unknown" and not is_trusted_source_mint(source_mint):
            # Top-up is the only entry point that swaps: the caller is already
            # waiting on a long operation here, unlike bearer auth or X-Cashu.
            # The swap uses its own sessions and eventually takes the wallet.
            await session.commit()
            swap_result = await swap_in_and_credit(cashu_token, billing_key, session)
            amount_msats = swap_result.credited_msats
            if swap_result.change_token:
                response.update(
                    change_token=swap_result.change_token,
                    change_amount=swap_result.change_amount,
                    change_unit=str(swap_result.change_unit),
                )
        else:
            # A retry of a deposit this key already made is answered from the
            # ledger. Without this the mint refuses the token as already spent,
            # and the caller cannot tell that from "never credited". Checked
            # here rather than inside credit_balance: that function's job is
            # redemption, and reporting the deposit is this endpoint's.
            replayed = await known_credit(cashu_token, billing_key, session)
            if replayed is not None:
                logger.info(
                    "Cashu wallet top-up replayed from the ledger",
                    extra={
                        "event": "cashu_topup_replayed",
                        "source_mint": source_mint,
                        "credited_msats": replayed,
                        "key_hash": billing_key.hashed_key[:8],
                    },
                )
                response["msats"] = replayed
                return response
            # Return the auth/replay connection before waiting for the wallet.
            await session.commit()
            amount_msats = await credit_balance(cashu_token, billing_key, session)
    except Exception as e:
        # Shared taxonomy so top-up matches the bearer/X-Cashu paths (503 for an
        # unreachable mint, 422 for fee/swap failures, 400 for token faults).
        classified = classify_redemption_error(e)
        if classified is None:
            logger.error(
                "Cashu wallet top-up failed with an unhandled error",
                extra={
                    "event": "cashu_topup_failed",
                    "source_mint": source_mint,
                    "trusted_mints": settings.cashu_mints,
                    "error_chain": _error_chain(e),
                },
            )
            raise redemption_error_to_http_exception(e)
        error_type, status_code, message, error_code = classified
        logger.warning(
            "Cashu wallet top-up failed",
            extra={
                "event": "cashu_topup_failed",
                "source_mint": source_mint,
                "trusted_mints": settings.cashu_mints,
                "status_code": status_code,
                "error_type": error_type,
                "error_code": error_code,
                "error_chain": _error_chain(e),
            },
        )
        raise redemption_error_to_http_exception(e)

    logger.info(
        "Cashu wallet top-up completed",
        extra={
            "event": "cashu_topup_completed",
            "source_mint": source_mint,
            "credited_msats": amount_msats,
            "key_hash": billing_key.hashed_key[:8],
        },
    )
    response["msats"] = amount_msats
    return response


@router.post("/topup/status")
async def topup_status_endpoint(
    status_request: TopupStatusRequest,
    requester_key_hash: str = Depends(_topup_status_requester),
) -> dict[str, str | int | None]:
    """Report whether this node credited this deposit, and to which key.

    Read-only: no proofs are touched, no balance moves, no journal or ledger row
    is written, and the mint is never contacted. A client that lost the
    response to ``POST /topup`` uses this to tell "credited" (settle locally,
    do not deposit again) from "no receipt yet" (keep the recovery state).

    It cannot tell the caller the token is safe to spend again. ``not_seen``
    means only that nothing is visible for *this* key now, which is also what an
    older node that stored this deposit under a random row id answers.

    Deliberately a separate route from ``POST /topup``: clients of the deposit
    endpoint treat any ``2xx`` as a settled deposit, so a ``202 pending`` there
    would silently clear guards on deployed SDKs.
    """
    status = await lookup_topup_status(status_request.cashu_token, requester_key_hash)
    return status.as_payload()


async def _lookup_key_no_create(
    bearer_value: str, session: AsyncSession
) -> tuple[ApiKey, int] | None:
    """Read the balance and claim watermark from a single database snapshot."""
    if bearer_value.startswith("sk-"):
        hashed = bearer_value[3:]
    elif bearer_value.startswith("cashu"):
        hashed = hashlib.sha256(bearer_value.encode()).hexdigest()
    else:
        return None
    result = await session.exec(
        select(ApiKey, refund.claim_watermark(hashed))
        .where(ApiKey.hashed_key == hashed)
        .execution_options(populate_existing=True)
    )
    row = result.one_or_none()
    return (row[0], row[1]) if row is not None else None


async def _get_persisted_api_key_refund(
    key: ApiKey, session: AsyncSession, token: str | None = None
) -> dict[str, str] | None:
    query = select(CashuTransaction).where(
        CashuTransaction.api_key_hashed_key == key.hashed_key,
        CashuTransaction.type == "out",
        CashuTransaction.source == "apikey",
    )
    if token is not None:
        query = query.where(CashuTransaction.token == token)
    result = await session.exec(query.order_by(col(CashuTransaction.created_at).desc()))
    refund = result.first()
    if refund is None:
        return None
    return await _collect_refund(session, refund)


async def _collect_refund(
    session: AsyncSession, out_tx: CashuTransaction
) -> dict[str, str]:
    if out_tx.swept:
        raise HTTPException(status_code=410, detail="Refund has been swept")
    # Collect only a token the refund sweeper has not claimed, or the
    # client could receive a token the node is spending.
    collected = await session.exec(  # type: ignore[call-overload]
        update(CashuTransaction)
        .where(
            col(CashuTransaction.id) == out_tx.id,
            col(CashuTransaction.swept) == False,  # noqa: E712
            col(CashuTransaction.sweep_started_at).is_(None),
        )
        .values(collected=True)
    )
    await session.commit()
    if not collected.rowcount:
        await session.refresh(out_tx)
        if out_tx.swept:
            raise HTTPException(status_code=410, detail="Refund has been swept")
        raise HTTPException(
            status_code=425,
            detail="Refund is pending; retry shortly.",
            headers={"Retry-After": "2"},
        )
    field = "sats" if out_tx.unit == "sat" else "msats"
    return {"token": out_tx.token, field: str(out_tx.amount)}


class RefundRequest(BaseModel):
    lightning_address: str | None = None


def _raise_unsettled_x_cashu_refund(in_tx: CashuTransaction) -> NoReturn:
    """Answer an X-Cashu refund claim for a payment with no stored refund."""
    state = in_tx.settlement
    if state == x_cashu_settlement.CHARGED:
        # token_already_spent tells clients to drop the original token.
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "message": "The payment was charged in full; no refund is owed.",
                    "type": "token_already_spent",
                    "code": "payment_fully_charged",
                },
                "payment_request_id": in_tx.request_id,
            },
        )
    now = int(time.time())
    age = now - (in_tx.settlement_at or in_tx.created_at)
    # A pending payment is refunded by recovery once its request is abandoned.
    stale = (
        state != x_cashu_settlement.PENDING
        and age > x_cashu_settlement.abandoned_after_seconds()
        and x_cashu_settlement.past_recovery_deadline(in_tx, now)
    )
    if state is None and stale:
        # Paid before settlement was tracked: the outcome is unknown.
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "message": "No refund was recorded for this payment; contact "
                    "the operator with this payment_request_id if one is owed.",
                    "type": "refund_unavailable",
                    "code": "refund_not_recorded",
                },
                "payment_request_id": in_tx.request_id,
            },
        )
    if state == x_cashu_settlement.FAILED or stale:
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "message": "The refund for this payment could not be completed; "
                    "contact the operator with this payment_request_id.",
                    "type": "refund_failed",
                    "code": "refund_unresolved",
                },
                "payment_request_id": in_tx.request_id,
            },
        )
    logger.debug(
        "refund_wallet_endpoint: refund pending",
        extra={"request_id": in_tx.request_id, "settlement": state},
    )
    raise HTTPException(
        status_code=425,
        detail="Refund is pending; retry shortly.",
        headers={"Retry-After": "2"},
    )


@router.post("/refund", response_model=None)
async def refund_wallet_endpoint(
    refund_request: RefundRequest | None = None,
    authorization: Annotated[str | None, Header()] = None,
    x_cashu: Annotated[str | None, Header()] = None,
    session: AsyncSession = Depends(get_session),
) -> JSONResponse | dict[str, str]:
    if x_cashu:
        # Find the "in" transaction by the original payment token
        in_tx_result = await session.exec(
            select(CashuTransaction).where(
                CashuTransaction.token == x_cashu,
                CashuTransaction.type == "in",
            )
        )
        in_tx = in_tx_result.first()
        if in_tx is None:
            raise HTTPException(status_code=404, detail="Refund not found")

        # Use the request_id to find the associated "out" (refund) transaction
        if in_tx.request_id is None:
            raise HTTPException(status_code=404, detail="Refund not found")

        out_tx_result = await session.exec(
            select(CashuTransaction).where(
                CashuTransaction.request_id == in_tx.request_id,
                CashuTransaction.type == "out",
            )
        )
        out_tx = out_tx_result.first()
        if out_tx is None:
            _raise_unsettled_x_cashu_refund(in_tx)
        body = await _collect_refund(session, out_tx)
        return JSONResponse(content=body, headers={"X-Cashu": out_tx.token})

    if authorization is None or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Invalid authorization. Use 'Bearer <cashu-token>' or 'Bearer <api-key>'",
        )

    bearer_value: str = authorization[7:]
    snapshot = await _lookup_key_no_create(bearer_value, session)
    if snapshot is None:
        raise HTTPException(
            status_code=401,
            detail={
                "error": {
                    "message": "Key not found. Deposit first via /v1/wallet/create before requesting a refund.",
                    "type": "invalid_request_error",
                    "code": "key_not_found",
                }
            },
        )

    key, previous = snapshot
    # Check for an open claim before any replay or destination lookup.
    if open_claim := await refund.latest_open(session, key):
        raise refund.refund_in_progress_error(open_claim)

    # A full reservation leaves zero available but still needs the lease check below.
    if not key.reserved_balance and key.balance <= 0:
        paid = await refund.latest_terminal(session, key)
        if paid and paid.status == "stuck":
            raise refund.refund_in_progress_error(paid)
        if paid and paid.method == "lightning":
            return refund.describe(paid)
        if paid and paid.token:
            # Match the ledger row to this claim's token, not the latest one.
            if persisted := await _get_persisted_api_key_refund(
                key, session, paid.token
            ):
                return persisted
            return refund.describe(paid)
        # Legacy payouts predate the claim row, so fall back to the ledger.
        if persisted := await _get_persisted_api_key_refund(key, session):
            return persisted
        if paid:
            return refund.describe(paid)

    if key.reserved_balance > 0:
        # Release only durable reservations old enough to be stale. A newer
        # request on the same aggregate balance must remain reserved.
        await release_stale_reservations(
            session,
            settings.stale_reservation_timeout_seconds,
            key_hash=key.hashed_key,
        )
        await session.refresh(key)
        if key.reserved_balance > 0:
            raise refund.refund_failure_error(
                "Cannot refund key. There are ongoing requests for this api key.",
                refund.REFUND_ONGOING_REQUESTS,
            )
        logger.warning(
            "refund_wallet_endpoint: released stale reservation before refund",
            extra={
                "key_hash": key.hashed_key[:8],
                "stale_timeout_seconds": settings.stale_reservation_timeout_seconds,
            },
        )

    remaining_balance_msats: int = key.total_balance
    unit = refund.refund_unit(key)
    remaining_balance = refund.amount_in_unit(remaining_balance_msats, unit)

    if remaining_balance_msats > 0 and remaining_balance <= 0:
        raise refund.refund_failure_error(
            "Balance too small to refund", refund.REFUND_BALANCE_TOO_SMALL
        )
    elif remaining_balance <= 0:
        raise refund.refund_failure_error(
            "No balance to refund", refund.REFUND_NO_BALANCE
        )

    requested = refund_request.lightning_address if refund_request else None
    destination = requested or key.refund_address
    if destination:
        # Stored addresses can rot too; reject before any balance is debited.
        # That server may be slow: do not keep a database connection meanwhile.
        await session.commit()
        await refund.validate_lightning_destination(destination)

    async with AsyncExitStack() as payout:
        claim = await refund.open_claim(
            session,
            key,
            method="lightning" if destination else "cashu",
            destination=destination,
            previous=previous,
            payout=payout,
        )
        return await refund.execute(session, claim, payout=payout)


@router.get("/history")
async def wallet_history(
    key: ApiKey = Depends(get_key_from_header),
    session: AsyncSession = Depends(get_session),
) -> dict[str, list[dict[str, str | int | bool | None]]]:
    result = await session.exec(
        select(CashuTransaction)
        .where(CashuTransaction.api_key_hashed_key == key.hashed_key)
        .order_by(col(CashuTransaction.created_at).desc())
    )
    transactions = result.all()
    return {
        "transactions": [
            {
                "id": tx.id,
                "type": tx.type,
                "source": tx.source,
                "amount": tx.amount,
                "unit": tx.unit,
                "mint_url": tx.mint_url,
                "created_at": tx.created_at,
                "collected": tx.collected,
                "swept": tx.swept,
            }
            for tx in transactions
        ]
    }


@router.post("/donate")
async def donate(token: str, ref: str | None = None) -> str:
    try:
        amount, unit, _ = await recieve_token(token)
        if ref:
            logger.info(
                "donation received", extra={"ref": ref, "amount": amount, "unit": unit}
            )
        return "Thanks!"
    except Exception:
        return "Invalid token."


@router.api_route(
    "/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE"],
    include_in_schema=False,
    response_model=None,
)
async def wallet_catch_all(path: str) -> NoReturn:
    raise HTTPException(
        status_code=404, detail="Not found check /docs for available endpoints"
    )


balance_router.include_router(lightning_router, include_in_schema=False)
balance_router.include_router(router)

deprecated_wallet_router = APIRouter(prefix="/v1/wallet", include_in_schema=False)
deprecated_wallet_router.include_router(router)
