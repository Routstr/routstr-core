import asyncio
import hashlib
import json
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, RootModel, field_validator
from pydantic.v1 import ValidationError as PydanticValidationError
from sqlalchemy import delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..nostr.analytics_runtime import analytics_status
from ..nostr.listing import ListingUnavailableError, rebroadcast_listing
from ..payment.models import (
    REQUIRED_PRICING_FIELDS,
    Model,
    _build_model_from_row,
    _row_to_model,
    list_models,
)
from ..payment.rates import BILLABLE_PRICING_FIELDS, coerce_rate
from ..proxy import get_candidates, refresh_model_maps, reinitialize_upstreams
from ..wallet import (
    InsufficientOwnerCashuBalance,
    get_cached_balances,
    reconcile_admin_withdrawals,
    send_token_from_owner_locked,
    token_mint_url,
    wallet_operation_guard,
    with_withdrawable_balances,
)
from . import vault
from .db import (
    AdminSession,
    ApiKey,
    CashuTransaction,
    CliToken,
    LightningInvoice,
    ModelPathRow,
    ModelRow,
    UpstreamProviderRow,
    create_session,
    get_secret,
    set_admin_password,
    set_nsec,
)
from .db import (
    store_cashu_transaction_with_retry as store_cashu_transaction,
)
from .exceptions import json_compliant
from .ledger_analytics import get_ledger_usage_dashboard
from .log_manager import log_manager
from .logging import get_logger
from .login_limiter import LoginLimiter, client_key
from .provider_slugs import allocate_unique_provider_slug
from .redaction import SECRET_PLACEHOLDER
from .settings import (
    SettingsConflictError,
    SettingsService,
    derive_npub_from_nsec,
    settings,
)

logger = get_logger(__name__)

admin_router = APIRouter(prefix="/admin", include_in_schema=False)

# Live sessions are rows in the shared ``admin_sessions`` table so that every
# worker honours a login and a logout. This dict is a seam for tests only: a
# per-process cache would keep accepting a token after another worker revoked it.
admin_sessions: dict[str, int] = {}
ADMIN_SESSION_DURATION = 3600


def _session_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# Usage analytics remain queryable up to 12 months.
MAX_USAGE_ANALYTICS_HOURS = 365 * 24


async def _refresh_provider_model_paths(upstream_provider_id: int) -> None:
    """Queue discovery sync without blocking the committed admin mutation."""
    from ..upstream.model_paths import schedule_model_paths_refresh_for_provider

    await schedule_model_paths_refresh_for_provider(upstream_provider_id)


async def require_admin_api(request: Request) -> None:
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=403, detail="Unauthorized")

    token = auth_header.split(" ", 1)[1]
    now_ts = int(datetime.now(timezone.utc).timestamp())

    # 1) Short-lived session token seeded by tests
    expiry = admin_sessions.get(token)
    if expiry and expiry > now_ts:
        return

    async with create_session() as session:
        # 2) Short-lived dashboard session (DB-backed, shared by all workers)
        stored = await session.get(AdminSession, _session_token_hash(token))
        if stored and stored.expires_at > now_ts:
            return

        # 3) Long-lived CLI token (DB-backed)
        result = await session.exec(select(CliToken).where(CliToken.token == token))
        cli_token = result.first()
        if cli_token and (
            cli_token.expires_at is None or cli_token.expires_at > now_ts
        ):
            cli_token.last_used_at = now_ts
            session.add(cli_token)
            await session.commit()
            return

    raise HTTPException(status_code=403, detail="Unauthorized")


@admin_router.get("/api/temporary-balances", dependencies=[Depends(require_admin_api)])
async def get_temporary_balances_api(
    request: Request,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    from sqlalchemy import case
    from sqlmodel import col, func

    filters = []
    if search:
        pattern = f"%{search}%"
        filters.append(
            col(ApiKey.hashed_key).ilike(pattern)
            | col(ApiKey.refund_address).ilike(pattern)
        )

    async with create_session() as session:
        base = select(ApiKey).where(*filters)

        count_result = await session.exec(
            select(func.count()).select_from(base.subquery())
        )
        total = count_result.one()

        # Aggregate totals across the whole search-filtered set, not just this page.
        balance_totals_result = await session.exec(
            select(
                func.coalesce(func.sum(ApiKey.balance), 0),
                func.coalesce(func.sum(ApiKey.reserved_balance), 0),
                func.coalesce(
                    func.sum(col(ApiKey.balance) - col(ApiKey.reserved_balance)), 0
                ),
            ).where(*filters)
        )
        (
            total_balance,
            total_reserved_balance,
            total_available_balance,
        ) = balance_totals_result.one()
        usage_totals_result = await session.exec(
            select(
                func.coalesce(func.sum(ApiKey.total_spent), 0),
                func.coalesce(func.sum(ApiKey.total_requests), 0),
            ).where(*filters)
        )
        total_spent, total_requests = usage_totals_result.one()

        # Latest created first; keys with no created_at (legacy rows) sort last.
        # Use an explicit CASE rather than relying on dialect NULL-ordering so
        # the behaviour is identical on SQLite and Postgres.
        stmt = (
            base.order_by(
                case((col(ApiKey.created_at).is_(None), 1), else_=0),
                col(ApiKey.created_at).desc(),
            )
            .offset(offset)
            .limit(limit)
        )
        result = await session.exec(stmt)
        api_keys = result.all()

    return {
        "balances": [
            {
                "hashed_key": key.hashed_key,
                "balance": key.balance,
                "reserved_balance": key.reserved_balance,
                "available_balance": key.total_balance,
                "total_spent": key.total_spent,
                "total_requests": key.total_requests,
                "refund_address": key.refund_address,
                "key_expiry_time": key.key_expiry_time,
                "validity_date": key.validity_date,
                "created_at": key.created_at,
            }
            for key in api_keys
        ],
        "total": total,
        # PostgreSQL SUM() over BIGINT returns NUMERIC, which asyncpg hands back
        # as Decimal and JSON-serializes as a string. Coerce so both backends
        # return ints.
        "totals": {
            "total_balance": int(total_balance),
            "total_reserved_balance": int(total_reserved_balance),
            "total_available_balance": int(total_available_balance),
            "total_spent": int(total_spent),
            "total_requests": int(total_requests),
        },
    }


class ApiKeyUpdate(BaseModel):
    validity_date: int | None = None


@admin_router.patch(
    "/api/apikeys/{hashed_key}", dependencies=[Depends(require_admin_api)]
)
async def update_apikey(
    request: Request, hashed_key: str, update: ApiKeyUpdate
) -> dict:
    async with create_session() as session:
        key = await session.get(ApiKey, hashed_key)
        if not key:
            raise HTTPException(status_code=404, detail="API key not found")

        if update.validity_date is not None:
            key.validity_date = update.validity_date

        session.add(key)
        await session.commit()
        await session.refresh(key)

    return {
        "hashed_key": key.hashed_key,
        "validity_date": key.validity_date,
    }


@admin_router.get("/api/balances", dependencies=[Depends(require_admin_api)])
async def get_balances_api(
    request: Request, refresh: bool = False
) -> list[dict[str, object]]:
    balance_details, _tw, _tu, _ow = await get_cached_balances(force_refresh=refresh)
    return [dict(d) for d in await with_withdrawable_balances(balance_details)]


@admin_router.get("/api/settings", dependencies=[Depends(require_admin_api)])
async def get_settings(request: Request) -> dict:
    data = settings.dict()
    if "upstream_api_key" in data:
        data["upstream_api_key"] = "[REDACTED]" if data["upstream_api_key"] else ""
    if "nsec" in data:
        data["nsec"] = "[REDACTED]" if data["nsec"] else ""
    if "confidential_sidecar_token" in data:
        data["confidential_sidecar_token"] = (
            "[REDACTED]" if data["confidential_sidecar_token"] else ""
        )
    return data


@admin_router.get(
    "/api/analytics-sharing/status", dependencies=[Depends(require_admin_api)]
)
async def get_analytics_sharing_status() -> dict[str, object]:
    return analytics_status()


class SettingsUpdate(RootModel[dict[str, object]]):
    pass


class PasswordUpdate(BaseModel):
    current_password: str
    new_password: str


@admin_router.patch("/api/settings", dependencies=[Depends(require_admin_api)])
async def update_settings(request: Request, update: SettingsUpdate) -> dict:
    # Secrets are not editable through the general settings endpoint; they have
    # dedicated rotation paths and never reach the settings blob.
    settings_data = update.root.copy()
    sensitive_fields = ["upstream_api_key", "nsec", "confidential_sidecar_token"]
    for field in sensitive_fields:
        if field in settings_data:
            del settings_data[field]

    try:
        async with create_session() as session:
            new_settings = await SettingsService.update(settings_data, session)
    except SettingsConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except PydanticValidationError as e:
        # Surface validation issues (e.g. non-positive payout amounts)
        # as a clean 400 instead of a 500.
        raise HTTPException(status_code=400, detail=e.errors()) from e
    data = new_settings.dict()
    if "upstream_api_key" in data:
        data["upstream_api_key"] = "[REDACTED]" if data["upstream_api_key"] else ""
    if "nsec" in data:
        data["nsec"] = "[REDACTED]" if data["nsec"] else ""
    if "confidential_sidecar_token" in data:
        data["confidential_sidecar_token"] = (
            "[REDACTED]" if data["confidential_sidecar_token"] else ""
        )
    return data


async def _verify_admin_password(password: str) -> bool:
    # Release the connection before waiting for a worker or running scrypt.
    async with create_session() as session:
        password_hash = (await get_secret(session)).admin_password_hash

    if not password_hash:
        raise HTTPException(status_code=500, detail="Admin password not configured")
    return await asyncio.to_thread(vault.verify_password, password, password_hash)


@admin_router.patch("/api/password", dependencies=[Depends(require_admin_api)])
async def update_password(request: Request, password_update: PasswordUpdate) -> dict:
    if not await _verify_admin_password(password_update.current_password):
        raise HTTPException(status_code=401, detail="Current password is incorrect")

    new_password = password_update.new_password.strip()
    if len(new_password) < vault.MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"New password must be at least {vault.MIN_PASSWORD_LENGTH} characters",
        )

    async with create_session() as session:
        await set_admin_password(session, new_password)

    return {"ok": True, "message": "Password updated successfully"}


class NsecUpdate(BaseModel):
    nsec: str


@admin_router.patch("/api/nsec", dependencies=[Depends(require_admin_api)])
async def update_nsec(request: Request, payload: NsecUpdate) -> dict[str, object]:
    # The node's Nostr identity is a secret: it is stored encrypted in the
    # Secret store, never in the settings blob, so it gets its own endpoint
    # rather than riding the general settings PATCH (which strips it). An empty
    # nsec clears the identity.
    nsec = payload.nsec.strip()
    npub = ""
    if nsec:
        derived = derive_npub_from_nsec(nsec)
        if not derived:
            raise HTTPException(status_code=400, detail="Invalid nsec")
        npub = derived

    async with create_session() as session:
        await set_nsec(session, nsec)

    # Reflect the change in the live runtime so Nostr signing/announcements pick
    # it up without a restart (mirrors what bootstrap_secrets sets at boot).
    settings.nsec = nsec
    settings.npub = npub
    return {"ok": True, "npub": npub}


