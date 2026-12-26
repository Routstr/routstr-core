from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic.v1 import BaseModel, BaseSettings, Field
from sqlmodel.ext.asyncio.session import AsyncSession

# Mints a fresh node trusts out of the box, shared by the settings default and
# the primary-mint fallback. Defined before the Settings class because the
# default_factory lambda resolves it at class-definition time.
DEFAULT_CASHU_MINTS: list[str] = [
    "https://mint.minibits.cash/Bitcoin",
    "https://mint.cubabitcoin.org",
]


class Settings(BaseSettings):
    class Config:
        case_sensitive = True

        @classmethod
        def parse_env_var(cls, field_name: str, raw_value: str) -> Any:  # type: ignore[override]
            if field_name in {
                "cashu_mints",
                "cors_origins",
                "relays",
                "confidential_trusted_proxies",
            }:
                v = str(raw_value).strip()
                if v == "":
                    return []
                return [p.strip() for p in v.split(",") if p.strip()]
            return raw_value

    # Core
    upstream_base_url: str = Field(default="", env="UPSTREAM_BASE_URL")
    upstream_api_key: str = Field(default="", env="UPSTREAM_API_KEY")
    # Extra attempts against the same upstream on a transient 5xx. 0 disables.
    upstream_5xx_retry_attempts: int = Field(
        default=1, ge=0, env="UPSTREAM_5XX_RETRY_ATTEMPTS"
    )
    # Image generation: most USD (fee included) one request may be quoted at,
    # 0 for no limit, and most bytes a buffered image response may carry.
    image_max_request_usd: float = Field(default=0.0, ge=0, env="IMAGE_MAX_REQUEST_USD")
    image_max_response_bytes: int = Field(
        default=40 * 1024 * 1024, gt=0, env="IMAGE_MAX_RESPONSE_BYTES"
    )
    # Streaming guards, off by default (0). A stream that never produces a
    # first chunk can still fail over; one that stalls later can only be
    # aborted and billed for what it delivered. Reasoning models can stay
    # silent for minutes, so set these above the longest expected think time.
    upstream_first_token_timeout_seconds: float = Field(
        default=0.0, ge=0, env="UPSTREAM_FIRST_TOKEN_TIMEOUT_SECONDS"
    )
    upstream_stream_idle_timeout_seconds: float = Field(
        default=0.0, ge=0, env="UPSTREAM_STREAM_IDLE_TIMEOUT_SECONDS"
    )
    # Circuit breaker: timeouts/5xx per (provider, model) within a minute that
    # take the pair out of candidate selection. 0 seconds disables it.
    upstream_allowed_fails: int = Field(default=3, ge=1, env="UPSTREAM_ALLOWED_FAILS")
    upstream_cooldown_seconds: float = Field(
        default=30.0, ge=0, env="UPSTREAM_COOLDOWN_SECONDS"
    )

    # Confidential-upstream mode: base URL of the cu-sidecar (e.g.
    # http://127.0.0.1:7443). Empty disables the mode: no offer, no websocket
    # routes, no /v1/models field. Env-only and read at startup (the routes
    # are mounted at import), so the admin API cannot half-enable the mode.
    # The mode keeps per-process state (signed offers, live sessions, the
    # per-address limit): run the node as a single worker process.
    confidential_sidecar_url: str = Field(default="", env="CONFIDENTIAL_SIDECAR_URL")
    # Shared secret the node sends to the sidecar (``Authorization: Bearer``).
    # The sidecar does not check client credentials itself: whoever reaches it
    # spends the provider key, so it requires this token unless it listens on
    # loopback only. Env-only: never persisted, redacted in the admin API.
    confidential_sidecar_token: str = Field(
        default="", env="CONFIDENTIAL_SIDECAR_TOKEN"
    )
    # Denial-of-service limit: confidential connections per client address
    # (an IPv6 address by its /64) that have not been used yet (from the
    # setup until the connection's first request is written to the provider
    # in full). Pre-warmed connections count; sockets still waiting for
    # their setup are limited separately. 0 disables the limit.
    confidential_max_unused_per_ip: int = Field(
        default=12, env="CONFIDENTIAL_MAX_UNUSED_PER_IP"
    )
    # Confidential connections per client address bucket in total, used or
    # not, from the setup's reservation to the connection's end. Under this
    # limit, and when all session slots are taken, a new setup closes the
    # longest-idle used connection (one that settled a request and has none
    # in flight; ``closed`` reason ``evicted``) rather than being refused.
    # 0 disables the per-address limit (the eviction under global pressure
    # stays).
    confidential_max_active_per_ip: int = Field(
        default=16, ge=0, env="CONFIDENTIAL_MAX_ACTIVE_PER_IP"
    )
    # Sockets per client address bucket still waiting for their setup, or
    # whose setup is being reserved. One more closes the address's oldest
    # that still waits for its setup. Raise it when many clients share one
    # address (a NAT, a VPN, a proxy that hides the client's address).
    # 0 disables the per-address limit (the pool's total stays).
    confidential_max_pending_per_ip: int = Field(
        default=4, ge=0, env="CONFIDENTIAL_MAX_PENDING_PER_IP"
    )
    # Slot pressure on unused connections. When a setup finds the node or its
    # address full and no idle used connection to close, it closes an unused
    # connection (no settled request: armed, or open and idle) at least this
    # many seconds old (from its setup), and never one whose 2PC, handshake
    # or request is still under way (``closed`` reason ``evicted``,
    # ``unused: true``). Its deposit is always charged: the deposit pays for
    # the handshake the node did for it. Which connection goes first:
    # ``_claim_slot``. Applies only when a setup needs the slot, never on a
    # timer. 0 never closes an unused connection. Published in the signed
    # offer (``evict_unused_after_s``).
    confidential_evict_unused_after_s: int = Field(
        default=60, ge=0, env="CONFIDENTIAL_EVICT_UNUSED_AFTER_S"
    )
    # Pricing of confidential connections (fees off by default). A connection
    # moves ~16 MB of 2PC data and costs the node CPU before the provider
    # sees anything. The session fee is charged once per connection, with its
    # first settlement: added to a completed request, and the whole charge
    # for a provider refusal (401/402/403/429/503). The abandon fee (never
    # below the session fee, defaulting to it) is charged instead for any
    # other 4xx and when a request the sidecar accepted is dropped before the
    # provider had it. Any other 5xx is charged the full reservation. The
    # surcharge raises the per-token rates of the signed offer. All are
    # published in the signed offer.
    confidential_session_fee_msat: int = Field(
        default=0, ge=0, env="CONFIDENTIAL_SESSION_FEE_MSAT"
    )
    confidential_abandon_fee_msat: int = Field(
        default=0, ge=0, env="CONFIDENTIAL_ABANDON_FEE_MSAT"
    )
    confidential_rate_surcharge_pct: float = Field(
        default=0.0, ge=0, env="CONFIDENTIAL_RATE_SURCHARGE_PCT"
    )
    # The base of the confidential per-token rates (before the surcharge):
    # "served" bills what a plain request of the model costs on this node;
    # "list" bills the provider's own catalogue price times ``provider_fee``
    # (the price before any per-model override row), and never less than
    # the served price. Images are priced as before.
    confidential_price_basis: Literal["served", "list"] = Field(
        default="served", env="CONFIDENTIAL_PRICE_BASIS"
    )
    # Completion tokens reserved beyond the pinned max_tokens: providers may
    # bill a few tokens more than the cap, and the charge is capped at the
    # reservation. Only the hold grows; the charge is still the usage. Usage
    # beyond the reservation (a provider overshooting by more than this, or
    # accepting a prompt longer than the model's listed context length) is
    # not charged to the client: the node pays it. Size this for the provider.
    confidential_reserve_margin_tokens: int = Field(
        default=16, ge=0, env="CONFIDENTIAL_RESERVE_MARGIN_TOKENS"
    )
    # Connections (protocol v3: one two-party handshake per connection, one
    # request on framing "1.1", many on framing "2"). Opening one costs the
    # node ~16 MB of garbled circuits before any request exists, so the setup
    # reserves a deposit: released when the connection's first request
    # reaches settlement, charged when the connection ends without one
    # (unless the node, the sidecar or the provider failed first). -1 (the
    # default) uses the larger of the abandon fee, the session fee and
    # 1000 msat; 0 means no deposit. The node closes a framing-"2" connection
    # that had no request in flight for the idle timeout (never longer than
    # the sidecar's own ``h2.idle_secs``). Both are top-level fields of the
    # signed offer.
    confidential_connection_deposit_msat: int = Field(
        default=-1, ge=-1, env="CONFIDENTIAL_CONNECTION_DEPOSIT_MSAT"
    )
    confidential_idle_timeout_s: int = Field(
        default=120, ge=10, env="CONFIDENTIAL_IDLE_TIMEOUT_S"
    )
    # Peers (reverse proxies) whose client-address header is believed. Any
    # other peer is identified by its own address. Empty by default: a peer
    # listed here can name any client address, so list only a proxy that
    # always sets the header, e.g. "127.0.0.1,::1" for nginx on the same host.
    # Never list an address that something else also connects from without
    # overwriting the header (a Tor daemon or another local process forwarding
    # to the node's loopback port). "self" adds this host's or container's own
    # addresses, which is where a rootless container port forwarder connects
    # from: enable it only if a proxy in front of that forwarder always sets
    # the header.
    confidential_trusted_proxies: list[str] = Field(
        default_factory=list,
        env="CONFIDENTIAL_TRUSTED_PROXIES",
    )
    # Header a trusted proxy puts the client address in. For X-Forwarded-For the
    # rightmost entry over all its lines is used (the one the proxy added;
    # earlier entries come from the client). Other headers (X-Real-IP,
    # CF-Connecting-IP) are used as is, from their last line.
    confidential_client_ip_header: str = Field(
        default="x-forwarded-for", env="CONFIDENTIAL_CLIENT_IP_HEADER"
    )

    # Node info
    name: str = Field(default="ARoutstrNode", env="NAME")
    description: str = Field(default="A Routstr Node", env="DESCRIPTION")
    npub: str = Field(default="", env="NPUB")
    http_url: str = Field(default="", env="HTTP_URL")
    onion_url: str = Field(default="", env="ONION_URL")

    # Cashu
    # Mints a fresh node trusts out of the box. Setting CASHU_MINTS (env or
    # dashboard) replaces this list entirely; an explicitly empty value yields
    # an empty list (no trusted mints beyond primary_mint).
    cashu_mints: list[str] = Field(
        default_factory=lambda: list(DEFAULT_CASHU_MINTS), env="CASHU_MINTS"
    )
    receive_ln_address: str = Field(default="", env="RECEIVE_LN_ADDRESS")
    primary_mint: str = Field(default="", env="PRIMARY_MINT_URL")
    primary_mint_unit: str = Field(default="sat", env="PRIMARY_MINT_UNIT")
    mint_operation_concurrency: int = Field(
        default=4, ge=1, env="MINT_OPERATION_CONCURRENCY"
    )

    # Lightning payout configuration
    # Minimum available balance (in satoshis) before profit is paid out over
    # Lightning
    min_payout_sat: int = Field(default=210, gt=0, env="MIN_PAYOUT_SAT")
    # Gross payout budget in sats, including fees.
    max_payout_sat: int = Field(default=250_000, gt=0, env="MAX_PAYOUT_SAT")
    # Interval (seconds) between periodic payout attempts. Must be positive.
    payout_interval_seconds: int = Field(
        default=900, gt=0, env="PAYOUT_INTERVAL_SECONDS"
    )
    # Timeout (seconds) for individual mint API operations (melt, mint, swap,
    # checkstate). When a mint is slow or rate-limiting, operations are
    # cancelled after this delay instead of hanging indefinitely.
    mint_operation_timeout_seconds: int = Field(
        default=30, gt=0, env="MINT_OPERATION_TIMEOUT_SECONDS"
    )
    # Maximum concurrent API operations per mint. Actual mint quotas vary by
    # endpoint, so 429 responses drive adaptive cooldown instead of fixed RPM
    # pacing. 0 = unlimited concurrency.
    mint_max_concurrency: int = Field(default=4, ge=0, env="MINT_MAX_CONCURRENCY")
    # Max retries when a mint returns 429 or times out (exponential backoff).
    mint_retry_max_attempts: int = Field(default=3, ge=0, env="MINT_RETRY_MAX_ATTEMPTS")
    # Single-attempt deadline for any call to a mint the operator did not
    # configure. No retries: the sender chose that mint, not the operator.
    foreign_mint_operation_timeout_seconds: float = Field(
        default=5.0, gt=0, env="FOREIGN_MINT_OPERATION_TIMEOUT_SECONDS"
    )
    # Lightning settlement is not a normal mint round-trip. Give foreign-mint
    # melts a longer deadline without cooling the entire mint on timeout.
    foreign_mint_melt_timeout_seconds: float = Field(
        default=60.0, gt=0, env="FOREIGN_MINT_MELT_TIMEOUT_SECONDS"
    )
    # Process-wide cap on in-flight foreign-mint calls across all such mints, so
    # rotating hostnames cannot multiply the per-mint budget.
    foreign_mint_max_concurrency: int = Field(
        default=4, ge=1, env="FOREIGN_MINT_MAX_CONCURRENCY"
    )
    swap_reconcile_interval_seconds: int = Field(
        default=60, gt=0, env="SWAP_RECONCILE_INTERVAL_SECONDS"
    )

    # Pricing
    # Default behavior: derive pricing from MODELS
    # If fixed_pricing is True -> use fixed_cost_per_request and ignore tokens
    # If fixed_per_1k_* are set (non-zero) -> override model token pricing when model-based
    fixed_pricing: bool = Field(default=False, env="FIXED_PRICING")
    fixed_cost_per_request: int = Field(default=1, env="FIXED_COST_PER_REQUEST")
    fixed_per_1k_input_tokens: int = Field(default=0, env="FIXED_PER_1K_INPUT_TOKENS")
    fixed_per_1k_output_tokens: int = Field(default=0, env="FIXED_PER_1K_OUTPUT_TOKENS")
    exchange_fee: float = Field(default=1.005, env="EXCHANGE_FEE")
    upstream_provider_fee: float = Field(default=1.05, env="UPSTREAM_PROVIDER_FEE")
    tolerance_percentage: float = Field(default=1.0, env="TOLERANCE_PERCENTAGE")
    # Searches reserved for a web_search tool that sets no ``max_uses``; the
    # upstream then imposes no cap, so this bounds what the reservation covers.
    web_search_default_max_uses: int = Field(
        default=8, ge=0, env="WEB_SEARCH_DEFAULT_MAX_USES"
    )
    # Minimum per-request charge in millisatoshis when model pricing is free/zero
    min_request_msat: int = Field(default=1, env="MIN_REQUEST_MSAT")
    # Release reservations with an expired lease (left behind by a crashed or
    # restarted process) before serving. Lease-guarded, so it is safe with
    # several processes on one database; the background sweeper releases the
    # same reservations within a minute either way.
    reset_reserved_balance_on_startup: bool = Field(
        default=True, env="RESET_RESERVED_BALANCE_ON_STARTUP"
    )
    # Reservations older than this are considered leaked (client disconnect,
    # crash, abandoned stream) and released by the background sweeper and the
    # refund endpoint.
    stale_reservation_timeout_seconds: int = Field(
        default=300, env="STALE_RESERVATION_TIMEOUT_SECONDS"
    )
    # Background prune of dead (zero balance, never used) API keys.
    # Disabled by default (0); set DEAD_KEY_PRUNE_INTERVAL_SECONDS > 0 to
    # enable. Min-age is a grace period (default 1 week).
    dead_key_prune_interval_seconds: int = Field(
        default=0, env="DEAD_KEY_PRUNE_INTERVAL_SECONDS"
    )
    dead_key_min_age_seconds: int = Field(
        default=604_800, env="DEAD_KEY_MIN_AGE_SECONDS"
    )

    x_cashu_retry_unminted_refunds: bool = Field(
        default=False, env="X_CASHU_RETRY_UNMINTED_REFUNDS"
    )
    max_request_lifetime_seconds: float = Field(
        default=1800, gt=0, env="MAX_REQUEST_LIFETIME_SECONDS"
    )
    downstream_send_timeout_seconds: float = Field(
        default=60, gt=0, env="DOWNSTREAM_SEND_TIMEOUT_SECONDS"
    )
    request_cleanup_timeout_seconds: float = Field(
        default=30, gt=0, env="REQUEST_CLEANUP_TIMEOUT_SECONDS"
    )

    # Network
    cors_origins: list[str] = Field(default_factory=lambda: ["*"], env="CORS_ORIGINS")
    # Comma-separated METHOD:path pairs adding to the proxy's canonical
    # endpoint allowlist, e.g. "POST:v1/rerank,GET:batches". Only for upstreams
    # exposing an endpoint outside the OpenAI-compatible set; each addition
    # widens what the provider credential can be spent against, so wildcards
    # and prefixes are not supported.
    proxy_extra_allowed_paths: str = Field(default="", env="PROXY_EXTRA_ALLOWED_PATHS")
    # Bound the client request body: a slow or oversized upload otherwise blocks
    # the proxy before authentication and holds server resources for its duration.
    request_body_timeout_seconds: float = Field(
        default=30.0, gt=0, env="REQUEST_BODY_TIMEOUT_SECONDS"
    )
    max_request_body_bytes: int = Field(
        default=20 * 1024 * 1024, gt=0, env="MAX_REQUEST_BODY_BYTES"
    )
    tor_proxy_url: str = Field(default="socks5://127.0.0.1:9050", env="TOR_PROXY_URL")
    providers_refresh_interval_seconds: int = Field(
        default=0, env="PROVIDERS_REFRESH_INTERVAL_SECONDS"
    )
    pricing_refresh_interval_seconds: int = Field(
        default=120, env="PRICING_REFRESH_INTERVAL_SECONDS"
    )
    models_refresh_interval_seconds: int = Field(
        default=360, env="MODELS_REFRESH_INTERVAL_SECONDS"
    )
    # Routing-map rebuild cadence; carries DB ``ModelRow`` edits to sibling
    # workers. See docs/provider/configuration.md "Refresh cadences".
    model_maps_refresh_interval_seconds: int = Field(
        default=60, env="MODEL_MAPS_REFRESH_INTERVAL_SECONDS"
    )
    model_paths_refresh_interval_seconds: int = Field(
        default=600, env="MODEL_PATHS_REFRESH_INTERVAL_SECONDS"
    )
    enable_pricing_refresh: bool = Field(default=True, env="ENABLE_PRICING_REFRESH")
    enable_models_refresh: bool = Field(default=True, env="ENABLE_MODELS_REFRESH")
    enable_model_maps_refresh: bool = Field(
        default=True, env="ENABLE_MODEL_MAPS_REFRESH"
    )
    enable_model_paths_refresh: bool = Field(
        default=True, env="ENABLE_MODEL_PATHS_REFRESH"
    )
    # Where per-model usage multipliers (fast mode, US-only inference) come
    # from: "openrouter" or "none".
    usage_multiplier_source: str = Field(
        default="openrouter", env="USAGE_MULTIPLIER_SOURCE"
    )
    # Uncollected refund tokens are swept after ~6 months (180 days).
    # Fixed for now: not configurable via env or the settings DB/admin API
    # (empty env list disables env binding; see FIXED_FIELDS).
    refund_sweep_ttl_seconds: int = Field(default=15_552_000, env=[])
    refund_sweep_claim_timeout_seconds: int = Field(
        default=900, gt=0, env="REFUND_SWEEP_CLAIM_TIMEOUT_SECONDS"
    )
    # How long an open refund claim may sit before the reconciler asks the mint
    # what became of it. Doubles as the reconciler's per-row lease.
    refund_claim_timeout_seconds: int = Field(
        default=300, gt=0, env="REFUND_CLAIM_TIMEOUT_SECONDS"
    )
    refund_reconcile_interval_seconds: int = Field(
        default=60, gt=0, env="REFUND_RECONCILE_INTERVAL_SECONDS"
    )

    # Database connection-pool controls (advanced). Capacity defaults provide
    # headroom for Routstr's concurrent request and background-payment workload.
    # Pre-ping is enabled by the engine factory for networked backends; SQLite
    # can explicitly opt in. These fields are env-only below.
    database_pool_size: int = Field(default=10, ge=1, env="DATABASE_POOL_SIZE")
    database_max_overflow: int = Field(default=20, ge=0, env="DATABASE_MAX_OVERFLOW")
    database_pool_timeout: float = Field(
        default=30.0, gt=0, env="DATABASE_POOL_TIMEOUT"
    )
    database_pool_recycle: int = Field(default=1800, ge=0, env="DATABASE_POOL_RECYCLE")
    database_pool_pre_ping: bool = Field(default=False, env="DATABASE_POOL_PRE_PING")
    database_pool_hold_warn_seconds: float = Field(
        default=10.0, gt=0, env="DATABASE_POOL_HOLD_WARN_SECONDS"
    )
    database_busy_timeout: float = Field(
        default=30.0, gt=0, env="DATABASE_BUSY_TIMEOUT"
    )

    # Per-origin upstream connection pools. These fields are env-only below.
    upstream_max_connections: int = Field(
        default=200, ge=1, env="UPSTREAM_MAX_CONNECTIONS"
    )
    upstream_pool_timeout: float = Field(default=5.0, gt=0, env="UPSTREAM_POOL_TIMEOUT")
    upstream_read_timeout: float = Field(
        default=900.0, gt=0, env="UPSTREAM_READ_TIMEOUT"
    )

    # Logging
    log_level: str = Field(default="INFO", env="LOG_LEVEL")
    enable_console_logging: bool = Field(default=True, env="ENABLE_CONSOLE_LOGGING")
    slow_request_warn_seconds: float = Field(
        default=60.0, gt=0, env="SLOW_REQUEST_WARN_SECONDS"
    )

    # Other
    chat_completions_api_version: str = Field(
        default="", env="CHAT_COMPLETIONS_API_VERSION"
    )
    models_path: str = Field(default="models.json", env="MODELS_PATH")
    source: str = Field(default="", env="SOURCE")

    # Secrets / optional runtime controls
    provider_id: str = Field(default="", env="PROVIDER_ID")
    nsec: str = Field(default="", env="NSEC")

    # Discovery
    relays: list[str] = Field(default_factory=list, env="RELAYS")
    enable_analytics_sharing: bool = Field(default=True, env="ENABLE_ANALYTICS_SHARING")
    # Self-provision a Nostr identity on first boot when none is configured, so a
    # fresh node can announce itself without an operator pasting an nsec. Off by
    # default (an identity is the node's reputation and should normally be an
    # explicit, backed-up choice); the bundled compose stack turns it on.
    auto_generate_nsec: bool = Field(default=False, env="AUTO_GENERATE_NSEC")


