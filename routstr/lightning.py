import asyncio
import hashlib
import math
import re
import secrets
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncGenerator

import httpx
from cashu.core.base import MintQuoteState
from cashu.core.errors import CashuError
from cashu.core.nuts import nut20
from cashu.core.split import amount_split
from cashu.wallet.crud import (
    bump_secret_derivation,
    get_bolt11_mint_quote,
    update_proof,
)
from cashu.wallet.v1_api import LedgerAPI
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import col, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from .core.db import (
    INVOICE_EXPIRY_GRACE_SECONDS,
    ApiKey,
    LightningInvoice,
    create_session,
    get_session,
)
from .core.logging import get_logger
from .core.settings import settings
from .mint import (
    MintCooldownError,
    MintError,
    fail_fast_mint_operations,
    is_mint_rate_limited,
    mint_cooldown_remaining,
    run_mint_operation,
)
from .wallet import (
    MintConnectionError,
    _wallet_mint_load_errors,
    get_wallet,
    is_mint_connection_error,
    wallet_operation_guard,
)

logger = get_logger(__name__)

lightning_router = APIRouter(prefix="/lightning")
v2_lightning_router = APIRouter(prefix="/v2/lightning")


# Avoid duplicate work within one process. Cross-process settlement is fenced
# by claiming a paid quote before minting and by the final conditional update.
@dataclass
class _InvoiceLockEntry:
    lock: asyncio.Lock
    users: int = 0


_invoice_settlement_locks: dict[str, _InvoiceLockEntry] = {}


@asynccontextmanager
async def _invoice_settlement_lock(invoice_id: str) -> AsyncGenerator[None, None]:
    """Serialize one invoice and remove its lock after the last waiter leaves."""

    entry = _invoice_settlement_locks.get(invoice_id)
    if entry is None:
        entry = _InvoiceLockEntry(asyncio.Lock())
        _invoice_settlement_locks[invoice_id] = entry
    entry.users += 1
    try:
        async with entry.lock:
            yield
    finally:
        entry.users -= 1
        if entry.users == 0 and _invoice_settlement_locks.get(invoice_id) is entry:
            del _invoice_settlement_locks[invoice_id]


@dataclass(frozen=True)
class _InvoiceSettlement:
    id: str
    payment_hash: str
    amount_sats: int
    purpose: str
    api_key_hash: str | None
    mint_url: str | None
    validity_date: int | None
    mint_keyset_id: str | None
    mint_counter: int | None
    mint_outputs: int | None

    @classmethod
    def from_invoice(cls, invoice: LightningInvoice) -> "_InvoiceSettlement":
        return cls(
            id=invoice.id,
            payment_hash=invoice.payment_hash,
            amount_sats=invoice.amount_sats,
            purpose=invoice.purpose,
            api_key_hash=invoice.api_key_hash,
            mint_url=invoice.mint_url,
            validity_date=invoice.validity_date,
            mint_keyset_id=invoice.mint_keyset_id,
            mint_counter=invoice.mint_counter,
            mint_outputs=invoice.mint_outputs,
        )


def _publish_invoice_value(invoice: LightningInvoice, key: str, value: Any) -> None:
    """Update a caller view without marking a mapped object dirty."""
    try:
        set_committed_value(invoice, key, value)
    except AttributeError:
        setattr(invoice, key, value)


class InvoiceCreateRequest(BaseModel):
    amount_sats: int = Field(gt=0, le=1_000_000, description="Amount in satoshis")
    purpose: str = Field(
        default="create",
        description="create or topup",
        pattern="^(create|topup)$",
    )
    api_key: str | None = Field(
        default=None,
        description="Deprecated: legacy field for topup. Prefer Authorization header.",
    )
    validity_date: int | None = Field(default=None)


def _extract_bearer_api_key(authorization: str | None) -> str | None:
    if not authorization:
        return None
    token = authorization.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token or None


class InvoiceCreateResponse(BaseModel):
    invoice_id: str
    bolt11: str
    amount_sats: int
    expires_at: int
    payment_hash: str


class InvoiceStatusResponse(BaseModel):
    status: str
    api_key: str | None = None
    amount_sats: int
    paid_at: int | None = None
    created_at: int
    expires_at: int


_SETTLEABLE_INVOICE_STATUSES = ("pending", "settlement_pending", "expired")


def _within_settlement_window(invoice: LightningInvoice, now: int) -> bool:
    if invoice.status not in _SETTLEABLE_INVOICE_STATUSES:
        return False
    if invoice.status != "expired":
        return True
    return now < invoice.expires_at + INVOICE_EXPIRY_GRACE_SECONDS


class InvoiceRecoverRequest(BaseModel):
    bolt11: str = Field(description="BOLT11 invoice string")


def _trusted_mint_candidates() -> list[str]:
    return [
        mint
        for mint in dict.fromkeys([settings.primary_mint, *settings.cashu_mints])
        if mint
    ]