@admin_router.post("/api/nostr/announce", dependencies=[Depends(require_admin_api)])
async def rebroadcast_provider_announcement() -> dict[str, object]:
    # Re-publish the kind 38421 provider announcement to every configured relay
    # now, instead of waiting for the daily re-announce (or signing it by hand
    # with the nsec outside the node).
    try:
        result = await rebroadcast_listing()
    except ListingUnavailableError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not result["published"]:
        raise HTTPException(
            status_code=502, detail="No relay accepted the announcement"
        )
    return {"ok": True, **result}


class AdminLoginRequest(BaseModel):
    password: str


MAX_CONCURRENT_LOGINS = 2
MAX_PENDING_LOGINS = 32
login_limiter = LoginLimiter()
_login_slots = asyncio.Semaphore(MAX_CONCURRENT_LOGINS)
_login_checks: set[asyncio.Task[bool]] = set()


async def _verify_login(password: str, address: str | None) -> bool:
    async with _login_slots:
        valid = await _verify_admin_password(password)
    login_limiter.record_result(address, valid)
    return valid


def _login_check_done(check: asyncio.Task[bool]) -> None:
    _login_checks.discard(check)
    if not check.cancelled():
        check.exception()  # The requesting task may already have disconnected.


@admin_router.post("/api/login")
async def admin_login(
    request: Request, payload: AdminLoginRequest
) -> dict[str, object]:
    address = client_key(request.client)
    retry_after = login_limiter.retry_after(address)
    if retry_after is not None:
        unit = "second" if retry_after == 1 else "seconds"
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed attempts. Try again in {retry_after} {unit}.",
            headers={"Retry-After": str(retry_after)},
        )
    if len(_login_checks) >= MAX_PENDING_LOGINS:
        raise HTTPException(
            status_code=429,
            detail="Login is busy. Try again in 1 second.",
            headers={"Retry-After": "1"},
        )

    # Count queued and running checks before any await. Cancelling a request
    # must not free capacity while its check is still pending.
    check = asyncio.create_task(_verify_login(payload.password, address))
    _login_checks.add(check)
    check.add_done_callback(_login_check_done)
    if not await asyncio.shield(check):
        raise HTTPException(status_code=401, detail="Invalid password")

    token = secrets.token_urlsafe(32)
    expiry_timestamp = (
        int(datetime.now(timezone.utc).timestamp()) + ADMIN_SESSION_DURATION
    )
    now_ts = int(datetime.now(timezone.utc).timestamp())
    async with create_session() as session:
        session.add(
            AdminSession(
                token_hash=_session_token_hash(token), expires_at=expiry_timestamp
            )
        )
        await session.exec(  # type: ignore[call-overload]
            delete(AdminSession).where(col(AdminSession.expires_at) <= now_ts)
        )
        await session.commit()

    expired_tokens = [t for t, exp in admin_sessions.items() if exp <= now_ts]
    for t in expired_tokens:
        del admin_sessions[t]

    return {"ok": True, "token": token, "expires_in": ADMIN_SESSION_DURATION}


@admin_router.post("/api/logout", dependencies=[Depends(require_admin_api)])
async def admin_logout(request: Request) -> dict[str, object]:
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1]
        admin_sessions.pop(token, None)
        async with create_session() as session:
            await session.exec(  # type: ignore[call-overload]
                delete(AdminSession).where(
                    col(AdminSession.token_hash) == _session_token_hash(token)
                )
            )
            await session.commit()

    return {"ok": True}


# ─── CLI Tokens (long-lived bearer tokens for CLI/agent use) ───


class CliTokenCreate(BaseModel):
    name: str
    expires_in_days: int | None = None


@admin_router.get("/api/cli-tokens", dependencies=[Depends(require_admin_api)])
async def list_cli_tokens() -> list[dict[str, object]]:
    async with create_session() as session:
        result = await session.exec(select(CliToken))
        tokens = result.all()
    return [
        {
            "id": t.id,
            "name": t.name,
            "token_preview": f"{t.token[:8]}...{t.token[-4:]}",
            "created_at": t.created_at,
            "last_used_at": t.last_used_at,
            "expires_at": t.expires_at,
        }
        for t in tokens
    ]


@admin_router.post("/api/cli-tokens", dependencies=[Depends(require_admin_api)])
async def create_cli_token(payload: CliTokenCreate) -> dict[str, object]:
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")

    raw_token = secrets.token_urlsafe(32)
    expires_at: int | None = None
    if payload.expires_in_days is not None and payload.expires_in_days > 0:
        expires_at = int(datetime.now(timezone.utc).timestamp()) + (
            payload.expires_in_days * 86400
        )

    async with create_session() as session:
        cli_token = CliToken(token=raw_token, name=name, expires_at=expires_at)
        session.add(cli_token)
        await session.commit()
        await session.refresh(cli_token)

    return {
        "id": cli_token.id,
        "name": cli_token.name,
        "token": raw_token,  # full token returned only on creation
        "created_at": cli_token.created_at,
        "expires_at": cli_token.expires_at,
    }


@admin_router.delete(
    "/api/cli-tokens/{token_id}", dependencies=[Depends(require_admin_api)]
)
async def revoke_cli_token(token_id: str) -> dict[str, object]:
    async with create_session() as session:
        cli_token = await session.get(CliToken, token_id)
        if not cli_token:
            raise HTTPException(status_code=404, detail="Token not found")
        await session.delete(cli_token)
        await session.commit()
    return {"ok": True, "deleted_id": token_id}


class WithdrawRequest(BaseModel):
    amount: int
    mint_url: str | None = None
    unit: str = "sat"


@admin_router.post("/withdraw", dependencies=[Depends(require_admin_api)])
async def withdraw(
    request: Request, withdraw_request: WithdrawRequest
) -> dict[str, str]:
    from .settings import settings as global_settings

    effective_mint = withdraw_request.mint_url or global_settings.primary_mint
    if withdraw_request.amount <= 0:
        raise HTTPException(
            status_code=400, detail="Withdrawal amount must be positive"
        )

    if withdraw_request.unit not in ("sat", "msat"):
        raise HTTPException(status_code=400, detail="Unsupported Cashu unit")

    async with wallet_operation_guard():
        try:
            token = await send_token_from_owner_locked(
                withdraw_request.amount,
                withdraw_request.unit,
                effective_mint,
                fallback_on_owner_shortfall=True,
                admin_withdrawal=True,
            )
        except InsufficientOwnerCashuBalance as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except ValueError as error:
            if str(error).startswith("Too many small coins"):
                raise HTTPException(status_code=400, detail=str(error)) from error
            raise
        actual_mint = token_mint_url(token, effective_mint)
        try:
            await store_cashu_transaction(
                token=token,
                amount=withdraw_request.amount,
                unit=withdraw_request.unit,
                mint_url=actual_mint,
                typ="out",
                collected=False,
                source="admin",
            )
        except (Exception, asyncio.CancelledError):
            try:
                await reconcile_admin_withdrawals()
            except Exception as cleanup_error:
                logger.critical(
                    "Withdrawal reservation retained for reconciliation",
                    extra={
                        "mint_url": actual_mint,
                        "error_type": type(cleanup_error).__name__,
                    },
                )
            raise
    return {"token": token, "mint_url": actual_mint}


class ModelCreate(BaseModel):
    id: str
    name: str
    description: str
    created: int
    context_length: int
    architecture: dict[str, object]
    pricing: dict[str, object]
    image_pricing: dict[str, object] | None = None
    per_request_limits: dict[str, object] | None = None
    top_provider: dict[str, object] | None = None
    upstream_provider_id: int | None = None
    canonical_slug: str | None = None
    alias_ids: list[str] | None = None
    enabled: bool = True
    forwarded_model_id: str | None = None

    @field_validator("pricing")
    @classmethod
    def _validate_pricing(cls, value: dict[str, object]) -> dict[str, object]:
        """Reject a rate that is malformed, non-finite, negative or not there.

        A present-but-invalid rate would otherwise slip through: a non-numeric
        string coerces to $0 on the read path (an unpriced-looking row), while a
        negative or ``NaN``/``inf`` value is truthy and reads back as a real
        price, so the model could be enabled and bill a nonsensical amount.
        Surfacing a 422 reports the client bug as a client bug instead of
        persisting it. Numeric strings (``"0.000005"``) stay valid and are
        stored as the number they spell, so the read path never meets a string
        rate; an omitted auxiliary rate is valid too.
        """
        normalized = dict(value)
        for field in BILLABLE_PRICING_FIELDS:
            if field not in value:
                # ``dict.get`` cannot tell this from an explicit ``null``, so
                # both were skipped and a row that ``Pricing`` cannot parse was
                # written — and then raised out of the response that reads it
                # back, after the row had been committed.
                if field in REQUIRED_PRICING_FIELDS:
                    raise ValueError(f"{field} is required")
                continue
            # The shared coercion also absorbs the OverflowError an oversized
            # integer raises, which pydantic does not convert into a validation
            # error — unhandled it escaped as a 500 for a bad client value.
            rate = coerce_rate(value[field])
            if rate is None:
                raise ValueError(
                    f"{field} must be a finite, non-negative number, "
                    f"got {value[field]!r}"
                )
            normalized[field] = rate
        return normalized