def _normalize_settings_data(data: dict[str, Any]) -> dict[str, Any]:
    """Discard unknown keys from persisted settings."""
    normalized: dict[str, Any] = {}
    known_fields = Settings.__fields__

    for key, value in data.items():
        if key in known_fields:
            normalized[key] = value

    return normalized


# Secrets are credentials, not config: they live in the encrypted/hashed Secret
# store (and decrypted in-memory for runtime use), never in the persisted
# settings blob. ``admin_password`` is gone from the model entirely; ``nsec``
# remains a live field but is stripped from every blob write so it is never
# written back to plaintext. ``upstream_api_key`` is intentionally *not* here:
# it has no encrypted home yet (it is node-scoped today but really belongs on a
# provider), so stripping it would lose it on the next restart. It stays in the
# blob as before; encrypting it is follow-up work. See ``bootstrap_secrets`` and
# ``routstr.core.vault``.
SECRET_FIELDS = frozenset({"admin_password", "nsec"})

# Infrastructure the node needs *before* it can open a DB session — so it can
# never be configured from the DB (chicken-and-egg) and stays env-only. Unlike
# secrets (owned by bootstrap), these are excluded so the DB settings blob can
# neither store nor shadow them; env is always authoritative.
ENV_ONLY_FIELDS = frozenset(
    {
        # Widening the proxy's reachable upstream surface is a deployment
        # decision, not a runtime toggle: it changes what the provider
        # credential can be spent against. Keeping it env-only also lets the
        # proxy parse it once at import without going stale.
        "proxy_extra_allowed_paths",
        # Workers sharing a database must agree on whether a failed refund is
        # reopened for recovery or marked failed.
        "x_cashu_retry_unminted_refunds",
        "database_pool_size",
        "database_max_overflow",
        "database_pool_timeout",
        "database_pool_recycle",
        "database_pool_pre_ping",
        "database_pool_hold_warn_seconds",
        "database_busy_timeout",
        # Reconfiguring a live pool would disrupt in-flight streams.
        "upstream_max_connections",
        "upstream_pool_timeout",
        "upstream_read_timeout",
        # Boot-time provisioning switch: read before the DB is available and
        # must not be toggled from the persisted settings blob.
        "auto_generate_nsec",
        # A credential shared with the cu-sidecar: kept out of the settings
        # blob so it is never stored in plaintext or shadowed by a stale copy.
        "confidential_sidecar_token",
        # Decides at import whether the confidential routes are mounted; a
        # live or persisted value could only disagree with the mounted routes.
        "confidential_sidecar_url",
    }
)