async def _request_mint_with_fallback(
    amount_sats: int,
    *,
    allowed_mints: list[str] | None = None,
) -> tuple[str, str, str]:
    """Request a quote, falling back only among the allowed trusted mints.

    Guards against amount_sats <= 0: the cashu library's PostMintQuoteRequest
    enforces ``amount > 0`` (Pydantic Field(gt=0)), so passing 0 raises a
    cryptic validation error deep in the stack.  Fail fast with context.
    """
    if amount_sats <= 0:
        raise ValueError(
            f"generate_lightning_invoice: amount_sats must be > 0, got {amount_sats}."
        )
    tried: list[str] = []
    trusted = _trusted_mint_candidates()
    if allowed_mints:
        # Persisted mint preferences (e.g. an API key's refund_mint_url) must
        # not outlive the operator's trusted-mint configuration.
        candidates = [m for m in dict.fromkeys(allowed_mints) if m in trusted]
        if not candidates:
            logger.warning(
                "Requested mints are no longer trusted; falling back to "
                "configured mints",
                extra={
                    "requested_mints": list(dict.fromkeys(allowed_mints)),
                    "op_name": "request_mint_invoice",
                },
            )
            candidates = trusted
    else:
        candidates = trusted
    all_rate_limited = bool(candidates)
    # Any mint that may recover makes the outcome retryable, whatever the order.
    saw_retryable = False
    last_mint_error: Exception | None = None
    for mint_url in candidates:
        cooldown = mint_cooldown_remaining(mint_url)
        if cooldown > 0:
            saw_retryable = True
            tried.append(f"{mint_url}: cooling down")
            logger.info(
                "Skipping mint during cooldown",
                extra={
                    "mint_url": mint_url,
                    "cooldown_seconds": round(cooldown, 2),
                    "op_name": "request_mint_invoice",
                },
            )
            continue
        try:
            wallet = await get_wallet(
                mint_url,
                "sat",
                retry_on_rate_limit=False,
                load_proofs=False,
            )
            quote = await run_mint_operation(
                lambda: wallet.request_mint(amount_sats),
                op_name="request_mint_invoice",
                mint_url=mint_url,
                # Quote creation is unsafe to retry without idempotency.
                retry_timeouts=False,
                retry_on_rate_limit=False,
            )
            return quote.request, quote.quote, mint_url
        except Exception as e:
            tried.append(f"{mint_url}: {type(e).__name__}")
            rate_limited = is_mint_rate_limited(e)
            transport = is_mint_connection_error(e)
            # get_wallet caches a load failure the mint answered; anything else
            # it raises (e.g. a locked wallet DB) is local and must not fall back.
            load_error = _wallet_mint_load_errors.get(f"{mint_url}_sat")
            if not (
                rate_limited
                or transport
                or (load_error is not None and load_error[1] is e)
                or isinstance(e, (MintError, CashuError, httpx.HTTPStatusError))
            ):
                raise
            if not rate_limited:
                all_rate_limited = False
            if rate_limited or transport:
                saw_retryable = True
            else:
                last_mint_error = e
            logger.warning(
                "request_mint failed, trying fallback mint",
                extra={
                    "failed_mint": mint_url,
                    "error": str(e),
                    "error_type": type(e).__name__,
                    "tried": tried,
                },
            )
            continue
    if all_rate_limited:
        slowest = max(candidates, key=mint_cooldown_remaining)
        raise MintCooldownError(slowest, mint_cooldown_remaining(slowest))
    if last_mint_error is not None and not saw_retryable:
        raise last_mint_error
    raise MintConnectionError(f"All mints failed for request_mint: {tried}")


async def generate_lightning_invoice(
    amount_sats: int,
    description: str,
    *,
    allowed_mints: list[str] | None = None,
) -> tuple[str, str, str]:
    bolt11, payment_hash, mint_url = await _request_mint_with_fallback(
        amount_sats, allowed_mints=allowed_mints
    )
    return bolt11, payment_hash, mint_url


def generate_invoice_id() -> str:
    return secrets.token_urlsafe(16)


def _uses_v2_errors(request: Request) -> bool:
    return request.scope["path"].startswith("/v2/lightning/")


def _invoice_error(
    status_code: int,
    message: str,
    error_type: str,
    code: str,
    *,
    structured: bool,
    legacy_message: str | None = None,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    """Build either the legacy string detail or the v2 typed envelope."""
    detail: str | dict[str, dict[str, str]]
    if structured:
        detail = {"error": {"message": message, "type": error_type, "code": code}}
    else:
        detail = legacy_message or message
    return HTTPException(status_code=status_code, detail=detail, headers=headers)


def _mint_retry_after(error: BaseException) -> int | None:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, MintCooldownError):
            return math.ceil(current.retry_after_seconds)
        current = current.__cause__ or current.__context__
    return None