def _normalize_forwarded_model_id(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip() or None


@admin_router.post(
    "/api/upstream-providers/{provider_id}/models",
    dependencies=[Depends(require_admin_api)],
)
async def upsert_provider_model(
    provider_id: str, payload: ModelCreate
) -> dict[str, object]:
    logger.info(
        f"UPSERT_PROVIDER_MODEL called: provider_id={provider_id}, model_id={payload.id}"
    )
    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        provider_pk = _provider_pk(provider)

        # Try to get existing model
        existing_row = await session.get(ModelRow, (payload.id, provider_pk))

        if existing_row:
            # Update existing model
            logger.info(f"Updating existing model: {payload.id}")
            existing_row.name = payload.name
            existing_row.description = payload.description
            existing_row.created = int(payload.created)
            existing_row.context_length = int(payload.context_length)
            existing_row.architecture = json.dumps(payload.architecture)
            existing_row.pricing = json.dumps(payload.pricing)
            existing_row.sats_pricing = None
            existing_row.per_request_limits = (
                json.dumps(payload.per_request_limits)
                if payload.per_request_limits is not None
                else None
            )
            existing_row.top_provider = (
                json.dumps(payload.top_provider) if payload.top_provider else None
            )
            existing_row.image_pricing = (
                json.dumps(payload.image_pricing) if payload.image_pricing else None
            )
            existing_row.canonical_slug = payload.canonical_slug
            existing_row.alias_ids = (
                json.dumps(payload.alias_ids) if payload.alias_ids else None
            )
            existing_row.enabled = payload.enabled
            if "forwarded_model_id" in payload.model_fields_set:
                existing_row.forwarded_model_id = _normalize_forwarded_model_id(
                    payload.forwarded_model_id
                )

            session.add(existing_row)
            await session.commit()
            await session.refresh(existing_row)
            row = existing_row

        else:
            # Create new model
            logger.info(f"Creating new model: {payload.id}")
            row = ModelRow(
                id=payload.id,
                name=payload.name,
                description=payload.description,
                created=int(payload.created),
                context_length=int(payload.context_length),
                architecture=json.dumps(payload.architecture),
                pricing=json.dumps(payload.pricing),
                sats_pricing=None,
                image_pricing=(
                    json.dumps(payload.image_pricing) if payload.image_pricing else None
                ),
                per_request_limits=(
                    json.dumps(payload.per_request_limits)
                    if payload.per_request_limits is not None
                    else None
                ),
                top_provider=(
                    json.dumps(payload.top_provider) if payload.top_provider else None
                ),
                canonical_slug=payload.canonical_slug,
                alias_ids=(
                    json.dumps(payload.alias_ids) if payload.alias_ids else None
                ),
                upstream_provider_id=provider_pk,
                enabled=payload.enabled,
                forwarded_model_id=_normalize_forwarded_model_id(
                    payload.forwarded_model_id
                ),
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)

    await refresh_model_maps()
    await _refresh_provider_model_paths(provider_pk)
    return _row_to_model(
        row,
        apply_provider_fee=True,
        provider_fee=provider.provider_fee,
        provider_type=provider.provider_type,
    ).dict()  # type: ignore


@admin_router.patch(
    "/api/upstream-providers/{provider_id}/models/{model_id:path}",
    dependencies=[Depends(require_admin_api)],
)
async def update_provider_model_legacy(
    provider_id: str, model_id: str, payload: ModelCreate
) -> dict[str, object]:
    """Legacy PATCH endpoint - redirects to upsert POST endpoint for backward compatibility."""
    logger.info(
        f"LEGACY_PATCH_UPDATE called: provider_id={provider_id}, model_id={model_id}"
    )
    return await upsert_provider_model(provider_id, payload)


@admin_router.get(
    "/api/upstream-providers/{provider_id}/models/{model_id:path}",
    dependencies=[Depends(require_admin_api)],
)
async def get_provider_model(provider_id: str, model_id: str) -> dict[str, object]:
    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        provider_pk = _provider_pk(provider)

        row = await session.get(ModelRow, (model_id, provider_pk))
        if not row:
            raise HTTPException(
                status_code=404, detail="Model not found for this provider"
            )
        # Same duty as the listing this view is opened from: a stored rate that
        # is not a usable number must be shown as it is, not encoded as `null`.
        return json_compliant(  # type: ignore[return-value]
            _row_to_model(
                row,
                apply_provider_fee=False,
                provider_fee=provider.provider_fee,
                provider_type=provider.provider_type,
            ).dict()
        )


@admin_router.delete(
    "/api/upstream-providers/{provider_id}/models/{model_id:path}",
    dependencies=[Depends(require_admin_api)],
)
async def delete_provider_model(provider_id: str, model_id: str) -> dict[str, object]:
    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        provider_pk = _provider_pk(provider)
        row = await session.get(ModelRow, (model_id, provider_pk))
        if not row:
            raise HTTPException(
                status_code=404, detail="Model not found for this provider"
            )
        await session.delete(row)
        await session.commit()
    await refresh_model_maps()
    await _refresh_provider_model_paths(provider_pk)
    return {"ok": True, "deleted_id": model_id}


@admin_router.delete(
    "/api/upstream-providers/{provider_id}/models",
    dependencies=[Depends(require_admin_api)],
)
async def delete_all_provider_models(provider_id: str) -> dict[str, object]:
    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        provider_pk = _provider_pk(provider)
        result = await session.exec(
            select(ModelRow).where(ModelRow.upstream_provider_id == provider_pk)
        )  # type: ignore
        rows = result.all()
        for row in rows:
            await session.delete(row)  # type: ignore
        await session.commit()
    await refresh_model_maps()
    await _refresh_provider_model_paths(provider_pk)
    return {"ok": True, "deleted": len(rows)}


class BatchOverrideRequest(BaseModel):
    models: list[ModelCreate]


@admin_router.post(
    "/api/upstream-providers/{provider_id}/batch-override",
    dependencies=[Depends(require_admin_api)],
)
async def batch_override_provider_models(
    provider_id: str, payload: BatchOverrideRequest
) -> dict[str, object]:
    """Batch override models for a specific provider."""
    logger.info(
        f"BATCH_OVERRIDE called: provider_id={provider_id}, count={len(payload.models)}"
    )

    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        provider_pk = _provider_pk(provider)

        overridden_count = 0

        for model_data in payload.models:
            # Try to get existing model regardless of whether it's enabled or not
            existing_row = await session.get(ModelRow, (model_data.id, provider_pk))

            if existing_row:
                # Update existing
                existing_row.name = model_data.name
                existing_row.description = model_data.description
                existing_row.created = int(model_data.created)
                existing_row.context_length = int(model_data.context_length)
                existing_row.architecture = json.dumps(model_data.architecture)
                existing_row.pricing = json.dumps(model_data.pricing)
                existing_row.sats_pricing = None
                existing_row.image_pricing = (
                    json.dumps(model_data.image_pricing)
                    if model_data.image_pricing
                    else None
                )
                existing_row.per_request_limits = (
                    json.dumps(model_data.per_request_limits)
                    if model_data.per_request_limits is not None
                    else None
                )
                existing_row.top_provider = (
                    json.dumps(model_data.top_provider)
                    if model_data.top_provider
                    else None
                )
                existing_row.canonical_slug = model_data.canonical_slug
                existing_row.alias_ids = (
                    json.dumps(model_data.alias_ids) if model_data.alias_ids else None
                )
                existing_row.enabled = model_data.enabled
                if "forwarded_model_id" in model_data.model_fields_set:
                    existing_row.forwarded_model_id = _normalize_forwarded_model_id(
                        model_data.forwarded_model_id
                    )
                session.add(existing_row)
            else:
                # Create new
                row = ModelRow(
                    id=model_data.id,
                    name=model_data.name,
                    description=model_data.description,
                    created=int(model_data.created),
                    context_length=int(model_data.context_length),
                    architecture=json.dumps(model_data.architecture),
                    pricing=json.dumps(model_data.pricing),
                    sats_pricing=None,
                    image_pricing=(
                        json.dumps(model_data.image_pricing)
                        if model_data.image_pricing
                        else None
                    ),
                    per_request_limits=(
                        json.dumps(model_data.per_request_limits)
                        if model_data.per_request_limits is not None
                        else None
                    ),
                    top_provider=(
                        json.dumps(model_data.top_provider)
                        if model_data.top_provider
                        else None
                    ),
                    canonical_slug=model_data.canonical_slug,
                    alias_ids=(
                        json.dumps(model_data.alias_ids)
                        if model_data.alias_ids
                        else None
                    ),
                    upstream_provider_id=provider_pk,
                    enabled=model_data.enabled,
                    forwarded_model_id=_normalize_forwarded_model_id(
                        model_data.forwarded_model_id
                    ),
                )
                session.add(row)

            overridden_count += 1

        await session.commit()

    await refresh_model_maps()
    await _refresh_provider_model_paths(provider_pk)
    return {
        "ok": True,
        "count": overridden_count,
        "message": f"Successfully batch overridden {overridden_count} models",
    }


_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")


def _validate_slug(value: str) -> str:
    candidate = value.strip().lower()
    if not _SLUG_PATTERN.fullmatch(candidate):
        raise HTTPException(
            status_code=400,
            detail=(
                "slug must be 3-64 chars, lowercase letters/digits/hyphens, "
                "and may not start or end with a hyphen"
            ),
        )
    if candidate.isdigit():
        raise HTTPException(
            status_code=400,
            detail="slug must not be all digits",
        )
    return candidate


async def _ensure_unique_slug(
    session: AsyncSession, slug: str, exclude_id: int | None = None
) -> None:
    stmt = select(UpstreamProviderRow).where(UpstreamProviderRow.slug == slug)
    result = await session.exec(stmt)
    existing = result.first()
    if existing and existing.id != exclude_id:
        raise HTTPException(
            status_code=409,
            detail="Provider with this slug already exists",
        )


async def _get_upstream_provider_by_ref(
    session: AsyncSession, provider_ref: str
) -> UpstreamProviderRow:
    if provider_ref.isdigit():
        provider = await session.get(UpstreamProviderRow, int(provider_ref))
    else:
        slug = _validate_slug(provider_ref)
        result = await session.exec(
            select(UpstreamProviderRow).where(UpstreamProviderRow.slug == slug)
        )
        provider = result.first()

    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    return provider


def _provider_pk(provider: UpstreamProviderRow) -> int:
    if provider.id is None:
        raise HTTPException(status_code=500, detail="Provider has no database id")
    return provider.id


def _serialize_provider(
    provider: UpstreamProviderRow, redact_api_key: bool = True
) -> dict[str, object]:
    return {
        "id": provider.id,
        "slug": provider.slug,
        "provider_type": provider.provider_type,
        "base_url": provider.base_url,
        "api_key": SECRET_PLACEHOLDER
        if (redact_api_key and provider.api_key)
        else provider.api_key
        if not redact_api_key
        else "",
        "api_version": provider.api_version,
        "enabled": provider.enabled,
        "provider_fee": provider.provider_fee,
        "provider_settings": json.loads(provider.provider_settings)
        if provider.provider_settings
        else None,
    }


class UpstreamProviderCreate(BaseModel):
    provider_type: str
    base_url: str
    api_key: str
    api_version: str | None = None
    enabled: bool = True
    provider_fee: float = 1.01
    provider_settings: dict | None = None
    slug: str | None = None


class UpstreamProviderUpdate(BaseModel):
    provider_type: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    api_version: str | None = None
    enabled: bool | None = None
    provider_fee: float | None = None
    provider_settings: dict | None = None
    slug: str | None = None


class UpstreamProviderUpdateBySlug(BaseModel):
    slug: str
    new_slug: str | None = None
    provider_type: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    api_version: str | None = None
    enabled: bool | None = None
    provider_fee: float | None = None
    provider_settings: dict | None = None


async def _active_auto_topup_claim_in_session(
    session: AsyncSession, provider_id: int, provider_type: str
) -> bool:
    """Check for an active claim inside the caller's transaction.

    Must share the transaction of whatever destructive write it is guarding —
    a check in its own session leaves a window for a worker to create the
    claim between the check and the commit.
    """
    from ..upstream.auto_topup import (
        _ppq_state_id_for_provider,
        _routstr_state_id_for_provider,
    )

    state_id = (
        _ppq_state_id_for_provider(provider_id)
        if provider_type == "ppqai"
        else _routstr_state_id_for_provider(provider_id)
    )
    claim = await session.get(CashuTransaction, state_id)
    return claim is not None and not claim.collected and not claim.swept


def _require_valid_auto_topup(provider_type: str, settings: dict | None) -> None:
    """Reject auto top-up settings the worker would later refuse."""
    from ..upstream.auto_topup import (
        validate_ppq_auto_topup_settings,
        validate_routstr_auto_topup_settings,
    )

    if provider_type == "ppqai":
        problem = validate_ppq_auto_topup_settings(settings)
    elif provider_type == "routstr":
        problem = validate_routstr_auto_topup_settings(settings)
    else:
        return

    if problem is not None:
        raise HTTPException(status_code=400, detail=problem)


async def _apply_provider_update(
    session: AsyncSession,
    provider: UpstreamProviderRow,
    payload: UpstreamProviderUpdate,
    new_slug: str | None = None,
) -> None:
    if new_slug is not None:
        validated = _validate_slug(new_slug)
        await _ensure_unique_slug(session, validated, exclude_id=provider.id)
        provider.slug = validated

    provider_type_changed = (
        payload.provider_type is not None
        and payload.provider_type != provider.provider_type
    )
    ppq_type_changed = provider_type_changed and (
        provider.provider_type == "ppqai" or payload.provider_type == "ppqai"
    )
    if (
        provider_type_changed
        and provider.provider_type in ("ppqai", "routstr")
        and provider.id is not None
        and await _active_auto_topup_claim_in_session(
            session, provider.id, provider.provider_type
        )
    ):
        # Changing the type would orphan the claim: the claim endpoints refuse
        # providers of the wrong type, so nobody could inspect or release it.
        raise HTTPException(
            status_code=409,
            detail=(
                "This provider has an active auto top-up claim. Release "
                "it before changing the provider type"
            ),
        )

    if payload.provider_type is not None:
        provider.provider_type = payload.provider_type
    if payload.base_url is not None:
        provider.base_url = payload.base_url
    if payload.api_key is not None and payload.api_key != SECRET_PLACEHOLDER:
        provider.api_key = payload.api_key
    if payload.api_version is not None:
        provider.api_version = payload.api_version
    if payload.enabled is not None:
        provider.enabled = payload.enabled
    if payload.provider_fee is not None:
        provider.provider_fee = payload.provider_fee

    # Auto-top-up fields have provider-specific units and meaning. Reusing
    # enabled Routstr settings for PPQ (or vice versa) can silently reinterpret
    # sats as USD, so a type change must provide settings for the new type.
    if (
        ppq_type_changed
        and payload.provider_settings is None
        and provider.provider_settings
    ):
        try:
            stored_settings = json.loads(provider.provider_settings)
        except (json.JSONDecodeError, TypeError):
            stored_settings = None
        if isinstance(stored_settings, dict) and stored_settings.get("auto_topup"):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Changing provider type requires explicit auto-top-up "
                    "settings because the units are provider-specific"
                ),
            )

    # Validate against the effective type and effective settings.
    effective_settings = payload.provider_settings
    if effective_settings is None and payload.provider_type is not None:
        try:
            effective_settings = (
                json.loads(provider.provider_settings)
                if provider.provider_settings
                else None
            )
        except (json.JSONDecodeError, TypeError):
            effective_settings = None
    if effective_settings is not None:
        _require_valid_auto_topup(provider.provider_type, effective_settings)
    if payload.provider_settings is not None:
        provider.provider_settings = json.dumps(payload.provider_settings)

    session.add(provider)
    await session.commit()
    await session.refresh(provider)