# Deliberately hardcoded values: not configurable from env, the persisted
# settings blob, or the admin update API. Their in-code defaults always win.
FIXED_FIELDS = frozenset({"refund_sweep_ttl_seconds"})

_NON_PERSISTED_FIELDS = SECRET_FIELDS | ENV_ONLY_FIELDS | FIXED_FIELDS


def _strip_secret_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``data`` without secret or env-only fields.

    Both are kept out of the persisted settings blob: secrets for confidentiality,
    env-only fields (e.g. DB pool sizing) because they must never be sourced from
    the database.
    """
    return {k: v for k, v in data.items() if k not in _NON_PERSISTED_FIELDS}


def _apply_to_live_settings(data: dict[str, Any]) -> None:
    """Apply ``data`` onto the live ``settings`` for all in-process importers.

    Secrets are owned exclusively by ``bootstrap_secrets``, which runs first and
    has already decrypted the authoritative nsec into memory (importing any
    legacy plaintext on the way). Never re-apply secret fields from env/blob
    here: a non-empty but stale ``NSEC`` env var would otherwise override an nsec
    the vault has taken ownership of (e.g. after the operator rotates it in the
    UI), and an empty one would wipe the live value. Skip them entirely.
    """
    for k, v in data.items():
        if k in SECRET_FIELDS:
            continue
        setattr(settings, k, v)


def _compute_primary_mint(cashu_mints: list[str]) -> str:
    return cashu_mints[0] if cashu_mints else DEFAULT_CASHU_MINTS[0]


def derive_npub_from_nsec(nsec: str) -> str | None:
    """Derive the npub (bech32) from an nsec or 64-char hex private key, or None.

    Parsing is delegated to :func:`routstr.nostr.listing.nsec_to_keypair`, the
    single place that knows the nsec/hex formats (and already returns ``None`` on
    any unusable input); this only bech32-encodes the resulting public key. The
    contract stays "return None on unusable input", so a bad key never crashes
    boot.
    """
    try:
        from nostr_sdk import PublicKey

        from ..nostr.listing import nsec_to_keypair
    except ImportError:
        return None

    keypair = nsec_to_keypair(nsec)
    if keypair is None:
        return None
    _privkey_hex, pubkey_hex = keypair

    try:
        return PublicKey.parse(pubkey_hex).to_bech32()
    except (ValueError, AttributeError):
        return None


def resolve_bootstrap() -> Settings:
    base = Settings()  # Reads env with custom parse_env_var
    # Back-compat env mapping
    try:
        # Map MODEL_BASED_PRICING -> fixed_pricing (inverted)
        if "MODEL_BASED_PRICING" in os.environ and "FIXED_PRICING" not in os.environ:
            mbp_raw = os.environ.get("MODEL_BASED_PRICING", "").strip().lower()
            mbp = mbp_raw in {"1", "true", "yes", "on"}
            base.fixed_pricing = not mbp
        # Map COST_PER_REQUEST -> fixed_cost_per_request if new not provided
        if (
            "COST_PER_REQUEST" in os.environ
            and "FIXED_COST_PER_REQUEST" not in os.environ
        ):
            try:
                base.fixed_cost_per_request = int(
                    os.environ["COST_PER_REQUEST"].strip()
                )
            except Exception:
                pass
        # Map COST_PER_1K_* -> FIXED_PER_1K_*
        if (
            "COST_PER_1K_INPUT_TOKENS" in os.environ
            and "FIXED_PER_1K_INPUT_TOKENS" not in os.environ
        ):
            try:
                base.fixed_per_1k_input_tokens = int(
                    os.environ["COST_PER_1K_INPUT_TOKENS"].strip()
                )
            except Exception:
                pass
        if (
            "COST_PER_1K_OUTPUT_TOKENS" in os.environ
            and "FIXED_PER_1K_OUTPUT_TOKENS" not in os.environ
        ):
            try:
                base.fixed_per_1k_output_tokens = int(
                    os.environ["COST_PER_1K_OUTPUT_TOKENS"].strip()
                )
            except Exception:
                pass
    except Exception:
        pass
    if not base.onion_url:
        try:
            from ..nostr.listing import discover_onion_url_from_tor  # type: ignore

            discovered = discover_onion_url_from_tor()
            if discovered:
                base.onion_url = discovered
        except Exception:
            pass
    # Derive NPUB from NSEC if not provided
    if not base.npub and base.nsec:
        npub = derive_npub_from_nsec(base.nsec)
        if npub:
            base.npub = npub
    if not base.cors_origins:
        base.cors_origins = ["*"]
    if not base.primary_mint:
        base.primary_mint = _compute_primary_mint(base.cashu_mints)
    return base


class SettingsRow(BaseModel):
    id: int
    data: dict[str, Any]
    updated_at: datetime | None = None


# Single, concrete settings instance that callers import directly
settings: Settings = resolve_bootstrap()

SETTINGS_BOOTSTRAP_LOCK_KEY = 0x726F757473747222
_SETTINGS_UPDATE_ATTEMPTS = 5


class SettingsConflictError(RuntimeError):
    """Concurrent workers repeatedly changed settings before this save."""


class SettingsService:
    _current: Settings | None = None
    _lock: asyncio.Lock = asyncio.Lock()

    @classmethod
    def get(cls) -> Settings:
        if cls._current is None:
            raise RuntimeError("SettingsService not initialized")
        return cls._current

    @classmethod
    async def initialize(cls, db_session: AsyncSession) -> Settings:
        async with cls._lock:
            from sqlmodel import text

            if db_session.get_bind().dialect.name == "postgresql":
                # cls._lock only covers one process. Workers booting together
                # would otherwise all see no row and race to insert id=1.
                await db_session.exec(  # type: ignore
                    text("SELECT pg_advisory_xact_lock(:key)").bindparams(
                        key=SETTINGS_BOOTSTRAP_LOCK_KEY
                    )
                )
            await db_session.exec(  # type: ignore
                text(
                    "CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, data TEXT NOT NULL, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
                )
            )

            row = await db_session.exec(  # type: ignore
                text("SELECT id, data, updated_at FROM settings WHERE id = 1")
            )
            row = row.first()
            env_resolved = resolve_bootstrap()

            if row is None:
                # bootstrap_secrets may have generated/imported an identity that
                # is absent from env. Use its authoritative live nsec, just as
                # in the existing-row path, before persisting or applying npub.
                if settings.nsec:
                    derived_npub = derive_npub_from_nsec(settings.nsec)
                    if derived_npub:
                        env_resolved.npub = derived_npub
                await db_session.exec(  # type: ignore
                    text(
                        "INSERT INTO settings (id, data, updated_at) VALUES (1, :data, :updated_at)"
                    ).bindparams(
                        data=json.dumps(_strip_secret_fields(env_resolved.dict())),
                        updated_at=datetime.now(timezone.utc),
                    )
                )
                await db_session.commit()
                cls._current = settings
                # Update the existing instance in-place for all live importers
                _apply_to_live_settings(env_resolved.dict())
                return cls._current

            db_id, db_data, _updated_at = row
            try:
                db_json_raw = (
                    json.loads(db_data) if isinstance(db_data, str) else dict(db_data)
                )
                if not isinstance(db_json_raw, dict):
                    db_json_raw = {}
            except Exception:
                db_json_raw = {}
            db_json = _normalize_settings_data(db_json_raw)

            valid_fields = set(env_resolved.dict().keys())
            merged_dict: dict[str, Any] = dict(env_resolved.dict())
            merged_dict.update(
                {
                    k: v
                    for k, v in db_json.items()
                    if v not in (None, "", [], {})
                    and k in valid_fields
                    and k not in ENV_ONLY_FIELDS
                    and k not in FIXED_FIELDS
                }
            )
            merged_dict = Settings(**merged_dict).dict()

            # Ensure primary_mint is consistent with cashu_mints if not explicitly set
            if not merged_dict.get("primary_mint"):
                merged_dict["primary_mint"] = _compute_primary_mint(
                    merged_dict.get("cashu_mints", [])
                )

            # Keep npub consistent with the live nsec. bootstrap_secrets has
            # already run and holds the single authoritative nsec (decrypted from
            # the encrypted store, or freshly imported). merged_dict starts from
            # the env/blob, which may carry a STALE nsec — and therefore a stale
            # derived npub — after the vault took ownership. Derive from the live
            # value and OVERRIDE, not just fill: otherwise the node keeps the
            # vault's private key but announces the old env key's npub (npub is a
            # pure derivation of nsec, never configured independently of it).
            if settings.nsec:
                derived_npub = derive_npub_from_nsec(settings.nsec)
                if derived_npub:
                    merged_dict["npub"] = derived_npub

            # Persist without secrets; compare against the stripped target so a
            # legacy blob that still carries plaintext secrets gets rewritten
            # (and thereby sunset) even when its non-secret values are unchanged.
            persisted = _strip_secret_fields(merged_dict)
            if db_json_raw != persisted:
                await db_session.exec(  # type: ignore
                    text(
                        "UPDATE settings SET data = :data, updated_at = :updated_at WHERE id = 1"
                    ).bindparams(
                        data=json.dumps(persisted),
                        updated_at=datetime.now(timezone.utc),
                    )
                )
                await db_session.commit()

            # Update the existing instance in-place for all live importers
            # (keeps the decrypted nsec live in memory).
            _apply_to_live_settings(merged_dict)
            cls._current = settings
            return cls._current

    @classmethod
    async def update(
        cls, partial: dict[str, Any], db_session: AsyncSession
    ) -> Settings:
        async with cls._lock:
            current = cls.get()
            sanitized_partial = {
                k: v
                for k, v in _normalize_settings_data(partial).items()
                if k not in FIXED_FIELDS
            }
            from sqlmodel import text

            for _attempt in range(_SETTINGS_UPDATE_ATTEMPTS):
                row = await db_session.exec(  # type: ignore
                    text("SELECT data FROM settings WHERE id = 1")
                )
                row = row.first()
                if row is None:
                    raise RuntimeError("Settings row missing")
                seen = row[0]
                # Build on the saved document: another worker may have saved
                # since this one loaded, and its choices must survive this edit.
                stored = (
                    _strip_secret_fields(_normalize_settings_data(json.loads(seen)))
                    if isinstance(seen, str)
                    else {}
                )
                candidate = Settings(
                    **{**current.dict(), **stored, **sanitized_partial}
                )

                # Ensure primary_mint reflects candidate mints if missing
                if not candidate.primary_mint:
                    candidate.primary_mint = _compute_primary_mint(
                        candidate.cashu_mints
                    )

                saved = await db_session.exec(  # type: ignore
                    text(
                        "UPDATE settings SET data = :data, updated_at = :updated_at "
                        "WHERE id = 1 AND data = :seen"
                    ).bindparams(
                        data=json.dumps(_strip_secret_fields(candidate.dict())),
                        updated_at=datetime.now(timezone.utc),
                        seen=seen,
                    )
                )
                if saved.rowcount == 1:
                    break
                await db_session.rollback()
            else:
                raise SettingsConflictError(
                    "Settings changed concurrently; reload and retry the save"
                )
            if (
                "enable_analytics_sharing" in sanitized_partial
                and not candidate.enable_analytics_sharing
            ):
                # Saved with the opt-out, so a worker that read older flags
                # cannot activate sharing after it.
                from ..nostr.analytics_v2_delivery import fence_analytics_v2_opt_out

                await fence_analytics_v2_opt_out(db_session)
            await db_session.commit()
            # Update in-place. Env-only fields (e.g. DB pool sizing) are never
            # applied here: the engine pool is already built at boot from env,
            # so letting an update mutate the live value would only make it
            # diverge from the running pool.
            for k, v in candidate.dict().items():
                if k in ENV_ONLY_FIELDS:
                    continue
                setattr(settings, k, v)
            cls._current = settings
            return settings

    @classmethod
    async def refresh(cls, db_session: AsyncSession, fields: tuple[str, ...]) -> None:
        """Adopt saved fields; an update only reaches the worker that made it."""
        from sqlmodel import text

        async with cls._lock:
            row = await db_session.exec(text("SELECT data FROM settings WHERE id = 1"))  # type: ignore
            row = row.first()
            if row is None:
                return
            data = json.loads(row[0]) if isinstance(row[0], str) else dict(row[0])
            if not isinstance(data, dict):
                raise ValueError("Stored settings must be an object")
            saved = _strip_secret_fields(_normalize_settings_data(data))
            refreshed = {name: saved[name] for name in fields if name in saved}
            # Validate all requested values before changing any live field. In
            # particular, a saved string "false" must never become a truthy flag.
            candidate = Settings(**{**settings.dict(), **refreshed})
            for name in refreshed:
                setattr(settings, name, getattr(candidate, name))

    @classmethod
    async def reload_from_db(cls, db_session: AsyncSession) -> Settings:
        async with cls._lock:
            from sqlmodel import text

            row = await db_session.exec(text("SELECT data FROM settings WHERE id = 1"))  # type: ignore
            row = row.first()
            if row is None:
                raise RuntimeError("Settings row missing")
            (data_str,) = row
            data = json.loads(data_str) if isinstance(data_str, str) else dict(data_str)
            valid_fields = set(settings.dict().keys())
            # Update in-place
            for k, v in data.items():
                if k in valid_fields and k not in FIXED_FIELDS:
                    setattr(settings, k, v)
            cls._current = settings
            return settings


async def _read_raw_settings_blob(db_session: AsyncSession) -> dict[str, Any]:
    """Best-effort read of the raw persisted settings JSON (may not exist yet)."""
    from sqlmodel import text

    try:
        result = await db_session.exec(  # type: ignore
            text("SELECT data FROM settings WHERE id = 1")
        )
        row = result.first()
    except Exception:
        return {}
    if row is None:
        return {}
    (data_str,) = row
    try:
        data = json.loads(data_str) if isinstance(data_str, str) else dict(data_str)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _legacy_plaintext(
    raw_blob: dict[str, Any], env_name: str, blob_key: str
) -> str | None:
    """Legacy plaintext for a secret: env first, then the old settings blob."""
    env_value = os.environ.get(env_name)
    if env_value:
        return env_value
    blob_value = raw_blob.get(blob_key)
    if isinstance(blob_value, str) and blob_value:
        return blob_value
    return None


async def bootstrap_secrets(db_session: AsyncSession) -> None:
    """Move node secrets into the encrypted/hashed Secret store at startup.

    Per secret:
      * column already set -> use it (the nsec is decrypted into the in-memory
        ``settings``; a wrong ROUTSTR_SECRET_KEY surfaces as a clear fail-fast).
      * column empty but legacy plaintext exists (env, or the old settings
        blob) -> transform it (hash the password / encrypt the nsec) into the
        column.
      * nothing (admin password only) -> generate a strong random password,
        hash it, and log it once with the /admin URL.
    """
    from cryptography.fernet import InvalidToken
    from sqlmodel import col, update

    from . import vault
    from .db import NsecState, Secret, get_secret

    raw_blob = await _read_raw_settings_blob(db_session)
    secret = await get_secret(db_session)
    changed = False

    # Admin password — one-way scrypt hash.
    if secret.admin_password_hash is None:
        legacy_password = _legacy_plaintext(
            raw_blob, "ADMIN_PASSWORD", "admin_password"
        )
        if legacy_password:
            secret.admin_password_hash = vault.hash_password(legacy_password)
            changed = True
        else:
            generated = secrets.token_urlsafe(24)
            # Claim the empty slot atomically: only the worker whose UPDATE flips
            # NULL -> hash owns the generated password and announces it. On a
            # shared DB a racing worker gets rowcount 0, so it neither clobbers
            # the winner's hash (which the operator may already be using) nor
            # prints a second password that would never work.
            claim_stmt = (
                update(Secret)
                .where(col(Secret.id) == 1)
                .where(col(Secret.admin_password_hash).is_(None))
                .values(
                    admin_password_hash=vault.hash_password(generated),
                    updated_at=int(time.time()),
                )
            )
            result = await db_session.exec(claim_stmt)  # type: ignore[call-overload]
            await db_session.commit()
            await db_session.refresh(secret)
            if result.rowcount == 1:
                admin_url = (settings.http_url or "http://localhost:8000").rstrip("/")
                # Print to stdout rather than the logger: the operator must see
                # this once (e.g. `docker compose logs`), but it must not be
                # persisted into the on-disk log files the logger also writes to.
                print(
                    "No admin password set; generated a temporary one (shown "
                    f"only now): {generated}\nLog in at {admin_url}/admin and "
                    "change it from the dashboard settings.",
                    flush=True,
                )

    # Nostr nsec — reversible Fernet encryption. ``nsec_state`` is the single
    # source of truth for ownership, so "intentionally cleared" is never
    # conflated with "never migrated" (the bug the old bool could not encode).
    if secret.nsec_state == NsecState.encrypted:
        # The vault owns the identity: decrypt the ciphertext, never re-read
        # env/blob. A missing ciphertext here means the row is inconsistent (a
        # failed write or manual edit); fail fast rather than silently dropping
        # the identity and falling back to a stale legacy copy.
        if secret.encrypted_nsec is None:
            raise RuntimeError(
                "nsec_state is 'encrypted' but no ciphertext is stored; the "
                "secrets row is inconsistent. Refusing to boot rather than "
                "silently resurrecting a stale legacy NSEC."
            )
        try:
            settings.nsec = vault.decrypt(secret.encrypted_nsec)
        except InvalidToken as exc:
            raise RuntimeError(
                "Stored nsec cannot be decrypted with the current "
                "ROUTSTR_SECRET_KEY. The key changed, or this database came from "
                "another node. Restore the original ROUTSTR_SECRET_KEY to recover."
            ) from exc
    elif secret.nsec_state == NsecState.cleared:
        # The operator emptied the identity via the admin API. A fresh process
        # has already reloaded a stale ``NSEC`` from env/blob into the live
        # settings (and may have derived its npub); actively clear both so the
        # cleared store wins rather than silently resurrecting the old identity.
        settings.nsec = ""
        settings.npub = ""
    else:  # NsecState.legacy — the vault has not taken ownership yet.
        # Import any legacy plaintext (env, or the old settings blob) exactly
        # once. Encryption at rest is mandatory, but a missing key is
        # provisioned, not fatal: vault.encrypt generates and persists a master
        # key (with a loud one-time operator notice) when none was supplied, so
        # an upgrading node keeps running. The nsec is never stored in plaintext.
        legacy_nsec = _legacy_plaintext(raw_blob, "NSEC", "nsec")
        if legacy_nsec:
            secret.encrypted_nsec = vault.encrypt(legacy_nsec)
            secret.nsec_state = NsecState.encrypted
            settings.nsec = legacy_nsec
            changed = True
        elif settings.auto_generate_nsec:
            # Self-provision an identity so a fresh node can announce itself with
            # no manual setup. Claim the empty legacy slot atomically (same
            # reason as the admin password): a racing worker must not generate a
            # second, different identity and overwrite the winner's.
            from ..nostr.sdk import generate_keypair

            generated_nsec, generated_npub = generate_keypair()
            claim_stmt = (
                update(Secret)
                .where(col(Secret.id) == 1)
                .where(col(Secret.nsec_state) == NsecState.legacy)
                .where(col(Secret.encrypted_nsec).is_(None))
                .values(
                    encrypted_nsec=vault.encrypt(generated_nsec),
                    nsec_state=NsecState.encrypted,
                    updated_at=int(time.time()),
                )
            )
            result = await db_session.exec(claim_stmt)  # type: ignore[call-overload]
            await db_session.commit()
            await db_session.refresh(secret)
            if result.rowcount == 1:
                settings.nsec = generated_nsec
                settings.npub = generated_npub
                # Announce only the public identity. stdout is captured by
                # `docker compose logs`, so the nsec must never be echoed there;
                # the operator retrieves it on demand with
                # scripts/reveal_nsec.py (which needs ROUTSTR_SECRET_KEY).
                print(
                    "No Nostr identity configured; generated one and stored it "
                    "encrypted in the database.\n"
                    f"  npub: {generated_npub}\n"
                    "Retrieve the nsec later with scripts/reveal_nsec.py "
                    "(requires ROUTSTR_SECRET_KEY).",
                    flush=True,
                )
            elif secret.encrypted_nsec:
                # Lost the race: adopt whatever the winner stored so this worker
                # holds the same identity instead of an empty one.
                settings.nsec = vault.decrypt(secret.encrypted_nsec)

    # Derive npub from whatever nsec we now hold, if not already known.
    if settings.nsec and not settings.npub:
        npub = derive_npub_from_nsec(settings.nsec)
        if npub:
            settings.npub = npub

    if changed:
        secret.updated_at = int(time.time())
        db_session.add(secret)
        await db_session.commit()