def _invoice_creation_error(error: Exception, *, structured: bool) -> HTTPException:
    """Map an invoice-creation failure without changing legacy endpoint behavior."""
    if not structured:
        return HTTPException(
            status_code=500, detail="Failed to create Lightning invoice"
        )
    if is_mint_rate_limited(error):
        retry_after = _mint_retry_after(error)
        return _invoice_error(
            503,
            "Cashu mint rate-limited; retry after cooldown",
            "mint_rate_limited",
            "lightning_mint_rate_limited",
            structured=True,
            headers={"Retry-After": str(retry_after)} if retry_after else None,
        )
    if is_mint_connection_error(error):
        return _invoice_error(
            503,
            "Cashu mint is unreachable; no Lightning quote could be requested",
            "mint_unreachable",
            "lightning_mint_unreachable",
            structured=True,
        )
    return _invoice_error(
        500,
        "Failed to create Lightning invoice",
        "api_error",
        "invoice_creation_failed",
        structured=True,
    )


@v2_lightning_router.post("/invoice", response_model=InvoiceCreateResponse)
@lightning_router.post("/invoice", response_model=InvoiceCreateResponse)
async def create_invoice(
    request: InvoiceCreateRequest,
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
    structured_errors: bool = Depends(_uses_v2_errors),
) -> InvoiceCreateResponse:
    structured_errors = structured_errors is True
    api_key_token = _extract_bearer_api_key(authorization) or request.api_key
    topup_api_key: ApiKey | None = None

    if request.purpose == "topup":
        if not api_key_token:
            raise _invoice_error(
                401,
                "Authorization bearer api key is required for topup",
                "invalid_request_error",
                "topup_authorization_required",
                structured=structured_errors,
            )
        if not api_key_token.startswith("sk-"):
            raise _invoice_error(
                400,
                "Invalid API key format. Expected an 'sk-...' API key.",
                "invalid_request_error",
                "topup_invalid_api_key_format",
                structured=structured_errors,
                legacy_message="Invalid API key format",
            )

        topup_api_key = await session.get(ApiKey, api_key_token[3:])
        if not topup_api_key:
            raise _invoice_error(
                404,
                "API key not found",
                "invalid_request_error",
                "topup_api_key_not_found",
                structured=structured_errors,
            )

    try:
        description = f"Routstr {request.purpose} {request.amount_sats} sats"
        allowed_mints = None
        if request.purpose == "topup":
            assert topup_api_key is not None
            # Prefer the key's mint, fall back to any trusted one. The key keeps
            # its refund mint either way, as with a cashu top-up from another
            # trusted mint; payouts bound owner surplus by total liability too.
            allowed_mints = [
                topup_api_key.refund_mint_url or settings.primary_mint,
                *_trusted_mint_candidates(),
            ]
        bolt11, payment_hash, mint_url = await generate_lightning_invoice(
            request.amount_sats, description, allowed_mints=allowed_mints
        )

        invoice_id = generate_invoice_id()
        expires_at = int(time.time()) + 3600  # 1 hour expiry

        invoice = LightningInvoice(
            id=invoice_id,
            bolt11=bolt11,
            amount_sats=request.amount_sats,
            description=description,
            payment_hash=payment_hash,
            status="pending",
            api_key_hash=api_key_token[3:] if api_key_token else None,
            purpose=request.purpose,
            mint_url=mint_url,
            validity_date=request.validity_date,
            expires_at=expires_at,
        )

        session.add(invoice)
        await session.commit()

        logger.info(
            "Lightning invoice created",
            extra={
                "invoice_id": invoice_id,
                "amount_sats": request.amount_sats,
                "purpose": request.purpose,
                "expires_at": expires_at,
            },
        )

        return InvoiceCreateResponse(
            invoice_id=invoice_id,
            bolt11=bolt11,
            amount_sats=request.amount_sats,
            expires_at=expires_at,
            payment_hash=payment_hash,
        )

    except Exception as e:
        logger.error(f"Failed to create Lightning invoice: {e}")
        raise _invoice_creation_error(e, structured=structured_errors)


@v2_lightning_router.get(
    "/invoice/{invoice_id}/status", response_model=InvoiceStatusResponse
)
@lightning_router.get(
    "/invoice/{invoice_id}/status", response_model=InvoiceStatusResponse
)
async def get_invoice_status(
    invoice_id: str,
    session: AsyncSession = Depends(get_session),
    structured_errors: bool = Depends(_uses_v2_errors),
) -> InvoiceStatusResponse:
    invoice = await session.get(LightningInvoice, invoice_id)
    # Payout rows (direction="out") are operator history, never user invoices.
    if not invoice or invoice.direction != "in":
        raise _invoice_error(
            404,
            "Invoice not found",
            "invalid_request_error",
            "invoice_not_found",
            structured=structured_errors is True,
        )

    definitively_unpaid = False
    if _within_settlement_window(invoice, int(time.time())):
        definitively_unpaid = await check_invoice_payment(invoice, session)
    await _expire_invoice_if_authoritatively_unpaid(
        invoice, session, definitively_unpaid
    )

    api_key = None
    if invoice.status == "paid" and invoice.purpose == "create":
        if invoice.api_key_hash:
            api_key = f"sk-{invoice.api_key_hash}"

    return InvoiceStatusResponse(
        status=invoice.status,
        api_key=api_key,
        amount_sats=invoice.amount_sats,
        paid_at=invoice.paid_at,
        created_at=invoice.created_at,
        expires_at=invoice.expires_at,
    )