@admin_router.get("/api/upstream-providers", dependencies=[Depends(require_admin_api)])
async def get_upstream_providers() -> list[dict[str, object]]:
    async with create_session() as session:
        result = await session.exec(select(UpstreamProviderRow))
        providers = result.all()
        return [_serialize_provider(p) for p in providers]


@admin_router.post("/api/upstream-providers", dependencies=[Depends(require_admin_api)])
async def create_upstream_provider(
    payload: UpstreamProviderCreate,
) -> dict[str, object]:
    async with create_session() as session:
        result = await session.exec(
            select(UpstreamProviderRow).where(
                UpstreamProviderRow.base_url == payload.base_url,
                UpstreamProviderRow.api_key == payload.api_key,
            )
        )
        if result.first():
            raise HTTPException(
                status_code=409,
                detail="Provider with this base URL and API key already exists",
            )

        if payload.slug:
            slug = _validate_slug(payload.slug)
            await _ensure_unique_slug(session, slug)
        else:
            slug = await allocate_unique_provider_slug(session, payload.provider_type)

        _require_valid_auto_topup(payload.provider_type, payload.provider_settings)

        provider = UpstreamProviderRow(
            slug=slug,
            provider_type=payload.provider_type,
            base_url=payload.base_url,
            api_key=payload.api_key,
            api_version=payload.api_version,
            enabled=payload.enabled,
            provider_fee=payload.provider_fee,
            provider_settings=json.dumps(payload.provider_settings)
            if payload.provider_settings
            else None,
        )
        session.add(provider)
        await session.commit()
        await session.refresh(provider)

    await reinitialize_upstreams()
    await refresh_model_maps()
    await _refresh_provider_model_paths(_provider_pk(provider))
    return _serialize_provider(provider)


@admin_router.get(
    "/api/upstream-providers/{provider_id}", dependencies=[Depends(require_admin_api)]
)
async def get_upstream_provider(provider_id: str) -> dict[str, object]:
    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        return _serialize_provider(provider)


@admin_router.patch(
    "/api/upstream-providers/{provider_id}", dependencies=[Depends(require_admin_api)]
)
async def update_upstream_provider(
    provider_id: str, payload: UpstreamProviderUpdate
) -> dict[str, object]:
    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)

        await _apply_provider_update(session, provider, payload, new_slug=payload.slug)

    await reinitialize_upstreams()
    await refresh_model_maps()
    await _refresh_provider_model_paths(_provider_pk(provider))
    return _serialize_provider(provider)


@admin_router.patch(
    "/api/upstream-providers", dependencies=[Depends(require_admin_api)]
)
async def update_upstream_provider_by_slug(
    payload: UpstreamProviderUpdateBySlug,
) -> dict[str, object]:
    lookup = _validate_slug(payload.slug)
    async with create_session() as session:
        result = await session.exec(
            select(UpstreamProviderRow).where(UpstreamProviderRow.slug == lookup)
        )
        provider = result.first()
        if not provider:
            raise HTTPException(status_code=404, detail="Provider not found")

        update_payload = UpstreamProviderUpdate(
            provider_type=payload.provider_type,
            base_url=payload.base_url,
            api_key=payload.api_key,
            api_version=payload.api_version,
            enabled=payload.enabled,
            provider_fee=payload.provider_fee,
            provider_settings=payload.provider_settings,
        )
        await _apply_provider_update(
            session, provider, update_payload, new_slug=payload.new_slug
        )

    await reinitialize_upstreams()
    await refresh_model_maps()
    await _refresh_provider_model_paths(_provider_pk(provider))
    return _serialize_provider(provider)


@admin_router.delete(
    "/api/upstream-providers/{provider_id}", dependencies=[Depends(require_admin_api)]
)
async def delete_upstream_provider(provider_id: str) -> dict[str, object]:
    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        deleted_id = _provider_pk(provider)

        # Checked inside the delete transaction: the worker's claim creation
        # re-reads the provider inside its own transaction, so these two
        # writes serialise — either the claim lands first and this 409s, or
        # the delete lands first and the worker refuses to claim.
        if provider.provider_type in (
            "ppqai",
            "routstr",
        ) and await _active_auto_topup_claim_in_session(
            session, deleted_id, provider.provider_type
        ):
            # Deleting now would orphan the claim and any funds it tracks:
            # the claim endpoints 404 without the provider row, so the claim
            # could never again be inspected or released.
            raise HTTPException(
                status_code=409,
                detail=(
                    "This provider has an active auto top-up claim. "
                    "Resolve and release it before deleting the provider"
                ),
            )

        await session.delete(provider)
        await session.commit()
    await reinitialize_upstreams()
    await refresh_model_maps()
    return {"ok": True, "deleted_id": deleted_id}


@admin_router.get("/api/provider-types", dependencies=[Depends(require_admin_api)])
async def get_provider_types() -> list[dict[str, object]]:
    """Get metadata about available provider types including default URLs and whether they're fixed."""
    from ..upstream import upstream_provider_classes

    return [cls.get_provider_metadata() for cls in upstream_provider_classes]


@admin_router.get(
    "/api/upstream-providers/{provider_id}/models",
    dependencies=[Depends(require_admin_api)],
)
async def get_provider_models(provider_id: str) -> dict[str, object]:
    from ..upstream.helpers import _instantiate_provider

    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        provider_pk = _provider_pk(provider)

        db_models = await list_models(
            session=session,
            upstream_id=provider_pk,
            include_disabled=True,
            apply_fees=False,
        )

        upstream_models = []
        upstream_instance = (
            _instantiate_provider(provider) if provider.enabled else None
        )
        if upstream_instance:
            try:
                raw_models = await upstream_instance.fetch_models()
                upstream_models = raw_models
            except Exception as e:
                logger.error(
                    f"Failed to fetch models from {provider.provider_type}: {e}"
                )

        db_model_ids = {model.id for model in db_models}
        filtered_remote_models = [
            m for m in upstream_models if m.id not in db_model_ids
        ]

        path_result = await session.exec(
            select(ModelPathRow).where(ModelPathRow.upstream_provider_id == provider_pk)
        )
        path_rows = list(path_result.all())
        paths_by_public_id: dict[str, list[dict[str, object]]] = {}
        for row in path_rows:
            paths_by_public_id.setdefault(row.model_id.lower(), []).append(
                {
                    "path": row.path,
                    "endpoint_tag": row.endpoint_tag,
                    "endpoint_name": row.endpoint_name,
                }
            )

        from ..upstream.model_paths import exposed_model_id

        certification_paths: dict[str, list[dict[str, object]]] = {}
        for model in [*db_models, *filtered_remote_models]:
            paths = paths_by_public_id.get(exposed_model_id(model).lower(), [])
            certification_paths[model.id] = paths

        return {
            "provider": {
                "id": provider.id,
                "provider_type": provider.provider_type,
                "base_url": provider.base_url,
            },
            # This listing includes disabled models, so it is the one view that
            # still carries a row the served-catalog backstop holds back —
            # including one whose stored rate is not a usable number. The
            # encoder would report that rate as `null`, indistinguishable from a
            # missing one; show the operator the value that needs fixing.
            "db_models": [json_compliant(m.dict()) for m in db_models],
            "remote_models": [json_compliant(m.dict()) for m in filtered_remote_models],
            "certification_paths": certification_paths,
        }