@v2_lightning_router.post("/recover", response_model=InvoiceStatusResponse)
@lightning_router.post("/recover", response_model=InvoiceStatusResponse)
async def recover_invoice(
    request: InvoiceRecoverRequest,
    session: AsyncSession = Depends(get_session),
    structured_errors: bool = Depends(_uses_v2_errors),
) -> InvoiceStatusResponse:
    result = await session.exec(
        select(LightningInvoice)
        .where(LightningInvoice.bolt11 == request.bolt11)
        .where(col(LightningInvoice.direction) == "in")
    )
    invoice = result.first()

    if not invoice:
        raise _invoice_error(
            404,
            "Invoice not found",
            "invalid_request_error",
            "invoice_not_found",
            structured=structured_errors is True,
        )

    # Recovery is the last remedy for a payment we never observed, so it ignores
    # the grace window. Holding the bolt11 already proves the caller owns it.
    definitively_unpaid = False
    if invoice.status in _SETTLEABLE_INVOICE_STATUSES:
        definitively_unpaid = await check_invoice_payment(invoice, session)
    await _expire_invoice_if_authoritatively_unpaid(
        invoice, session, definitively_unpaid
    )

    api_key = None
    if invoice.status == "paid":
        if invoice.purpose == "create" and invoice.api_key_hash:
            api_key = f"sk-{invoice.api_key_hash}"

    return InvoiceStatusResponse(
        status=invoice.status,
        api_key=api_key,
        amount_sats=invoice.amount_sats,
        paid_at=invoice.paid_at,
        created_at=invoice.created_at,
        expires_at=invoice.expires_at,
    )


async def _claim_paid_invoice_for_settlement(
    invoice: LightningInvoice,
    caller_session: AsyncSession,
    observed_status: str,
) -> bool:
    """Claim an authoritative paid quote before consuming it at the mint."""
    if observed_status == "settlement_pending":
        return True
    if observed_status not in ("pending", "expired"):
        await _reload_invoice_view(invoice, caller_session)
        return False

    async with create_session() as claim_session:
        claim = await claim_session.exec(  # type: ignore[call-overload]
            update(LightningInvoice)
            .where(
                col(LightningInvoice.id) == invoice.id,
                col(LightningInvoice.status).in_(("pending", "expired")),
            )
            .values(status="settlement_pending")
            .execution_options(synchronize_session=False)
        )
        await claim_session.commit()

    if claim.rowcount != 1:
        await _reload_invoice_view(invoice, caller_session)
        return False

    _publish_invoice_value(invoice, "status", "settlement_pending")
    return True


async def check_invoice_payment(
    invoice: LightningInvoice, session: AsyncSession
) -> bool:
    """Settle an invoice and report whether its quote is definitively unpaid.

    False covers paid, pending, and ambiguous transport/DB outcomes so callers
    never expire a quote merely because reconciliation could not complete.

    Anyone can poll an unpaid invoice, so a poll holds neither the wallet nor a
    database connection until the mint says the quote is paid.
    """
    await session.commit()
    async with (
        _invoice_settlement_lock(invoice.id),
        fail_fast_mint_operations(),
        AsyncExitStack() as settling,
    ):
        minted = False
        payment_confirmed = False
        try:
            # Snapshot the row and end the caller's read transaction before any
            # potentially slow mint I/O. All final DB mutations use owned,
            # short-lived sessions below.
            await session.refresh(invoice)
            if invoice.status not in _SETTLEABLE_INVOICE_STATUSES:
                await session.commit()
                return False
            observed_status = invoice.status
            settlement = _InvoiceSettlement.from_invoice(invoice)
            await session.commit()

            mint_url = settlement.mint_url or settings.primary_mint
            wallet = await get_wallet(mint_url, "sat", load_proofs=False)
            try:
                # Polls ask a mint one by one: its other requests are for deposits.
                async with _invoice_settlement_lock(mint_url):
                    mint_status = await run_mint_operation(
                        lambda: wallet.get_mint_quote(settlement.payment_hash),
                        op_name="get_mint_quote",
                        mint_url=mint_url,
                    )
            except Exception as error:
                if not _is_quote_not_found(error):
                    raise
                logger.info(
                    "Invoice quote no longer exists at mint, treating as unpaid",
                    extra={"invoice_id": invoice.id, "error": str(error)},
                )
                return True
            state = getattr(mint_status, "state", None)
            # Only this node's own recorded mint call can make a claimed row ISSUED.
            if not mint_status.paid and not (
                state == MintQuoteState.issued
                and observed_status == "settlement_pending"
                and settlement.mint_counter is not None
            ):
                return state == MintQuoteState.unpaid
            payment_confirmed = True

            await settling.enter_async_context(wallet_operation_guard())
            # Another worker may have settled it, or begun to, while this one waited.
            await session.refresh(invoice)
            await session.commit()
            if (
                invoice.status not in _SETTLEABLE_INVOICE_STATUSES
                or invoice.mint_counter != settlement.mint_counter
            ):
                return False
            observed_status = invoice.status
            settlement = _InvoiceSettlement.from_invoice(invoice)

            # Fence expiry and other workers before consuming the paid quote.
            # If a concurrent expiry/finalization won, this worker must not mint.
            if not await _claim_paid_invoice_for_settlement(
                invoice, session, observed_status
            ):
                return False

            # Reject a paid top-up whose target was pruned before redeeming its
            # single-use quote. The validation session is closed before mint I/O.
            if settlement.purpose == "topup":
                if not settlement.api_key_hash:
                    raise ValueError("No API key associated with topup invoice")
                async with create_session() as validation_session:
                    target = await validation_session.get(
                        ApiKey, settlement.api_key_hash
                    )
                    if target is None:
                        terminal = await validation_session.exec(  # type: ignore[call-overload]
                            update(LightningInvoice)
                            .where(
                                col(LightningInvoice.id) == settlement.id,
                                col(LightningInvoice.status).in_(
                                    _SETTLEABLE_INVOICE_STATUSES
                                ),
                            )
                            .values(status="reconciliation_required")
                        )
                        await validation_session.commit()
                        if terminal.rowcount == 1:
                            _publish_invoice_value(
                                invoice, "status", "reconciliation_required"
                            )
                        else:
                            await _reload_invoice_view(invoice, session)
                        logger.critical(
                            "Paid topup invoice target API key was not found; reconciliation required",
                            extra={"invoice_id": settlement.id},
                        )
                        return False

            # Quote-linked proof verification makes an ambiguous mint response
            # retryable without crediting unrelated wallet balance growth.
            await _mint_invoice_quote(
                wallet, settlement, issued=state == MintQuoteState.issued
            )
            minted = True

            paid_at = int(time.time())
            async with create_session() as finalization_session:
                settled, api_key_hash = await _finalize_invoice_settlement(
                    settlement, finalization_session, paid_at
                )
            if not settled:
                await _reload_invoice_view(invoice, session)
                return False

            _publish_invoice_value(invoice, "status", "paid")
            _publish_invoice_value(invoice, "paid_at", paid_at)
            _publish_invoice_value(invoice, "api_key_hash", api_key_hash)
            logger.info(
                "Lightning invoice paid",
                extra={
                    "invoice_id": settlement.id,
                    "amount_sats": settlement.amount_sats,
                    "purpose": settlement.purpose,
                    "api_key_hash": api_key_hash[:8] + "..." if api_key_hash else None,
                },
            )
            return False
        except BaseException as error:
            # Never roll back the caller-owned session: doing so expires invoice
            # and sibling ORM objects. Owned sessions roll themselves back.
            if payment_confirmed and invoice.status != "settlement_pending":
                try:
                    async with create_session() as state_session:
                        pending = await state_session.exec(  # type: ignore[call-overload]
                            update(LightningInvoice)
                            .where(
                                col(LightningInvoice.id) == invoice.id,
                                col(LightningInvoice.status).in_(
                                    _SETTLEABLE_INVOICE_STATUSES
                                ),
                            )
                            .values(status="settlement_pending")
                        )
                        await state_session.commit()
                    if pending.rowcount == 1:
                        _publish_invoice_value(invoice, "status", "settlement_pending")
                except Exception as state_error:
                    logger.critical(
                        "Paid invoice reconciliation state could not be persisted",
                        extra={"invoice_id": invoice.id, "error": str(state_error)},
                    )
            if minted:
                logger.critical(
                    "Invoice mint succeeded but DB finalization failed; reconciliation required",
                    extra={"invoice_id": invoice.id, "purpose": invoice.purpose},
                )
            try:
                await _reload_invoice_view(invoice, session)
            except Exception:
                pass
            if not isinstance(error, Exception):
                raise
            logger.error(f"Failed to check invoice payment: {error}")
            return False


def _is_quote_not_found(error: BaseException) -> bool:
    """Check if the error indicates the mint no longer has this quote.

    ``Unknown quote`` is definitive on wording alone and its numeric code varies
    between mints. ``quote not found`` needs ``Code: 0`` because some mints reuse
    that wording for ambiguous states.
    """
    message = str(error)
    if re.search(r"\bunknown\s+quote\b", message, re.IGNORECASE):
        return True
    return bool(
        re.search(r"\bquote\s+not\s+found\b", message, re.IGNORECASE)
        and re.search(r"\bcode\s*:?\s*0\b", message, re.IGNORECASE)
    )