def _served_model_for_provider(model_id: str, provider_pk: int) -> Model | None:
    """The model this provider serves for ``model_id``, or ``None``.

    ``get_candidates`` returns every provider's candidate for the alias (a
    model id can be served by more than one configured provider); narrow to
    the one this report is about.
    """
    for model, _upstream in get_candidates(model_id) or []:
        if model.upstream_provider_id == provider_pk:
            return model
    return None


@dataclass
class _ModelEvaluation:
    """One enabled model row's facts, built once and shared by every row.

    ``configured`` is the fee-applied USD view of the row, or ``None`` when the
    row could not be parsed (``build_error`` carries the exception). ``served``
    is this provider's live candidate, or ``None`` when the model is withheld
    from the served map despite the row being enabled.
    """

    model_id: str
    configured: Model | None
    build_error: str | None
    served: Model | None


def _evaluate_model_row(
    row: ModelRow, provider: UpstreamProviderRow, provider_pk: int
) -> _ModelEvaluation:
    try:
        configured: Model | None = _build_model_from_row(
            row,
            apply_provider_fee=True,
            provider_fee=provider.provider_fee,
            provider_type=provider.provider_type,
        )
        build_error = None
    except Exception as exc:
        configured = None
        build_error = f"{type(exc).__name__}: {exc}"

    served = _served_model_for_provider(row.id, provider_pk)
    return _ModelEvaluation(
        model_id=row.id, configured=configured, build_error=build_error, served=served
    )


def _report_row(
    row_id: str, status: str, title: str, detail: str, evidence: dict[str, object]
) -> dict[str, object]:
    return {
        "id": row_id,
        "status": status,
        "title": title,
        "detail": detail,
        "evidence": evidence,
    }


def _aggregate_row(
    row_id: str,
    title: str,
    checked: int,
    flagged: Sequence[object],
    *,
    fail_status: str,
    empty_detail: str,
    ok_detail: str,
    flagged_detail: str,
    empty_status: str = "ok",
) -> dict[str, object]:
    """The ok/fail(-or-warn) shape every pricing row shares: examine
    ``checked`` items, flag some of them as a problem, report the count.
    """
    evidence: dict[str, object] = {"checked": checked, "flagged": list(flagged)}
    if checked == 0:
        detail = (
            empty_detail if empty_status == "ok" else f"Not evaluated — {empty_detail}"
        )
        return _report_row(row_id, empty_status, title, detail, evidence)
    if flagged:
        return _report_row(row_id, fail_status, title, flagged_detail, evidence)
    return _report_row(row_id, "ok", title, ok_detail, evidence)


def _report_row_served_matches_configured(
    evaluations: list[_ModelEvaluation],
) -> dict[str, object]:
    mismatched: list[dict[str, object]] = []
    for ev in evaluations:
        if ev.configured is None:
            mismatched.append(
                {
                    "model_id": ev.model_id,
                    "configured": None,
                    "served": None,
                    "error": ev.build_error,
                }
            )
            continue

        served_pricing = ev.served.pricing.dict() if ev.served else None
        if served_pricing != ev.configured.pricing.dict():
            mismatched.append(
                {
                    "model_id": ev.model_id,
                    "configured": ev.configured.pricing.dict(),
                    "served": served_pricing,
                }
            )

    checked = len(evaluations)
    return _aggregate_row(
        "pricing.served_matches_configured",
        "Served price matches configured price",
        checked,
        mismatched,
        fail_status="fail",
        empty_detail="No enabled models to check.",
        ok_detail=f"All {checked} enabled models are served at the configured price.",
        flagged_detail=(
            f"{len(mismatched)} of {checked} enabled models have a served price "
            "that disagrees with the configured price."
        ),
    )


def _report_row_sats_pricing_present(
    evaluations: list[_ModelEvaluation],
) -> dict[str, object]:
    checked = 0
    missing: list[str] = []
    for ev in evaluations:
        if ev.served is None:
            continue
        checked += 1
        if ev.served.sats_pricing is None:
            missing.append(ev.model_id)

    return _aggregate_row(
        "pricing.sats_pricing_present",
        "Sats pricing computed for served models",
        checked,
        missing,
        fail_status="fail",
        empty_detail="No served models to check.",
        ok_detail=f"All {checked} served models have a computed sats price.",
        flagged_detail=f"{len(missing)} of {checked} served models have no computed sats price.",
    )


def _report_row_enabled_models_served(
    evaluations: list[_ModelEvaluation],
) -> dict[str, object]:
    missing = [ev.model_id for ev in evaluations if ev.served is None]
    checked = len(evaluations)
    return _aggregate_row(
        "pricing.enabled_models_served",
        "Enabled models are served",
        checked,
        missing,
        fail_status="fail",
        empty_detail="No enabled models to check.",
        ok_detail=f"All {checked} enabled models are being served.",
        flagged_detail=f"{len(missing)} of {checked} enabled models are not being served.",
    )


def _report_row_cache_rate(
    evaluations: list[_ModelEvaluation],
) -> dict[str, object]:
    checked = 0
    unknown: list[dict[str, object]] = []
    for ev in evaluations:
        # Served models only, like every sibling row: an unserved model has no
        # cache-billing behaviour to certify, and
        # ``pricing.enabled_models_served`` already flags it.
        if ev.served is None or ev.configured is None:
            continue
        checked += 1

        pricing = ev.configured.pricing
        missing_rates = []
        if (pricing.input_cache_read or 0.0) <= 0.0:
            missing_rates.append("input_cache_read")
        if (pricing.input_cache_write or 0.0) <= 0.0:
            missing_rates.append("input_cache_write")
        if missing_rates:
            unknown.append({"model_id": ev.model_id, "missing_rates": missing_rates})

    return _aggregate_row(
        "pricing.cache_rate",
        "Cache rate known for served models",
        checked,
        unknown,
        fail_status="warn",
        # Enabled rows that are all unserved leave no cache rate verified.
        empty_status="warn" if evaluations else "ok",
        empty_detail="No served models to check.",
        ok_detail=(
            f"All {checked} served models have known cache-read and cache-write rates."
        ),
        flagged_detail=(
            f"{len(unknown)} of {checked} served models are missing a cache-read or "
            "cache-write rate."
        ),
    )


@admin_router.get(
    "/api/upstream-providers/{provider_id}/report",
    dependencies=[Depends(require_admin_api)],
)
async def get_upstream_provider_report(provider_id: str) -> dict[str, object]:
    """Certification report for one configured upstream provider.

    The four pricing rows (``pricing.served_matches_configured``,
    ``pricing.sats_pricing_present``, ``pricing.enabled_models_served``,
    ``pricing.cache_rate``) are computed from the DB row plus the in-process
    served map; none of them make a network call, so the ``GET`` never spends
    and never blocks on an upstream. Each enabled row is evaluated once and
    the result shared across all four rows, rather than every row re-walking
    the served map and re-parsing the stored pricing on its own.
    """
    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        provider_pk = _provider_pk(provider)
        result = await session.exec(
            select(ModelRow).where(
                ModelRow.upstream_provider_id == provider_pk,
                ModelRow.enabled,
            )
        )
        enabled_rows = list(result.all())

    evaluations = [
        _evaluate_model_row(row, provider, provider_pk) for row in enabled_rows
    ]

    rows = [
        _report_row_served_matches_configured(evaluations),
        _report_row_sats_pricing_present(evaluations),
        _report_row_enabled_models_served(evaluations),
        _report_row_cache_rate(evaluations),
    ]

    return {
        "provider_id": provider.id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "rows": rows,
    }


class CertifyRequest(BaseModel):
    model_id: str | None = None
    model_path: str | None = None
    check_cache: bool = True


@admin_router.post(
    "/api/upstream-providers/{provider_id}/certify",
    dependencies=[Depends(require_admin_api)],
)
async def certify_upstream_provider(
    provider_id: str, payload: CertifyRequest
) -> dict[str, object]:
    """Live certification checks for a configured upstream provider.

    Unlike the read-only ``GET …/report``, this probes the upstream over the
    network and runs the node's cost engine on the real response. It never
    enters the billing path, so it costs nothing from the node's wallet. Its
    upstream spend is one short completion, plus two or three completions on a
    ~4.4k-token prompt when ``check_cache`` is set. Each completion starts at 32
    output tokens and retries only on a recognized limit error, up to 2048.

    Returns the read-only report's four ``pricing.*`` rows (re-derived here so
    the certification is self-contained), the live rows from
    :mod:`routstr.upstream.certification`, and a ``checklist`` of the
    operator-facing goals.
    """
    from ..upstream.certification import (
        PROBE_TIMEOUT_SECONDS,
        build_checklist,
        run_live_checks,
    )

    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)
        provider_pk = _provider_pk(provider)
        result = await session.exec(
            select(ModelRow).where(
                ModelRow.upstream_provider_id == provider_pk,
                ModelRow.enabled,
            )
        )
        enabled_rows = list(result.all())

        endpoint_tag: str | None = None
        path_model_id: str | None = None
        selected_path: ModelPathRow | None = None
        if payload.model_path is not None:
            from ..upstream.model_paths import decode_model_path

            selector = decode_model_path(payload.model_path)
            if selector is None:
                raise HTTPException(status_code=400, detail="Malformed model path")
            path_result = await session.exec(
                select(ModelPathRow).where(
                    ModelPathRow.upstream_provider_id == provider_pk,
                    ModelPathRow.path == payload.model_path,
                )
            )
            selected_path = path_result.first()
            if selected_path is None:
                raise HTTPException(
                    status_code=400,
                    detail="Model path is not available for this provider",
                )
            endpoint_tag = selector.endpoint_tag
            path_model_id = selector.model_id

    evaluations = [
        _evaluate_model_row(row, provider, provider_pk) for row in enabled_rows
    ]
    pricing_rows = [
        _report_row_served_matches_configured(evaluations),
        _report_row_sats_pricing_present(evaluations),
        _report_row_enabled_models_served(evaluations),
        _report_row_cache_rate(evaluations),
    ]

    model_id = payload.model_id
    if not model_id and enabled_rows:
        # Prefer a served model: one withheld from the served map would fail
        # the chat probe for a reason unrelated to the endpoint's health.
        for ev in evaluations:
            if ev.served is not None:
                model_id = ev.served.id
                break
        if model_id is None:
            model_id = enabled_rows[0].id

    from ..proxy import get_candidates, get_upstreams

    # The live upstream instance shapes the probes exactly like the proxy's
    # own requests (paths, auth headers, query params, model-name transforms).
    upstream_obj = next(
        (u for u in get_upstreams() if getattr(u, "db_id", None) == provider_pk),
        None,
    )
    model_obj = None
    if model_id:
        try:
            candidates = get_candidates(model_id) or []
        except Exception as exc:  # noqa: BLE001 - a broken served map is a warn
            logger.warning(
                "Could not read the served map for certification",
                extra={
                    "provider_id": provider.id,
                    "model_id": model_id,
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
            candidates = []
        for model, _upstream in candidates:
            if model.upstream_provider_id == provider_pk:
                model_obj = model
                break

        # A model selected from the provider's discovered catalog may not have
        # a database override and therefore may not appear in get_candidates().
        # The active upstream cache carries the same fee-adjusted USD and sats
        # pricing used by the proxy, so it is the authoritative fallback for a
        # pre-configuration certification probe.
        if model_obj is None and upstream_obj is not None:
            model_obj = next(
                (
                    model
                    for model in upstream_obj.get_cached_models()
                    if model.id == model_id or model.forwarded_model_id == model_id
                ),
                None,
            )
    if selected_path is not None:
        from ..upstream.model_paths import exposed_model_id

        selected_id = exposed_model_id(model_obj) if model_obj else model_id
        if (
            payload.model_id is None
            or selected_id is None
            or path_model_id is None
            or selected_id.lower() != path_model_id.lower()
        ):
            raise HTTPException(
                status_code=400,
                detail="Model path does not match the selected model",
            )
    if model_obj is None:
        from ..upstream.certification import (
            STATUS_WARN,
            certification_row,
        )
        from ..upstream.certification_cache import skipped_cache_rows

        live_rows = [
            certification_row(
                "endpoint.validity",
                STATUS_WARN,
                "Upstream URL is well-formed",
                "No served model is available for this provider, so the "
                "live checks could not run.",
                {"base_url": provider.base_url},
            ),
            certification_row(
                "endpoint.reachable",
                STATUS_WARN,
                "Endpoint responds",
                "Skipped — no model to probe.",
                {},
            ),
            certification_row(
                "endpoint.models_payload",
                STATUS_WARN,
                "Models payload has the expected shape",
                "Skipped — no model to probe.",
                {},
            ),
            certification_row(
                "usage.capture",
                STATUS_WARN,
                "Token usage captured from a completion",
                "Skipped — no model to probe.",
                {},
            ),
            certification_row(
                "cost.prompt_completion",
                STATUS_WARN,
                "Prompt and completion cost calculated",
                "Skipped — no model to probe.",
                {},
            ),
            *skipped_cache_rows("Skipped — no model to probe."),
        ]
    else:
        from ..payment import price as price_module

        # Never fetch the price inline: the lifespan task owns it, and a fetch
        # here could block the request for the exchange timeout.
        sats_to_usd = price_module.SATS_USD_PRICE
        if not sats_to_usd:
            raise HTTPException(
                status_code=503,
                detail="sats/USD price is not initialized yet; retry shortly",
            )
        # The proxy reserves and token-bills a pinned endpoint at that
        # endpoint's own rates, so the cost rows price it the same way.
        if selected_path is not None:
            from ..upstream.model_paths import apply_model_path_pricing

            model_obj = apply_model_path_pricing(
                model_obj,
                selected_path,
                provider.provider_fee,
                sats_to_usd,
            )
        # The timeout applies per upstream call. Worst case is 21 calls: models,
        # plus up to five attempts for each of the short probe and the three
        # cache probes (one field correction and the 32/128/512/2048 budgets).
        live_rows = await run_live_checks(
            provider.base_url,
            provider.api_key,
            model_obj,
            provider_fee=provider.provider_fee,
            sats_to_usd=sats_to_usd,
            timeout=PROBE_TIMEOUT_SECONDS,
            check_cache=payload.check_cache,
            endpoint_tag=endpoint_tag,
            upstream=upstream_obj,
        )

    rows = pricing_rows + live_rows
    return {
        "provider_id": provider.id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "rows": rows,
        "checklist": build_checklist(rows),
    }


class CreateAccountRequest(BaseModel):
    provider_type: str


@admin_router.post(
    "/api/upstream-providers/create-account",
    dependencies=[Depends(require_admin_api)],
)
async def create_provider_account_by_type(
    payload: CreateAccountRequest,
) -> dict[str, object]:
    """Create a new account with a provider by provider type (before provider exists in DB)."""
    from ..upstream import upstream_provider_classes

    provider_class = next(
        (
            cls
            for cls in upstream_provider_classes
            if cls.provider_type == payload.provider_type
        ),
        None,
    )
    if not provider_class:
        raise HTTPException(status_code=404, detail="Provider type not found")

    try:
        account_data = await provider_class.create_account_static()

        return {
            "ok": True,
            "account_data": account_data,
            "message": "Account created successfully",
        }
    except NotImplementedError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Provider does not support account creation: {str(e)}",
        )
    except Exception as e:
        logger.error(
            f"Failed to create account for provider type {payload.provider_type}: {e}"
        )
        raise HTTPException(status_code=500, detail=str(e))


class TopupRequest(BaseModel):
    amount: int


class TopupTokenRequest(BaseModel):
    token: str


@admin_router.post(
    "/api/upstream-providers/{provider_id}/topup-token",
    dependencies=[Depends(require_admin_api)],
)
async def topup_provider_with_token(
    provider_id: str, payload: TopupTokenRequest
) -> dict:
    """Redeem a Cashu token for an upstream provider."""
    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)

        import httpx

        async with httpx.AsyncClient() as client:
            clean_url = provider.base_url.rstrip("/")
            headers = {}
            if provider.api_key:
                headers["Authorization"] = f"Bearer {provider.api_key}"
            resp = await client.post(
                f"{clean_url}/v1/balance/topup",
                json={"cashu_token": payload.token},
                headers=headers,
            )

            if resp.status_code == 200:
                return {"ok": True, "message": "Token redeemed successfully"}
            else:
                logger.error(f"Upstream token topup failed: {resp.text}")
                try:
                    error_detail = resp.json()
                except Exception:
                    error_detail = resp.text
                return {"ok": False, "message": f"Upstream error: {error_detail}"}


@admin_router.post(
    "/api/upstream-providers/{provider_id}/topup",
    dependencies=[Depends(require_admin_api)],
)
async def initiate_provider_topup(
    provider_id: str, payload: TopupRequest
) -> dict[str, object]:
    """Initiate a Lightning Network top-up for the upstream provider account."""
    from ..upstream.helpers import _instantiate_provider

    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)

        try:
            logger.info(
                f"Initiating top-up for provider {provider_id}",
                extra={"amount": payload.amount},
            )

            # For Routstr providers, we might be doing a Lightning top-up or a direct token transfer
            if provider.provider_type == "routstr":
                # UI sends sats for Routstr topup
                import httpx

                async with httpx.AsyncClient() as client:
                    clean_url = provider.base_url.rstrip("/")
                    request_json = {
                        "amount_sats": int(payload.amount),
                        "purpose": "topup",
                        "api_key": provider.api_key,
                    }
                    headers = (
                        {"Authorization": f"Bearer {provider.api_key}"}
                        if provider.api_key
                        else {}
                    )

                    # Quote creation is unsafe to retry without idempotency.
                    resp = await client.post(
                        f"{clean_url}/v1/balance/lightning/invoice",
                        json=request_json,
                        headers=headers,
                    )

                    if resp.status_code == 200:
                        data = resp.json()
                        return {
                            "ok": True,
                            "topup_data": {
                                "payment_request": data.get("bolt11"),
                                "invoice_id": data.get("invoice_id"),
                                "status": "pending",
                            },
                        }

                    logger.error(
                        f"Upstream topup request failed: {resp.text}",
                        extra={
                            "provider_id": provider_id,
                            "status_code": resp.status_code,
                        },
                    )
                    try:
                        error_detail: object = resp.json()
                    except Exception:
                        error_detail = resp.text
                    raise HTTPException(
                        status_code=resp.status_code, detail=error_detail
                    )

            upstream_instance = _instantiate_provider(provider)
            if not upstream_instance:
                raise HTTPException(
                    status_code=400, detail="Could not instantiate provider"
                )

            topup_data = await upstream_instance.initiate_topup(payload.amount)

            logger.info(
                "Top-up initiated successfully",
                extra={
                    "provider_id": provider_id,
                    "invoice_id": topup_data.invoice_id,
                    "amount": topup_data.amount,
                },
            )

            response_data = {
                "ok": True,
                "topup_data": {
                    "invoice_id": topup_data.invoice_id,
                    "payment_request": topup_data.payment_request,
                    "amount": topup_data.amount,
                    "currency": topup_data.currency,
                    "expires_at": topup_data.expires_at,
                    "checkout_url": topup_data.checkout_url,
                },
                "message": "Top-up initiated successfully",
            }
            logger.info("Returning response", extra={"response": response_data})
            return response_data
        except NotImplementedError as e:
            logger.error(f"Provider does not support top-up: {e}")
            raise HTTPException(
                status_code=400, detail=f"Provider does not support top-up: {str(e)}"
            )
        except Exception as e:
            logger.error(
                f"Failed to initiate top-up for provider {provider_id}: {e}",
                extra={"error_type": type(e).__name__, "error": str(e)},
            )
            raise HTTPException(status_code=500, detail=str(e))


@admin_router.get(
    "/api/upstream-providers/{provider_id}/topup/{invoice_id}/status",
    dependencies=[Depends(require_admin_api)],
)
async def check_topup_status(provider_id: str, invoice_id: str) -> dict[str, object]:
    """Check the status of a Lightning Network top-up invoice."""
    from ..upstream.helpers import _instantiate_provider
    from ..upstream.ppqai import PPQAIUpstreamProvider

    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)

        # For Routstr providers, proxy the status check
        if provider.provider_type == "routstr":
            import httpx

            async with httpx.AsyncClient() as client:
                clean_url = provider.base_url.rstrip("/")
                resp = await client.get(
                    f"{clean_url}/v1/balance/lightning/invoice/{invoice_id}/status",
                    headers={"Authorization": f"Bearer {provider.api_key}"}
                    if provider.api_key
                    else {},
                )
                if resp.status_code == 200:
                    status_data = resp.json()
                    return {"ok": True, "paid": status_data.get("status") == "paid"}
                else:
                    logger.error(f"Upstream status check failed: {resp.text}")
                    return {"ok": False, "paid": False}

        upstream_instance = _instantiate_provider(provider)
        if not upstream_instance:
            raise HTTPException(
                status_code=400, detail="Could not instantiate provider"
            )

        if not isinstance(upstream_instance, PPQAIUpstreamProvider):
            raise HTTPException(
                status_code=400,
                detail="Provider does not support top-up status checking",
            )

        try:
            paid = await upstream_instance.check_topup_status(invoice_id)
            return {"ok": True, "paid": paid}
        except Exception as e:
            logger.error(
                f"Failed to check top-up status for provider {provider_id}: {e}"
            )
            raise HTTPException(status_code=500, detail=str(e))