def _invoice_quote_proof_amount(wallet: Any, quote_id: str) -> int:
    """Return spendable wallet value minted by one Lightning quote."""
    return sum(
        proof.amount
        for proof in wallet.proofs
        if proof.mint_id == quote_id and not proof.reserved
    )


async def _mint_invoice_quote(
    wallet: Any,
    invoice: LightningInvoice | _InvoiceSettlement,
    *,
    issued: bool = False,
) -> None:
    """Mint a paid quote, proving quote-linked outputs before DB credit."""
    await wallet.load_proofs(reload=True)
    if _invoice_quote_proof_amount(wallet, invoice.payment_hash) >= invoice.amount_sats:
        return
    outputs = await _invoice_outputs(wallet, invoice, issued=issued)
    if issued:
        # Proofs the wallet already spent no longer count as linked, but their
        # signatures still prove the mint issued this quote to these outputs.
        signed = await _link_invoice_outputs(wallet, invoice, *outputs)
        if signed >= invoice.amount_sats:
            return
    else:
        await _send_invoice_outputs(wallet, invoice, *outputs)
    linked = _invoice_quote_proof_amount(wallet, invoice.payment_hash)
    if linked < invoice.amount_sats:
        raise RuntimeError(
            f"Invoice quote-linked proofs total {linked} sats; "
            f"expected at least {invoice.amount_sats}"
        )


async def _invoice_outputs(
    wallet: Any, invoice: LightningInvoice | _InvoiceSettlement, *, issued: bool
) -> tuple[str, int, int]:
    """The keyset and counter range reserved for this quote's outputs.

    Every attempt sends the same outputs, and nothing else uses their counters,
    so any signature the mint gives for them belongs to this quote.
    """
    if (
        invoice.mint_keyset_id is not None
        and invoice.mint_counter is not None
        and invoice.mint_outputs
        and (issued or invoice.mint_keyset_id == wallet.keyset_id)
    ):
        return invoice.mint_keyset_id, invoice.mint_counter, invoice.mint_outputs
    keyset_id = wallet.keyset_id
    count = len(amount_split(invoice.amount_sats))
    counter = await bump_secret_derivation(db=wallet.db, keyset_id=keyset_id, by=count)
    async with create_session() as session:
        await session.exec(  # type: ignore[call-overload]
            update(LightningInvoice)
            .where(col(LightningInvoice.id) == invoice.id)
            .values(mint_keyset_id=keyset_id, mint_counter=counter, mint_outputs=count)
        )
        await session.commit()
    return keyset_id, counter, count


async def _send_invoice_outputs(
    wallet: Any,
    invoice: LightningInvoice | _InvoiceSettlement,
    keyset_id: str,
    counter: int,
    count: int,
) -> None:
    # Build the outputs from the reserved range instead of calling wallet.mint,
    # which derives them from the shared keyset counter.
    secrets_, rs, paths = await wallet.generate_secrets_from_to(
        counter, counter + count - 1, keyset_id=keyset_id
    )
    outputs, rs = wallet._construct_outputs(
        amount_split(invoice.amount_sats), secrets_, rs, keyset_id=keyset_id
    )
    quote = await get_bolt11_mint_quote(db=wallet.db, quote=invoice.payment_hash)
    signature = (
        nut20.sign_mint_quote(invoice.payment_hash, outputs, quote.privkey)
        if quote and quote.privkey
        else None
    )
    promises = await run_mint_operation(
        lambda: LedgerAPI.mint(wallet, outputs, invoice.payment_hash, signature),
        op_name=f"invoice_mint_{invoice.purpose}",
        mint_url=invoice.mint_url or settings.primary_mint,
        retry_timeouts=False,
    )
    proofs = await wallet._construct_proofs(promises, secrets_, rs, paths)
    async with wallet.db.connect() as conn:
        for proof in proofs:
            proof.mint_id = invoice.payment_hash
            await update_proof(proof, mint_id=invoice.payment_hash, conn=conn)
    await wallet.load_proofs(reload=True)