@admin_router.get(
    "/api/upstream-providers/{provider_id}/balance",
    dependencies=[Depends(require_admin_api)],
)
async def get_provider_balance(provider_id: str) -> dict[str, object]:
    """Get the current balance for an upstream provider account."""
    from ..upstream.helpers import _instantiate_provider

    async with create_session() as session:
        provider = await _get_upstream_provider_by_ref(session, provider_id)

        # For Routstr providers, proxy the balance check
        if provider.provider_type == "routstr":
            import httpx

            clean_url = provider.base_url.rstrip("/")
            headers = {}
            if provider.api_key:
                headers["Authorization"] = f"Bearer {provider.api_key}"

            async with httpx.AsyncClient(timeout=10.0) as client:
                try:
                    resp = await client.get(
                        f"{clean_url}/v1/balance/info",
                        headers=headers,
                    )
                except httpx.TimeoutException as exc:
                    logger.error(
                        "Timed out fetching Routstr provider balance",
                        extra={
                            "provider_id": provider_id,
                            "base_url": clean_url,
                            "upstream_url": f"{clean_url}/v1/balance/info",
                            "error": str(exc),
                        },
                    )
                    raise HTTPException(
                        status_code=504,
                        detail="Timed out contacting upstream Routstr provider",
                    ) from exc
                except httpx.RequestError as exc:
                    logger.error(
                        "Failed to fetch Routstr provider balance",
                        extra={
                            "provider_id": provider_id,
                            "base_url": clean_url,
                            "upstream_url": f"{clean_url}/v1/balance/info",
                            "error": str(exc),
                        },
                    )
                    raise HTTPException(
                        status_code=502,
                        detail="Failed to contact upstream Routstr provider",
                    ) from exc

                if resp.status_code == 200:
                    data = resp.json()
                    # Return balance in sats
                    balance = data.get("balance", 0)
                    if isinstance(balance, (int, float)):
                        return {"ok": True, "balance_data": balance // 1000}
                    return {"ok": True, "balance_data": balance}
                else:
                    logger.error(f"Failed to fetch Routstr balance: {resp.text}")
                    return {"ok": False, "balance_data": None}

        upstream_instance = _instantiate_provider(provider)
        if not upstream_instance:
            raise HTTPException(
                status_code=400, detail="Could not instantiate provider"
            )

        try:
            balance_data = await upstream_instance.get_balance()
            return {"ok": True, "balance_data": balance_data}
        except NotImplementedError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Provider does not support balance checking: {str(e)}",
            )
        except Exception as e:
            logger.error(f"Failed to fetch balance for provider {provider_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))


@admin_router.get(
    "/api/openrouter-presets",
    dependencies=[Depends(require_admin_api)],
)
async def get_openrouter_presets() -> list[dict[str, object]]:
    from ..payment.models import async_fetch_openrouter_models

    models_data = await async_fetch_openrouter_models()
    return models_data


async def _usage_dashboard(
    interval: int,
    hours: int,
    error_limit: int = 100,
    model_limit: int = 20,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> dict:
    if (start_at is None) != (end_at is None):
        raise HTTPException(400, "Provide both start_at and end_at")
    if start_at is not None and end_at is not None:
        if start_at.tzinfo is None or end_at.tzinfo is None:
            raise HTTPException(400, "Stats dates must include a timezone")
        now = datetime.now(timezone.utc)
        tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
            days=1
        )
        if end_at > tomorrow or start_at >= min(end_at, now):
            raise HTTPException(400, "Choose a non-empty stats period through today")
        if end_at - start_at > timedelta(hours=MAX_USAGE_ANALYTICS_HOURS):
            raise HTTPException(400, "Stats periods cannot exceed 365 days")
        end_at = min(end_at, now)
    # Rolling log diagnostics cannot describe arbitrary historical bounds.
    # Do not index/scan logs only to discard their result in the ledger overlay.
    dashboard = (
        log_manager.get_usage_dashboard(
            interval=interval,
            hours=hours,
            error_limit=error_limit,
            model_limit=model_limit,
        )
        if start_at is None
        else {}
    )
    return await get_ledger_usage_dashboard(
        dashboard,
        interval=interval,
        hours=hours,
        model_limit=model_limit,
        session_factory=create_session,
        start_at=start_at,
        end_at=end_at,
    )


@admin_router.get("/api/usage/metrics", dependencies=[Depends(require_admin_api)])
async def get_usage_metrics(
    request: Request,
    interval: int = Query(
        default=15, ge=1, le=1440, description="Time interval in minutes"
    ),
    hours: int = Query(
        default=24,
        ge=1,
        le=MAX_USAGE_ANALYTICS_HOURS,
        description="Hours of history to analyze",
    ),
) -> dict:
    """Get usage metrics aggregated by time interval."""
    return (await _usage_dashboard(interval, hours))["metrics"]


@admin_router.get("/api/usage/dashboard", dependencies=[Depends(require_admin_api)])
async def get_usage_dashboard(
    request: Request,
    interval: int = Query(
        default=15, ge=1, le=1440, description="Time interval in minutes"
    ),
    hours: int = Query(
        default=24,
        ge=1,
        le=MAX_USAGE_ANALYTICS_HOURS,
        description="Hours of history to analyze",
    ),
    error_limit: int = Query(
        default=100, ge=1, le=1000, description="Maximum number of errors to return"
    ),
    model_limit: int = Query(
        default=20, ge=1, le=100, description="Maximum number of models to return"
    ),
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
) -> dict:
    """
    Get all dashboard analytics in one request.
    This runs one combined aggregation pass and avoids repeated scans.
    """
    return await _usage_dashboard(
        interval=interval,
        hours=hours,
        error_limit=error_limit,
        model_limit=model_limit,
        start_at=start_at,
        end_at=end_at,
    )


@admin_router.get("/api/usage/summary", dependencies=[Depends(require_admin_api)])
async def get_usage_summary(
    request: Request,
    hours: int = Query(
        default=24,
        ge=1,
        le=MAX_USAGE_ANALYTICS_HOURS,
        description="Hours of history to analyze",
    ),
) -> dict:
    """Get summary statistics for the specified time period."""
    return (await _usage_dashboard(15, hours))["summary"]


@admin_router.get("/api/usage/error-details", dependencies=[Depends(require_admin_api)])
async def get_error_details(
    request: Request,
    hours: int = Query(
        default=24,
        ge=1,
        le=MAX_USAGE_ANALYTICS_HOURS,
        description="Hours of history to analyze",
    ),
    limit: int = Query(
        default=100, ge=1, le=1000, description="Maximum number of errors to return"
    ),
) -> dict:
    """Get detailed error information."""
    return log_manager.get_error_details(hours=hours, limit=limit)


@admin_router.get(
    "/api/usage/revenue-by-model", dependencies=[Depends(require_admin_api)]
)
async def get_revenue_by_model(
    request: Request,
    hours: int = Query(
        default=24,
        ge=1,
        le=MAX_USAGE_ANALYTICS_HOURS,
        description="Hours of history to analyze",
    ),
    limit: int = Query(
        default=20, ge=1, le=100, description="Maximum number of models to return"
    ),
) -> dict:
    """
    Get revenue breakdown by model.
    """
    return (await _usage_dashboard(15, hours, model_limit=limit))["revenue_by_model"]


@admin_router.get("/api/logs", dependencies=[Depends(require_admin_api)])
async def get_logs_api(
    request: Request,
    date: str | None = None,
    level: str | None = None,
    request_id: str | None = None,
    search: str | None = None,
    status_codes: str | None = Query(None, description="Comma-separated status codes"),
    methods: str | None = Query(None, description="Comma-separated HTTP methods"),
    endpoints: str | None = Query(None, description="Comma-separated endpoints"),
    limit: int = 100,
) -> dict[str, object]:
    """
    Get filtered log entries.

    Args:
        date: Filter by specific date (YYYY-MM-DD)
        level: Filter by log level
        request_id: Filter by request ID
        search: Search text in message and name fields (case-insensitive)
        status_codes: Comma-separated list of HTTP status codes
        methods: Comma-separated list of HTTP methods
        endpoints: Comma-separated list of endpoints
        limit: Maximum number of entries to return

    Returns:
        Dict containing logs and filter metadata
    """
    status_code_list = None
    if status_codes:
        try:
            status_code_list = [int(s.strip()) for s in status_codes.split(",")]
        except ValueError:
            pass

    method_list = [m.strip() for m in methods.split(",")] if methods else None
    endpoint_list = [e.strip() for e in endpoints.split(",")] if endpoints else None

    log_entries = log_manager.search_logs(
        date=date,
        level=level,
        request_id=request_id,
        search_text=search,
        status_codes=status_code_list,
        methods=method_list,
        endpoints=endpoint_list,
        limit=limit,
    )

    return {
        "logs": log_entries,
        "total": len(log_entries),
        "date": date,
        "level": level,
        "request_id": request_id,
        "search": search,
        "status_codes": status_codes,
        "methods": methods,
        "endpoints": endpoints,
        "limit": limit,
    }


@admin_router.get(
    "/api/logs/request/{request_id}", dependencies=[Depends(require_admin_api)]
)
async def get_logs_by_request_id_api(
    request: Request,
    request_id: str,
    date: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, object]:
    """
    Get every log entry belonging to a single request ID, oldest first.
    """
    log_entries = log_manager.search_logs(
        date=date,
        request_id=request_id,
        limit=limit,
    )
    log_entries.sort(key=lambda entry: str(entry.get("asctime", "")))

    return {
        "logs": log_entries,
        "total": len(log_entries),
        "request_id": request_id,
        "date": date,
        "limit": limit,
    }


@admin_router.get("/api/logs/dates", dependencies=[Depends(require_admin_api)])
async def get_log_dates_api(request: Request) -> dict[str, object]:
    logs_dir = Path("logs")
    dates = []

    if logs_dir.exists():
        log_files = sorted(
            logs_dir.glob("app_*.log"), key=lambda x: x.stat().st_mtime, reverse=True
        )

        for log_file in log_files[:30]:
            try:
                filename = log_file.name
                date_str = filename.replace("app_", "").replace(".log", "")
                dates.append(date_str)
            except Exception:
                continue

    return {"dates": dates}


_PPQ_RELEASE_ERRORS = {
    "no_active_claim": "No active PPQ claim to release",
    "stale_state": ("The claim changed since it was reviewed; reload and check again"),
    "payment_in_flight": (
        "A Lightning payment is still in flight for this claim. Wait for it to "
        "finish or expire before releasing"
    ),
    "claim_changed": (
        "The claim changed while the release was being applied; reload and check again"
    ),
}


class ReleasePPQAutoTopupRequest(BaseModel):
    confirmed_safe_to_retry: bool
    # Echoes the state_token the admin reviewed — the claim's full versioned
    # state, not just its operation id. Any change since the review (a new
    # attempt, a phase change, a renewed lease) fails the match, so the
    # release cannot land on a state the admin never saw.
    state_token: str | None = None


async def _require_ppq_provider(provider_id: int) -> UpstreamProviderRow:
    async with create_session() as session:
        provider = await session.get(UpstreamProviderRow, provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    if provider.provider_type != "ppqai":
        raise HTTPException(status_code=400, detail="Provider is not PPQ")
    return provider


@admin_router.get(
    "/api/upstream-providers/{provider_id}/ppq-auto-topup",
    dependencies=[Depends(require_admin_api)],
)
async def get_ppq_auto_topup_api(provider_id: int) -> dict[str, object]:
    await _require_ppq_provider(provider_id)
    from ..upstream.auto_topup import get_ppq_auto_topup_state

    return {"ok": True, **await get_ppq_auto_topup_state(provider_id)}


@admin_router.post(
    "/api/upstream-providers/{provider_id}/ppq-auto-topup/release",
    dependencies=[Depends(require_admin_api)],
)
async def release_ppq_auto_topup_api(
    provider_id: int, payload: ReleasePPQAutoTopupRequest
) -> dict[str, object]:
    await _require_ppq_provider(provider_id)
    if not payload.confirmed_safe_to_retry:
        raise HTTPException(
            status_code=400,
            detail="Confirm the Lightning payment outcome is safe before releasing",
        )

    from ..upstream.auto_topup import release_ppq_auto_topup_state

    outcome = await release_ppq_auto_topup_state(
        provider_id, state_token=payload.state_token
    )
    if not outcome.released:
        raise HTTPException(status_code=409, detail=_PPQ_RELEASE_ERRORS[outcome.reason])

    logger.warning(
        "Admin released PPQ auto top-up claim after manual reconciliation",
        extra={"provider_id": provider_id, "state_token": payload.state_token},
    )
    return {"ok": True, "released": True}


_ROUTSTR_RELEASE_ERRORS = {
    "no_active_claim": "No active Routstr auto top-up claim to release",
    "stale_state": "The claim changed since it was reviewed; reload and check again",
    "claim_changed": (
        "The claim changed while the release was being applied; reload and check again"
    ),
}


class ReleaseRoutstrAutoTopupRequest(BaseModel):
    confirmed_peer_reconciled: bool
    state_token: str | None = None


async def _require_routstr_provider(provider_id: int) -> UpstreamProviderRow:
    async with create_session() as session:
        provider = await session.get(UpstreamProviderRow, provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    if provider.provider_type != "routstr":
        raise HTTPException(status_code=400, detail="Provider is not a Routstr node")
    return provider


@admin_router.get(
    "/api/upstream-providers/{provider_id}/routstr-auto-topup",
    dependencies=[Depends(require_admin_api)],
)
async def get_routstr_auto_topup_api(provider_id: int) -> dict[str, object]:
    await _require_routstr_provider(provider_id)
    from ..upstream.auto_topup import get_routstr_auto_topup_state

    return {"ok": True, **await get_routstr_auto_topup_state(provider_id)}


@admin_router.post(
    "/api/upstream-providers/{provider_id}/routstr-auto-topup/release",
    dependencies=[Depends(require_admin_api)],
)
async def release_routstr_auto_topup_api(
    provider_id: int, payload: ReleaseRoutstrAutoTopupRequest
) -> dict[str, object]:
    await _require_routstr_provider(provider_id)
    if not payload.confirmed_peer_reconciled:
        raise HTTPException(
            status_code=400,
            detail="Confirm the peer credited or returned the token before releasing",
        )

    from ..upstream.auto_topup import release_routstr_auto_topup_state

    outcome = await release_routstr_auto_topup_state(
        provider_id, state_token=payload.state_token
    )
    if not outcome.released:
        raise HTTPException(
            status_code=409, detail=_ROUTSTR_RELEASE_ERRORS[outcome.reason]
        )

    logger.warning(
        "Admin released Routstr auto top-up claim after manual reconciliation",
        extra={"provider_id": provider_id, "state_token": payload.state_token},
    )
    return {"ok": True, "released": True}


def _transaction_status(tx: CashuTransaction) -> str:
    """An outgoing admin withdrawal ends at "issued": the node hands the bearer
    token over and never learns whether it was redeemed, so its flags stay false
    and it would otherwise read pending forever. Incoming admin rows are redeemed
    by the node itself and keep the normal collected/swept lifecycle.
    """
    if tx.swept:
        return "swept"
    if tx.collected:
        return "collected"
    if tx.source == "admin" and tx.type == "out":
        return "issued"
    return "pending"


@admin_router.get("/api/transactions", dependencies=[Depends(require_admin_api)])
async def get_transactions_api(
    type: str | None = None,
    status: str | None = None,
    search: str | None = None,
    source: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    async with create_session() as session:
        from sqlmodel import col, func

        # Hide only the deterministic claim-lock rows. Append-only PPQ payment
        # rows and auto-topup token rows remain visible as the audit trail.
        base = select(CashuTransaction).where(
            ~col(CashuTransaction.id).like("ppq-auto-topup-%"),
            ~col(CashuTransaction.id).like("routstr-auto-topup-%"),
        )
        if type:
            base = base.where(CashuTransaction.type == type)
        if source:
            if source == "x-cashu":
                base = base.where(
                    (CashuTransaction.source == "x-cashu")
                    | (CashuTransaction.source == None)  # noqa: E711
                )
            else:
                base = base.where(CashuTransaction.source == source)
        if status:
            if status == "collected":
                base = base.where(
                    CashuTransaction.collected == True,  # noqa: E712
                    CashuTransaction.swept == False,  # noqa: E712
                )
            elif status == "swept":
                base = base.where(CashuTransaction.swept == True)  # noqa: E712
            elif status == "issued":
                base = base.where(
                    CashuTransaction.source == "admin",
                    CashuTransaction.type == "out",
                    CashuTransaction.collected == False,  # noqa: E712
                    CashuTransaction.swept == False,  # noqa: E712
                )
            elif status == "pending":
                base = base.where(
                    CashuTransaction.collected == False,  # noqa: E712
                    CashuTransaction.swept == False,  # noqa: E712
                    (CashuTransaction.source != "admin")
                    | (CashuTransaction.type != "out"),
                )

        if search:
            search_pattern = f"%{search}%"
            base = base.where(
                (col(CashuTransaction.id).ilike(search_pattern))
                | (col(CashuTransaction.token).ilike(search_pattern))
                | (col(CashuTransaction.request_id).ilike(search_pattern))
                | (col(CashuTransaction.api_key_hashed_key).ilike(search_pattern))
            )

        count_result = await session.exec(
            select(func.count()).select_from(base.subquery())
        )
        total = count_result.one()

        stmt = (
            base.order_by(col(CashuTransaction.created_at).desc())
            .offset(offset)
            .limit(limit)
        )
        results = await session.exec(stmt)
        transactions = results.all()

        return {
            "transactions": [
                {
                    **tx.dict(exclude={"sweep_started_at"}),
                    "status": _transaction_status(tx),
                }
                for tx in transactions
            ],
            "total": total,
        }


@admin_router.get("/api/lightning-invoices", dependencies=[Depends(require_admin_api)])
async def get_lightning_invoices_api(
    status: str | None = None,
    purpose: str | None = None,
    direction: str | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    async with create_session() as session:
        from sqlmodel import col, func

        base = select(LightningInvoice)
        if status:
            base = base.where(LightningInvoice.status == status)
        if purpose:
            base = base.where(LightningInvoice.purpose == purpose)
        if direction:
            base = base.where(LightningInvoice.direction == direction)
        if search:
            pattern = f"%{search}%"
            base = base.where(
                (col(LightningInvoice.id).ilike(pattern))
                | (col(LightningInvoice.bolt11).ilike(pattern))
                | (col(LightningInvoice.payment_hash).ilike(pattern))
                | (col(LightningInvoice.api_key_hash).ilike(pattern))
            )

        count_result = await session.exec(
            select(func.count()).select_from(base.subquery())
        )
        total = count_result.one()

        stmt = (
            base.order_by(col(LightningInvoice.created_at).desc())
            .offset(offset)
            .limit(limit)
        )
        results = await session.exec(stmt)
        invoices = results.all()

        return {
            "invoices": [inv.dict() for inv in invoices],
            "total": total,
        }


@admin_router.post(
    "/api/upstream-providers/{provider_id}/routstr/refund",
    dependencies=[Depends(require_admin_api)],
)
async def refund_routstr_provider_balance(provider_id: str) -> dict[str, object]:
    """Refund balance from an upstream Routstr provider back to the local wallet."""
    from ..refund import REFUND_BALANCE_TOO_SMALL, REFUND_NO_BALANCE
    from ..upstream.helpers import _instantiate_provider
    from ..upstream.routstr import RoutstrUpstreamProvider

    async with create_session() as session:
        provider_row = await _get_upstream_provider_by_ref(session, provider_id)

        if provider_row.provider_type != "routstr":
            raise HTTPException(
                status_code=400, detail="Refund only supported for Routstr providers"
            )

        provider = _instantiate_provider(provider_row)
        if not isinstance(provider, RoutstrUpstreamProvider):
            raise HTTPException(status_code=400, detail="Invalid provider instance")

        try:
            # Request refund from upstream
            data = await provider.refund_balance()
            if "error" in data:
                # Either the node's own refund refusal (e.g. no balance, ongoing
                # requests) or a transport/proxy-layer failure that never
                # reached the refund handler.
                error_info = data.get("error", {})
                message = (
                    error_info.get("message")
                    if isinstance(error_info, dict)
                    else str(error_info)
                )
                code = error_info.get("code") if isinstance(error_info, dict) else None
                # Nothing left on the upstream key is not a failure: the admin
                # UI must be able to replace such a key without stranding funds.
                normalized = str(message).strip().rstrip(".").lower()
                if code == REFUND_NO_BALANCE or normalized == "no balance to refund":
                    return {
                        "ok": True,
                        "no_balance": True,
                        "message": "Upstream key has no balance to refund",
                    }
                if (
                    code == REFUND_BALANCE_TOO_SMALL
                    or normalized == "balance too small to refund"
                ):
                    return {
                        "ok": True,
                        "no_balance": True,
                        "message": "Upstream key balance is below 1 sat and cannot "
                        "be refunded; the remainder is abandoned",
                    }
                return {
                    "ok": False,
                    "message": f"Upstream refund failed: {message}",
                }

            token = data.get("token")
            if not token:
                return {"ok": False, "message": "Upstream did not return a token"}

            # Receive token into local wallet
            from ..wallet import classify_redemption_error, recieve_token

            try:
                # Use current wallet to receive
                await recieve_token(token)
                return {
                    "ok": True,
                    "message": "Successfully received refund from upstream provider",
                }
            except Exception as e:
                classified = classify_redemption_error(e)
                if classified and classified[3] == "cashu_token_already_spent":
                    # Upstream replays its persisted refund token for an emptied
                    # key; an earlier refund already collected it.
                    logger.warning(
                        "Upstream refund token already spent; treating as collected",
                        extra={"provider_id": provider_id},
                    )
                    return {
                        "ok": True,
                        "no_balance": True,
                        "message": "Refund already collected",
                    }
                logger.error(f"Failed to receive refund token: {e}")
                return {
                    "ok": False,
                    "message": f"Failed to receive refund token: {str(e)}",
                    "token": token,
                }

        except Exception as e:
            logger.exception(f"Refund failed for provider {provider_id}")
            raise HTTPException(status_code=500, detail=str(e))