async def _link_invoice_outputs(
    wallet: Any,
    invoice: LightningInvoice | _InvoiceSettlement,
    keyset_id: str,
    counter: int,
    count: int,
) -> int:
    """Link the quote's outputs to it, restoring any the wallet did not store.

    Returns the value the mint signed across the range, spent proofs included.
    """
    secrets_, rs, paths = await wallet.generate_secrets_from_to(
        counter, counter + count - 1, keyset_id=keyset_id
    )
    stored = {proof.secret: proof.amount for proof in wallet.proofs}
    signed = sum(stored.get(secret, 0) for secret in secrets_)
    unstored = [
        (secret, r, path)
        for secret, r, path in zip(secrets_, rs, paths)
        if secret not in stored
    ]
    if unstored:
        missing_secrets = [secret for secret, _, _ in unstored]
        missing_rs = [r for _, r, _ in unstored]
        missing_paths = [path for _, _, path in unstored]
        outputs, _ = wallet._construct_outputs(
            [1] * len(unstored), missing_secrets, missing_rs, keyset_id=keyset_id
        )
        _, restored = await run_mint_operation(
            lambda: wallet.restore_promises(
                outputs, missing_secrets, missing_rs, missing_paths
            ),
            op_name="invoice_restore",
            mint_url=invoice.mint_url or settings.primary_mint,
        )
        signed += sum(proof.amount for proof in restored)
        if restored:
            await wallet.invalidate(restored, check_spendable=True)
        await wallet.load_proofs(reload=True)
    wanted = set(secrets_)
    async with wallet.db.connect() as conn:
        for proof in wallet.proofs:
            if proof.secret in wanted and not proof.mint_id:
                proof.mint_id = invoice.payment_hash
                await update_proof(proof, mint_id=invoice.payment_hash, conn=conn)
    return signed


def _invoice_api_key_hash(invoice: LightningInvoice | _InvoiceSettlement) -> str:
    dummy_token = f"invoice-{invoice.id}-{invoice.payment_hash}"
    return hashlib.sha256(dummy_token.encode()).hexdigest()


async def _create_api_key_record(
    invoice: LightningInvoice | _InvoiceSettlement, session: AsyncSession
) -> ApiKey:
    mint_url = invoice.mint_url or settings.primary_mint
    api_key = ApiKey(
        hashed_key=_invoice_api_key_hash(invoice),
        balance=invoice.amount_sats * 1000,
        refund_currency="sat",
        refund_mint_url=mint_url,
        validity_date=invoice.validity_date,
    )
    session.add(api_key)
    await session.flush()
    return api_key


async def _topup_api_key_record(
    invoice: LightningInvoice | _InvoiceSettlement, session: AsyncSession
) -> None:
    if not invoice.api_key_hash:
        raise ValueError("No API key associated with topup invoice")
    result = await session.exec(  # type: ignore[call-overload]
        update(ApiKey)
        .where(col(ApiKey.hashed_key) == invoice.api_key_hash)
        .values(balance=col(ApiKey.balance) + invoice.amount_sats * 1000)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        raise ValueError("Associated API key not found")


async def _finalize_invoice_settlement(
    invoice: _InvoiceSettlement, session: AsyncSession, paid_at: int
) -> tuple[bool, str | None]:
    """Atomically fence and apply one invoice credit in the provided owned session."""
    api_key_hash = (
        _invoice_api_key_hash(invoice)
        if invoice.purpose == "create"
        else invoice.api_key_hash
    )
    claim = await session.exec(  # type: ignore[call-overload]
        update(LightningInvoice)
        .where(col(LightningInvoice.id) == invoice.id)
        .where(col(LightningInvoice.status).in_(_SETTLEABLE_INVOICE_STATUSES))
        .values(status="paid", paid_at=paid_at, api_key_hash=api_key_hash)
        .execution_options(synchronize_session=False)
    )
    if claim.rowcount != 1:
        await session.rollback()
        return False, None

    if invoice.purpose == "create":
        await _create_api_key_record(invoice, session)
    elif invoice.purpose == "topup":
        await _topup_api_key_record(invoice, session)
    else:
        raise ValueError(f"Unsupported invoice purpose: {invoice.purpose}")
    await session.commit()
    return True, api_key_hash


async def _reload_invoice_view(
    invoice: LightningInvoice, _caller_session: AsyncSession
) -> None:
    """Publish committed invoice state without touching the caller transaction."""
    async with create_session() as reload_session:
        stored = await reload_session.get(LightningInvoice, invoice.id)
        if stored is None:
            return
        status = stored.status
        paid_at = stored.paid_at
        api_key_hash = stored.api_key_hash
        await reload_session.commit()
    _publish_invoice_value(invoice, "status", status)
    _publish_invoice_value(invoice, "paid_at", paid_at)
    _publish_invoice_value(invoice, "api_key_hash", api_key_hash)


async def _expire_invoice_if_authoritatively_unpaid(
    invoice: LightningInvoice,
    caller_session: AsyncSession,
    definitively_unpaid: bool,
) -> bool:
    """Expire one overdue unpaid invoice without overwriting concurrent settlement."""
    if (
        not definitively_unpaid
        or invoice.status != "pending"
        or int(time.time()) <= invoice.expires_at
    ):
        return False

    async with create_session() as expiry_session:
        expired = await expiry_session.exec(  # type: ignore[call-overload]
            update(LightningInvoice)
            .where(
                col(LightningInvoice.id) == invoice.id,
                col(LightningInvoice.status) == "pending",
            )
            .values(status="expired")
            .execution_options(synchronize_session=False)
        )
        await expiry_session.commit()

    if expired.rowcount == 1:
        _publish_invoice_value(invoice, "status", "expired")
        return True

    await _reload_invoice_view(invoice, caller_session)
    return False


async def _credit_topup_record(
    invoice: LightningInvoice | _InvoiceSettlement, session: AsyncSession
) -> None:
    await _topup_api_key_record(invoice, session)


# Nutshell mints throttle Lightning backend lookups to once per 10s per
# quote, so polling faster just burns the global request budget for nothing.
INVOICE_WATCH_INTERVAL_SECONDS = 10
INVOICE_WATCH_BATCH_LIMIT = 100
INVOICE_WATCH_CANDIDATE_LIMIT = 500
INVOICE_POLL_MAX_INTERVAL_SECONDS = 600
SETTLEMENT_POLL_MAX_INTERVAL_SECONDS = 60


def _invoice_poll_interval(age_seconds: int) -> int:
    """Older quotes rarely settle, and the mint request budget is per IP."""
    if age_seconds < 60:
        return 10
    if age_seconds < 300:
        return 30
    if age_seconds < 1800:
        return 120
    return INVOICE_POLL_MAX_INTERVAL_SECONDS


def _invoice_poll_due(
    invoice: LightningInvoice, now: int, prev_now: int, max_interval: int
) -> bool:
    """Whether the invoice's backoff interval elapsed between the two cycles."""
    if invoice.created_at > prev_now:
        return True
    age = now - invoice.created_at
    prev_age = prev_now - invoice.created_at
    interval = min(_invoice_poll_interval(age), max_interval)
    return age // interval != prev_age // interval


async def _expire_overdue_invoices(now: int) -> int:
    """A rate-limited mint must not stall expiry."""
    async with create_session() as expiry_session:
        expired = await expiry_session.exec(  # type: ignore[call-overload]
            update(LightningInvoice)
            .where(
                col(LightningInvoice.direction) == "in",
                col(LightningInvoice.status) == "pending",
                col(LightningInvoice.expires_at) < now,
            )
            .values(status="expired")
            .execution_options(synchronize_session=False)
        )
        await expiry_session.commit()
    return int(expired.rowcount)


async def _process_invoice_watch_batch(session: AsyncSession, prev_now: int) -> int:
    now = int(time.time())
    swept = await _expire_overdue_invoices(now)
    if swept:
        logger.info("Expired overdue invoices", extra={"invoice_count": swept})
    settling = await session.exec(
        select(LightningInvoice)
        .where(
            col(LightningInvoice.direction) == "in",
            col(LightningInvoice.status) == "settlement_pending",
        )
        .order_by(col(LightningInvoice.created_at))
        .limit(INVOICE_WATCH_BATCH_LIMIT // 2)
    )
    unpaid = await session.exec(
        select(LightningInvoice)
        .where(
            col(LightningInvoice.direction) == "in",
            col(LightningInvoice.status) == "pending",
            col(LightningInvoice.expires_at) >= now,
        )
        .order_by(col(LightningInvoice.created_at).desc())
        .limit(INVOICE_WATCH_CANDIDATE_LIMIT)
    )
    recoverable = await session.exec(
        select(LightningInvoice)
        .where(
            col(LightningInvoice.direction) == "in",
            col(LightningInvoice.status) == "expired",
            col(LightningInvoice.expires_at) > now - INVOICE_EXPIRY_GRACE_SECONDS,
        )
        .order_by(col(LightningInvoice.expires_at).desc())
        .limit(INVOICE_WATCH_CANDIDATE_LIMIT)
    )
    # The tail only ever consumes budget the first two groups left unused.
    due = [
        inv
        for inv in settling.all()
        if _invoice_poll_due(inv, now, prev_now, SETTLEMENT_POLL_MAX_INTERVAL_SECONDS)
    ]
    due += [
        inv
        for inv in unpaid.all()
        if _invoice_poll_due(inv, now, prev_now, INVOICE_POLL_MAX_INTERVAL_SECONDS)
    ]
    due += [
        inv
        for inv in recoverable.all()
        if _invoice_poll_due(inv, now, prev_now, INVOICE_POLL_MAX_INTERVAL_SECONDS)
    ]
    for invoice in due[:INVOICE_WATCH_BATCH_LIMIT]:
        try:
            await check_invoice_payment(invoice, session)
        except Exception as e:
            logger.error(
                "Invoice watcher failed for invoice",
                extra={"invoice_id": invoice.id, "error": str(e)},
            )
    return now


async def periodic_invoice_watcher() -> None:
    """Background task: detect paid Lightning invoices and credit balances."""
    prev_now = int(time.time()) - INVOICE_WATCH_INTERVAL_SECONDS
    while True:
        try:
            async with create_session() as session:
                prev_now = await _process_invoice_watch_batch(session, prev_now)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Invoice watcher loop error: {e}")

        await asyncio.sleep(INVOICE_WATCH_INTERVAL_SECONDS)
