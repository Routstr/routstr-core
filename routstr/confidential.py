"""Confidential-upstream mode (protocol v3): the node's offer and billing glue.

In this mode the client is the TLS 1.3 client of the upstream provider through
the node: a separate cu-sidecar relays the TLS records, writes the one record
that carries the provider API key and verifies the zero-knowledge proofs. The
node never sees the prompt or the response.

The unit is a **connection** (one two-party handshake) that carries
**requests**: one on framing ``"1.1"`` (HTTP/1.1 to the provider), many
sequential ones on framing ``"2"`` (HTTP/2). The signed offer lists the
framings the sidecar serves (``http``).

Billing reuses the node's normal path, like the EHBP/Tinfoil opaque-body flow:
the client authenticates with an ordinary bearer (``sk-`` key or Cashu token).
The setup reserves the offer's connection deposit (``reserve_deposit``); each
request reserves the full-context prompt plus the pinned completion cap with
``pay_for_request`` (``reserve``), is charged the π_C3S-verified usage at the
rates frozen from the signed offer it names, and is released when the
upstream never ran. Refunds of unused balance are the existing
``/v1/balance/refund``.

Pricing of the node's own work:
``CONFIDENTIAL_RATE_SURCHARGE_PCT`` raises the per-token rates of the signed
offer; ``CONFIDENTIAL_SESSION_FEE_MSAT`` is a flat fee charged once per
connection, with its first settlement: on top of the usage of a completed
request, and alone for a provider refusal caused by the provider's or the
node's own state (401/402/403/429/503);
``CONFIDENTIAL_ABANDON_FEE_MSAT`` (≥ the session fee, defaulting to it) is
charged instead for any other 4xx (a request the provider rejected) and when
a request the sidecar accepted is dropped before the provider had it; any
other 5xx (500/502/504 …) is charged the full reservation, since the provider
may have billed work. A request's reservation includes the larger of the two.
A client accepts both by echoing the signed offer's ``session_fee_msat`` and
``abandon_fee_msat`` in each request; a request that does not is refused.
``CONFIDENTIAL_CONNECTION_DEPOSIT_MSAT`` (default: the larger of the abandon
fee, the session fee and 1000 msat; 0 = none) is the deposit a setup reserves:
released by the connection's first settlement, charged when the connection
ends without one unless the node, the sidecar or the provider failed.

Image generation (``kind: "images"``) is offered when the sidecar's offer has
an ``endpoints.images`` block: the signed offer lists, per image model, the
variants it can price (pinned tier and format) at a flat msat per image. The
request's suffix pins model, count and variant, π_WIN proves it, and the
charge is that flat price × count plus the session fee if still due. A
success needs no disclosure (the sidecar reports ``usage.flat``); a provider
error uses the same error-head disclosure as chat.

``CONFIDENTIAL_RESERVE_MARGIN_TOKENS`` (default 16) completion tokens are
reserved beyond the pinned cap, because a provider may bill a few more than
``max_tokens`` and the charge is capped at the reservation. The margin only
enlarges the hold (it is in the signed offer, so a client can size its
balance); the charge is still the usage the provider reported.

Not offered under ``FIXED_PRICING``: a flat per-request price cannot cover
an opaque request of up to the model's full context, so the offer endpoint
refuses (and logs why) and setups are refused.

Inert unless ``CONFIDENTIAL_SIDECAR_URL`` is set.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any, TypeGuard
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, HTTPException
from sqlalchemy.exc import SQLAlchemyError

from .core import get_logger
from .core.settings import settings

logger = get_logger(__name__)

# Wire-protocol version. Exactly this one is spoken: an older client is told
# to upgrade (``UPGRADE_REQUIRED``), an older sidecar gets no offer.
CONFIDENTIAL_VERSION = 3
UPGRADE_REQUIRED = {
    "type": "error",
    "status": 426,
    "reason": "upgrade_required",
    "min_v": CONFIDENTIAL_VERSION,
    "detail": "this node speaks routstr-confidential v3; update your client",
}
# The framings of the inner connection to the provider (always these strings).
FRAMINGS = ("2", "1.1")

# Images per confidential image request (the count the suffix pins), and the
# only output format offered: WebP is the smallest response.
IMAGE_MAX_COUNT = 4
IMAGE_IDLE_RANGE = (30, 600)
IMAGE_FORMAT = "webp"
DEFAULT_IMAGE_COUNT_KEY = "variants"

# Connections: the idle timeout when the setting is unusable, the sidecar's
# idle limit when its ``h2`` block names none, the smallest default deposit,
# and the name a charged connection deposit is booked under (it is not a
# model).
DEFAULT_IDLE_TIMEOUT_S = 120
DEFAULT_SIDECAR_IDLE_S = 300
# How much earlier than the sidecar the node ends an idle connection. The
# sidecar's idle time starts at its own ``head_written``, before the node
# hears of it, and a request the node accepts must still reach the sidecar
# (after its reservation) before the sidecar's limit: else the sidecar closes
# the connection as idle under a request the client sent in time, which
# would read as the client abandoning it.
SIDECAR_IDLE_MARGIN_S = 10
# The node's idle time is at least ``MIN_IDLE_TIMEOUT_S`` and at most the
# sidecar's ``h2.idle_secs`` less the margin, so framing "2" needs a sidecar
# idle limit of at least ``MIN_SIDECAR_IDLE_S``. A sidecar offer below it is
# not served over framing "2" (the margin is never shrunk to fit).
MIN_IDLE_TIMEOUT_S = 10
MIN_SIDECAR_IDLE_S = MIN_IDLE_TIMEOUT_S + SIDECAR_IDLE_MARGIN_S
MIN_DEFAULT_DEPOSIT_MSAT = 1000
DEPOSIT_MODEL_ID = "confidential-connection"

# Upstream HTTP errors answered before any inference starts, so the request
# itself is not billed once the error head is disclosed under π_C3S.
UNBILLED_ERROR_STATUSES = frozenset(range(400, 500)) | {503}
# Of those, the ones the provider's or the node's own state caused: only the
# session fee. That is rate limiting and capacity (429, 503), and the node's
# provider account (401, 403: the key the node wrote is missing, revoked or
# not entitled; 402: its credit ran out), which only the operator can fix.
# Every other 4xx is a request the provider rejected after the node did the
# session's 2PC, so the client pays the abandon fee, as for a session it
# never used; otherwise a deliberately invalid body would be a free way to
# make the node work.
PROVIDER_REFUSAL_STATUSES = frozenset({401, 402, 403, 429, 503})
# A stream the provider refused without processing it, framing "2"
# (``disclose_reset``: RST_STREAM(REFUSED_STREAM) on it, or GOAWAY with a
# last-stream-id below it, RFC 9113 §8.7): settled like a 429.
REFUSAL_FRAMES = frozenset({"rst_stream", "goaway"})

# A 4K image takes the provider long enough (a busy one took 44 s and 5.9 MB as
# base64) that several in one response could outlast the provider's idle
# limits or the response cap: such variants are offered one image at a time.
IMAGE_MAX_COUNT_BY_RESOLUTION = {"4K": 1}

# The offer fetch sits on the unauthenticated ``/v1/models`` path: keep it short,
# remember failures briefly and serve the last good offer while it is not stale
# (the sidecar offer is static for one sidecar run).
_SIDECAR_TIMEOUT = httpx.Timeout(3.0)
_SIDECAR_OFFER_TTL_S = 30.0
_SIDECAR_OFFER_STALE_S = 600.0
_SIDECAR_FAILURE_TTL_S = 10.0


def session_fee_msat() -> int:
    """The configured flat fee per confidential connection (msat, ≥ 0)."""
    try:
        return max(0, int(settings.confidential_session_fee_msat or 0))
    except (TypeError, ValueError):
        return 0


def abandon_fee_msat() -> int:
    """The fee (msat) for a session that ends without a request reaching the
    provider: the configured abandon fee, never below the session fee (and
    equal to it when unset)."""
    try:
        fee = max(0, int(settings.confidential_abandon_fee_msat or 0))
    except (TypeError, ValueError):
        fee = 0
    return max(fee, session_fee_msat())


def connection_deposit_msat() -> int:
    """The deposit (msat, ≥ 0) reserved when a connection is opened: the
    configured value (0 = no deposit), or, when it is unset (-1), the largest
    of the abandon fee, the session fee and 1000 msat. A deposit above zero
    is at least the node's minimum reservation."""
    try:
        deposit = int(settings.confidential_connection_deposit_msat)
    except (TypeError, ValueError):
        deposit = -1
    if deposit < 0:
        deposit = max(abandon_fee_msat(), session_fee_msat(), MIN_DEFAULT_DEPOSIT_MSAT)
    if deposit <= 0:
        return 0
    return max(deposit, int(settings.min_request_msat))


def evict_unused_after_s() -> int:
    """The minimum age (seconds) of an unused connection before a newer
    setup may close it under slot pressure; 0 never closes one."""
    try:
        return max(0, int(settings.confidential_evict_unused_after_s))
    except (TypeError, ValueError):
        return 0


def idle_timeout_s(side: dict[str, Any]) -> int:
    """Seconds without a request in flight after which the node closes a
    framing-``"2"`` connection: the configured value (at least
    ``MIN_IDLE_TIMEOUT_S``), never above the sidecar's own idle limit less
    ``SIDECAR_IDLE_MARGIN_S`` when it serves that framing (``side`` is the
    sidecar offer). ``h2_block`` serves framing "2" only from a sidecar whose
    limit is at least ``MIN_SIDECAR_IDLE_S``, so both bounds always hold."""
    try:
        idle = max(MIN_IDLE_TIMEOUT_S, int(settings.confidential_idle_timeout_s))
    except (TypeError, ValueError):
        idle = DEFAULT_IDLE_TIMEOUT_S
    block = h2_block(side)
    if block is not None:
        side_idle = sidecar_idle_secs(block)
        if side_idle is not None:
            idle = min(idle, side_idle - SIDECAR_IDLE_MARGIN_S)
    return idle


def reserve_margin_tokens() -> int:
    """Completion tokens reserved beyond the pinned cap (≥ 0)."""
    try:
        return max(0, int(settings.confidential_reserve_margin_tokens or 0))
    except (TypeError, ValueError):
        return 0


def rate_surcharge_pct() -> float:
    """The configured surcharge on per-token rates (percent, ≥ 0)."""
    try:
        pct = float(settings.confidential_rate_surcharge_pct or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return pct if math.isfinite(pct) and pct > 0 else 0.0


def surcharged(entry: dict[str, Any], pct: float) -> dict[str, Any]:
    """``entry``'s rates, its tiers' included, raised by ``pct`` percent
    (unchanged at 0)."""
    if pct <= 0:
        return dict(entry)
    factor = 1.0 + pct / 100.0

    def raised(rates: dict[str, Any]) -> dict[str, Any]:
        return {
            k: v if k in ("above", "tiers") else float(v) * factor
            for k, v in rates.items()
        }

    out = raised(entry)
    if "tiers" in entry:
        out["tiers"] = [raised(tier) for tier in entry["tiers"]]
    return out


def pricing_fields(fee_msat: int, abandon_msat: int, pct: float) -> dict[str, Any]:
    """The offer/receipt fields for the confidential pricing; empty when off,
    so a node with the defaults signs exactly the payload it signed before."""
    out: dict[str, Any] = {}
    if fee_msat > 0:
        out["session_fee_msat"] = int(fee_msat)
    if abandon_msat > 0:
        out["abandon_fee_msat"] = int(abandon_msat)
    if pct > 0:
        out["rate_surcharge_pct"] = pct
    return out


# A signed offer stays valid (``offer_sig`` of a setup or request) this long
# after it was last served (not after it was signed), and while a connection
# opened on it is alive; at most this many unpinned ones are kept.
SIGNED_OFFER_TTL_S = 600.0
SIGNED_OFFER_MAX = 512


def to_ws_url(url: str) -> str:
    """``http``→``ws`` and ``https``→``wss``; only the scheme changes."""
    parts = urlsplit(url)
    scheme = {"http": "ws", "https": "wss"}.get(parts.scheme, parts.scheme)
    return urlunsplit(parts._replace(scheme=scheme))


def warn_unprotected_sidecar() -> None:
    """Log when the sidecar is reached off loopback without a token: the
    sidecar refuses such a node, and anyone who can reach it spends the key."""
    host = (urlsplit(settings.confidential_sidecar_url).hostname or "").lower()
    loopback = host == "localhost" or host == "::1" or host.startswith("127.")
    if not loopback and not settings.confidential_sidecar_token:
        logger.error(
            "confidential: CONFIDENTIAL_SIDECAR_URL is not on loopback but "
            "CONFIDENTIAL_SIDECAR_TOKEN is empty; the sidecar requires the token"
        )
    elif not loopback:
        # The sidecar serves plain HTTP: the token (which lets its holder
        # spend the provider key) crosses this hop unencrypted.
        logger.warning(
            "confidential: the sidecar is not on loopback; its token is sent "
            "unencrypted, so the network to it must be private (a container "
            "network, a WireGuard or SSH tunnel)"
        )


def sidecar_headers() -> dict[str, str]:
    """The node's credential for the sidecar (empty when no token is set)."""
    token = settings.confidential_sidecar_token
    return {"Authorization": f"Bearer {token}"} if token else {}


# ---------------------------------------------------------------------------
# Signing (node Nostr key)
# ---------------------------------------------------------------------------


def canonical_json(obj: Any) -> bytes:
    """Deterministic JSON for signatures (sorted keys, no whitespace)."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def node_pubkey_hex() -> str | None:
    from .nostr.listing import nsec_to_keypair

    kp = nsec_to_keypair((settings.nsec or "").strip()) if settings.nsec else None
    return kp[1] if kp else None


def sign_payload(payload: Any) -> str | None:
    """BIP-340 Schnorr over ``sha256(canonical_json(payload))`` with the node key."""
    from nostr_sdk import Keys

    from .nostr.listing import nsec_to_keypair

    kp = nsec_to_keypair((settings.nsec or "").strip()) if settings.nsec else None
    if kp is None:
        return None
    digest = hashlib.sha256(canonical_json(payload)).digest()
    return Keys.parse(kp[0]).sign_schnorr(digest)


# ---------------------------------------------------------------------------
# Sidecar offer and model selection
# ---------------------------------------------------------------------------


class OfferError(Exception):
    """The node cannot assemble an offer (sidecar unreachable or malformed)."""


class OfferRefused(OfferError):
    """The sidecar answered, but with an offer this node must not serve
    (malformed, not settling through the node, another protocol version).
    Unlike an unreachable sidecar, this drops the last good offer at once."""


class FixedPricingRefused(OfferError):
    """``FIXED_PRICING`` is on: confidential mode is not offered."""


FIXED_PRICING_REFUSAL = (
    "confidential mode is not offered under FIXED_PRICING: a flat "
    "per-request price cannot cover an opaque full-context request"
)
_FIXED_PRICING_LOGGED = {"done": False}


def refuse_fixed_pricing() -> None:
    """Raise ``FixedPricingRefused`` (logged once per process) under fixed
    pricing. The node cannot read the prompt, so its reservation must cover
    the model's whole context; a flat per-request price would cap the charge
    of a full-context request at that price."""
    if not settings.fixed_pricing:
        _FIXED_PRICING_LOGGED["done"] = False
        return
    if not _FIXED_PRICING_LOGGED["done"]:
        _FIXED_PRICING_LOGGED["done"] = True
        logger.warning("confidential: %s; no offer is served", FIXED_PRICING_REFUSAL)
    raise FixedPricingRefused(FIXED_PRICING_REFUSAL)


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_sidecar_offer(data: Any) -> None:
    """Shape checks on the fields the node reads from the sidecar offer."""
    if not isinstance(data, dict) or not isinstance(data.get("head_template"), str):
        raise OfferRefused("sidecar offer is malformed")
    cap = data.get("max_tokens_cap", 4096)
    if not _is_int(cap) or cap < 1:
        raise OfferRefused("sidecar offer is malformed: max_tokens_cap")
    key_length = data.get("key_length", 0)
    if not _is_int(key_length) or key_length < 0:
        raise OfferRefused("sidecar offer is malformed: key_length")
    model_allowlist(data)  # raises OfferRefused when malformed
    chat_model_filter(data)  # likewise
    sidecar_framings(data)


async def fetch_sidecar_offer() -> dict[str, Any]:
    base = settings.confidential_sidecar_url.rstrip("/")
    if not base:
        raise OfferRefused("confidential sidecar is not configured")
    async with httpx.AsyncClient(timeout=_SIDECAR_TIMEOUT) as client:
        resp = await client.get(f"{base}/offer", headers=sidecar_headers())
        resp.raise_for_status()
        data = resp.json()
    validate_sidecar_offer(data)
    version = sidecar_protocol_version(data)
    if version != CONFIDENTIAL_VERSION:
        # A sidecar of another protocol version: offering it would hand
        # clients a protocol this node does not relay.
        logger.error(
            "confidential: the sidecar speaks protocol v%s; only v%s is supported; "
            "confidential mode is disabled",
            version,
            CONFIDENTIAL_VERSION,
        )
        raise OfferRefused(
            f"the confidential sidecar speaks protocol v{version}; "
            f"this node supports only v{CONFIDENTIAL_VERSION}"
        )
    if not isinstance(data.get("twopc"), str) or not data["twopc"]:
        raise OfferRefused("sidecar offer is malformed: twopc")
    if data.get("node_settles") is not True:
        # The sidecar would sign stub receipts itself and never send the
        # ``usage`` frame this node settles on: every session would end
        # "released, no disclosure" and be charged its full reservation.
        # Refuse to offer confidential mode rather than take that money. A
        # sidecar that settles through the node says so explicitly; anything
        # but ``true`` is refused.
        logger.error(
            "confidential: the sidecar runs without --node-settles; "
            "confidential mode is disabled until it does"
        )
        raise OfferRefused("the confidential sidecar does not run with --node-settles")
    return data


_SIDECAR_CACHE: dict[str, Any] = {"at": 0.0, "offer": None, "failed_at": None}


async def cached_sidecar_offer() -> dict[str, Any]:
    """Cached sidecar offer: 30 s fresh, failures remembered for 10 s.

    When a refresh fails, the last good offer is served for up to 10 minutes
    (sessions still fail cleanly at the sidecar dial if it is really gone).
    A sidecar that answers with an offer the node refuses (``OfferRefused``)
    drops the last good offer immediately: it is up, but must not be used.
    """
    now = time.monotonic()
    offer = _SIDECAR_CACHE["offer"]
    age = now - _SIDECAR_CACHE["at"]
    if offer is not None and age < _SIDECAR_OFFER_TTL_S:
        return dict(offer)
    failed_at = _SIDECAR_CACHE["failed_at"]
    if failed_at is None or now - failed_at >= _SIDECAR_FAILURE_TTL_S:
        try:
            offer = await fetch_sidecar_offer()
        except (OfferError, httpx.HTTPError, ValueError) as exc:
            _SIDECAR_CACHE["failed_at"] = now
            if isinstance(exc, OfferRefused):
                _SIDECAR_CACHE["offer"] = offer = None
            logger.warning("confidential: sidecar offer fetch failed: %s", exc)
        else:
            _SIDECAR_CACHE.update(offer=offer, at=now, failed_at=None)
            return dict(offer)
    if offer is not None and age < _SIDECAR_OFFER_STALE_S:
        return dict(offer)
    raise OfferError("confidential sidecar unavailable")


def sidecar_last_fetch_failed() -> bool:
    """The node's last attempt to fetch the sidecar's offer failed (a stale
    offer may still be served): a setup then closes no other connection to
    make room, since its own dial would likely fail too."""
    return _SIDECAR_CACHE["failed_at"] is not None


def model_allowlist(side_offer: dict[str, Any]) -> set[str]:
    """The operator's optional allowlist from the sidecar offer (empty = all).

    ``model_allowlist`` is a list of ids; the earlier ``text_only_ok`` map
    (``{id: true}``) is still read. Models and prices otherwise come from the
    node itself: the sidecar offer carries no prices. Anything else (a map
    value that is not a boolean, a list entry that is not a string, another
    type) raises ``OfferRefused``: a typo must not silently allow every model.
    """
    allow = side_offer.get("model_allowlist")
    if allow is None:
        allow = side_offer.get("text_only_ok")
    if allow is None:
        return set()
    if isinstance(allow, dict) and all(isinstance(v, bool) for v in allow.values()):
        return {str(k) for k, v in allow.items() if v}
    if isinstance(allow, list) and all(isinstance(k, str) for k in allow):
        return set(allow)
    raise OfferRefused("sidecar offer is malformed: model_allowlist")


def model_allowed(model: str, allowlist: set[str]) -> bool:
    return not allowlist or model in allowlist


@dataclass(frozen=True)
class Candidate:
    """The (model, provider) pair that serves ``model_id`` via the sidecar host.

    ``provider_model`` (set by ``offered_models``) is the id the provider is
    sent: the pinned ``model`` of the chat suffix."""

    model: Any
    upstream: Any
    provider_model: str | None = None


def candidate_for(model_id: str, host: str) -> Candidate | None:
    """The ranked candidate whose provider host is the sidecar's upstream host.

    Pricing and settlement must use the provider the sidecar actually talks
    to, not merely the best-ranked candidate for the model id.
    """
    from .proxy import get_candidates

    for model_obj, upstream in get_candidates(model_id) or []:
        if getattr(upstream, "provider_type", "") == "routstr":
            continue
        if urlsplit(upstream.base_url).hostname == host:
            return Candidate(model_obj, upstream)
    return None


def produces_text(model: Any) -> bool:
    """A chat model: confidential mode serves chat completions only.

    Image and embedding models carry zero token rates, which are usable
    prices, so without this they would be offered for chat at no charge.
    A model that can also produce images, audio or video is not offered
    either: the request body is opaque to the node, so a client could ask it
    for that output (OpenRouter's ``modalities``) in the private part, and
    the provider bills those tokens at an image or audio rate while the
    usage reports them as completion tokens, which the node bills at the
    text rate.
    """
    arch = getattr(model, "architecture", None)
    outputs = list(getattr(arch, "output_modalities", None) or [])
    return bool(outputs) and all(m == "text" for m in outputs)


_FILTER_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def chat_model_filter(side_offer: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The operator's ``chat_model_filter`` from the sidecar offer:
    ``(exclude_if_supports, exclude_if_priced)``, both empty when absent.

    ``exclude_if_supports`` names request parameters (the catalogue's
    ``supported_parameters``) that raise the provider's charge outside the
    token counts and that the chat suffix cannot pin off; a model that
    accepts one is not offered. ``exclude_if_priced`` names pricing
    components (the catalogue's ``pricing`` members: ``web_search``,
    ``request``, ``overrides``, ``audio``, ...) the node does not bill; a
    model that has one with a non-zero value is not offered. Anything else
    than a list of identifier strings under those two names raises
    ``OfferRefused``: a typo must not silently offer every model.
    """
    block = side_offer.get("chat_model_filter")
    if block is None:
        return set(), set()
    if not isinstance(block, dict) or not set(block) <= {
        "exclude_if_supports",
        "exclude_if_priced",
    }:
        raise OfferRefused("sidecar offer is malformed: chat_model_filter")
    out: list[set[str]] = []
    for name in ("exclude_if_supports", "exclude_if_priced"):
        items = block.get(name, [])
        if not isinstance(items, list) or not all(
            isinstance(k, str) and _FILTER_KEY.match(k) for k in items
        ):
            raise OfferRefused(f"sidecar offer is malformed: chat_model_filter.{name}")
        out.append(set(items))
    return out[0], out[1]


def _priced_components(model: Any) -> set[str] | None:
    """The pricing components of ``model`` with a non-zero value: the
    ``Pricing`` rates above zero plus the catalogue's ``extra_pricing_keys``.
    ``None`` when the model has no pricing."""
    pricing = getattr(model, "pricing", None)
    if pricing is None:
        return None
    found: set[str] = set()
    fields = getattr(pricing, "__fields__", None) or {}
    for name in fields:
        value = getattr(pricing, name, 0)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value > 0
        ):
            found.add(name)
    found.update(getattr(model, "extra_pricing_keys", None) or [])
    return found


def filtered_out(model: Any, supports: set[str], priced: set[str]) -> str | None:
    """Why the operator's ``chat_model_filter`` keeps ``model`` (the
    provider's catalogue row) out of the chat offer, or ``None``. Fails
    closed: with a filter configured, a model whose catalogue does not list
    its parameters (or its pricing) is not offered."""
    if supports:
        params = getattr(model, "supported_parameters", None)
        if not isinstance(params, list):
            return "supported_parameters unknown"
        hit = supports.intersection(params)
        if hit:
            return f"supports {sorted(hit)[0]}"
    if priced:
        components = _priced_components(model)
        if components is None:
            return "pricing unknown"
        hit = priced & components
        if hit:
            return f"priced {sorted(hit)[0]}"
    return None


def has_priced_variants(model: Any) -> bool:
    """Whether ``model`` lists a usage multiplier above 1 (``Model.usage_multipliers``:
    a price that depends on what the response reports it ran as, such as
    fast mode). The confidential offer signs one rate per model and the node
    cannot see the request, so such a model is not offered."""
    multipliers = getattr(model, "usage_multipliers", None)
    if not isinstance(multipliers, dict):
        return False
    return any(
        isinstance(values, dict)
        and any(
            isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate != 1
            for rate in values.values()
        )
        for values in multipliers.values()
    )


def provider_model_id(cand: Candidate) -> str | None:
    """The model id the plain path sends this candidate's provider: the
    provider's ``transform_model_name`` of the model's own id. ``None`` if it
    cannot be determined."""
    mid = getattr(cand.model, "id", None)
    if not isinstance(mid, str) or not mid:
        return None
    transform = getattr(cand.upstream, "transform_model_name", None)
    if callable(transform):
        try:
            mid = transform(mid)
        except Exception:
            return None
    return mid if isinstance(mid, str) and mid else None


def offered_models(side_offer: dict[str, Any]) -> dict[str, Candidate]:
    """Models the node serves confidentially, by public id: chat models on the
    sidecar host whose provider id is within the allowlist.

    The client names the public id (``/v1/models``, ``price_list``); the
    pinned chat suffix carries the id the provider is sent
    (``Candidate.provider_model``: the plain path's ``transform_model_name``
    of the candidate's own id, e.g. ``moonshotai/kimi-k3.1-pro`` for the public
    ``kimi-k3.1-pro``). Where the two differ the signed offer lists the pair
    in ``upstream_models``, so the client renders the same suffix. The
    allowlist is matched against the provider id: it is what the sidecar sees
    and checks."""
    from .proxy import get_unique_models

    host = str(side_offer.get("upstream_host", ""))
    allowlist = model_allowlist(side_offer)
    supports, priced = chat_model_filter(side_offer)
    out: dict[str, Candidate] = {}
    for model in get_unique_models():
        if not produces_text(model):
            continue
        cand = candidate_for(model.id, host)
        if cand is None:
            continue
        # The provider's own catalogue row is what it bills by.
        if (
            cand.model is not model
            and getattr(cand.model, "architecture", None) is not None
            and not produces_text(cand.model)
        ):
            continue
        if (supports or priced) and filtered_out(cand.model, supports, priced):
            continue
        # The offer freezes one rate per model; a model the provider bills at
        # a higher rate for a variant the private body may select (fast mode,
        # US-only inference) would be under-billed, so it is not offered.
        if has_priced_variants(model) or has_priced_variants(cand.model):
            continue
        provider_id = provider_model_id(cand)
        if provider_id is None or not model_allowed(provider_id, allowlist):
            continue
        out[model.id] = Candidate(cand.model, cand.upstream, provider_id)
    return out


_PINNED_ID = re.compile(r"[\x21-\x7e]{1,256}")
_WARNED: set[tuple[str, ...]] = set()


def _warn_once(key: tuple[str, ...], msg: str, *args: Any) -> None:
    if key in _WARNED:
        return
    if len(_WARNED) > 4096:
        _WARNED.clear()
    _WARNED.add(key)
    logger.warning(msg, *args)


def pinned_id_problem(public_id: str, provider_id: str | None) -> str | None:
    """Why ``provider_id`` cannot be the id the chat suffix pins for the
    public ``public_id`` (PROTOCOL-V3.md §12.1), or ``None``.

    Only the provider's prefix may differ: the provider id is the public id
    itself, or ends with ``"/" + public_id`` (``moonshotai/kimi-k3.1-pro``,
    ``@cf/meta/llama-3.2-1b-instruct``). Clients refuse an offer whose
    ``upstream_models`` maps a public id to any other model (it would let a
    node pin a cheaper model under the id the client pays for), and the value
    is rendered into the suffix as a JSON string: printable ASCII without a
    quote or backslash."""
    if provider_id is None or provider_id == public_id:
        return None
    if (
        not isinstance(provider_id, str)
        or not _PINNED_ID.fullmatch(provider_id)
        or '"' in provider_id
        or "\\" in provider_id
    ):
        return f"the provider id {provider_id!r} cannot be pinned in the suffix"
    if not provider_id.endswith("/" + public_id):
        return (
            f"the provider id {provider_id!r} is not the public id under a "
            "provider prefix"
        )
    return None


def upstream_models_block(
    priced: dict[str, tuple[Candidate, dict[str, float]]],
) -> dict[str, str]:
    """The signed offer's ``upstream_models``: public id -> the id the suffix
    pins, for the priced models whose two ids differ (empty for a provider
    whose ids are the public ones, such as Venice)."""
    out: dict[str, str] = {}
    for mid, (cand, _entry) in sorted(priced.items()):
        pinned = getattr(cand, "provider_model", None)
        if isinstance(pinned, str) and pinned and pinned != mid:
            out[mid] = pinned
    return out


def pinned_model(terms: "OfferTerms", model_id: str) -> str:
    """The id the chat suffix pins for ``model_id`` under a signed offer."""
    return terms.upstream_models.get(model_id, model_id)


def compact_json(value: Any) -> str:
    """JSON as the sidecar and the clients render suffix values: no
    whitespace, non-ASCII kept (``serde_json::to_string``/``JSON.stringify``)."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def render_image_suffix(
    model: str,
    count_key: str,
    count: int,
    fixed_pins: list[Any],
    pins: list[Any],
) -> str:
    """The pinned end of an image request body, byte-exact: model, count, the
    endpoint's fixed pins, then the variant's pins, closing the object."""
    parts = [
        '"model":' + compact_json(model),
        compact_json(count_key) + ":" + compact_json(count),
    ]
    parts += [compact_json(k) + ":" + compact_json(v) for k, v in [*fixed_pins, *pins]]
    return "," + ",".join(parts) + "}"


def images_endpoint(side_offer: dict[str, Any]) -> dict[str, Any] | None:
    """The sidecar's ``endpoints.images`` block when it is usable, else ``None``.

    A malformed block disables images only; chat is unaffected. So does a
    sidecar on which no framing serves them: framing ``"1.1"`` always does,
    framing ``"2"`` when its ``h2.kinds`` names them.
    """
    endpoints = side_offer.get("endpoints")
    ep = endpoints.get("images") if isinstance(endpoints, dict) else None
    if ep is None:
        return None
    problem = _images_endpoint_problem(ep)
    if problem:
        logger.warning("confidential: sidecar images endpoint ignored: %s", problem)
        return None
    try:
        framings = sidecar_framings(side_offer)
    except OfferRefused:
        return None
    if "1.1" not in framings:
        block = h2_block(side_offer)
        if block is None or "images" not in h2_kinds(block, True):
            return None
    return ep


# Pin keys the clients refuse: under a negating name ``false`` switches a
# feature on, and pinning a protection can only switch it off.
_NEGATING_PIN_PREFIXES = (
    "disable",
    "no_",
    "skip",
    "without",
    "exclude",
    "omit",
    "hide",
)
_PROTECTION_PIN_WORDS = ("safe", "moderat", "filter", "nsfw", "censor", "guard")


def pin_key_problem(key: str) -> str | None:
    low = key.lower()
    if low.startswith(_NEGATING_PIN_PREFIXES):
        return f"{key!r} has a negating name"
    if any(word in low for word in _PROTECTION_PIN_WORDS):
        return f"{key!r} names a protection"
    return None


def _images_endpoint_problem(ep: Any) -> str | None:
    if not isinstance(ep, dict):
        return "not an object"
    if not isinstance(ep.get("head_template"), str) or not ep["head_template"]:
        return "head_template"
    if ep.get("billing", "flat") != "flat":
        return "billing must be flat"
    count_key = ep.get("count_key", DEFAULT_IMAGE_COUNT_KEY)
    if not isinstance(count_key, str) or not count_key:
        return "count_key"
    pins = ep.get("fixed_pins", [])
    if not isinstance(pins, list) or not all(
        isinstance(p, list) and len(p) == 2 and isinstance(p[0], str) for p in pins
    ):
        return "fixed_pins"
    for key, value in pins:
        # The clients' pin policy: a fixed pin only switches an extra off,
        # so a block they would refuse is never signed.
        problem = pin_key_problem(key)
        if problem:
            return f"fixed_pins: {problem}"
        if value is not False and value != []:
            return f"fixed_pins: {key!r} must be false or []"
    space = ep.get("param_space", {})
    if not isinstance(space, dict) or not all(
        isinstance(k, str) and isinstance(v, list) for k, v in space.items()
    ):
        return "param_space"
    keys = ["model", count_key, *(p[0] for p in pins)]
    if len(set(keys)) != len(keys) or set(keys) & set(space):
        return "a pinned key repeats"
    # Numbers the clients check: one out of range must disable images, not
    # make every client refuse the whole signed offer.
    idle = ep.get("response_idle_s", 300)
    if not _is_int(idle) or not IMAGE_IDLE_RANGE[0] <= idle <= IMAGE_IDLE_RANGE[1]:
        return "response_idle_s"
    count = ep.get("max_count", IMAGE_MAX_COUNT)
    if not _is_int(count) or count < 1:
        return "max_count"
    size = ep.get("max_response_bytes")
    if size is not None and (not _is_int(size) or size <= 0):
        return "max_response_bytes"
    return None


def _axis_values(declared: list[str], tiers: list[Any], name: str) -> list[str]:
    """Every value of a price axis: the declared ones, then any a tier names.

    A book whose tiers vary along an axis it does not declare would otherwise
    leave that axis unpinned, and the client could pick the dearer tier
    privately.
    """
    values = list(declared)
    for tier in tiers:
        value = getattr(tier, name, None)
        if value and value not in values:
            values.append(value)
    return values


def image_variants(model_obj: Any, space: dict[str, Any], pct: float) -> list[dict]:
    """The variants of ``model_obj`` the node can price at a flat msat per image.

    One per declared resolution (and quality), always WebP. Only per-image
    books qualify: a token-metered or upstream-reported price depends on the
    response, which the node never sees. A book with a tier axis the endpoint
    cannot pin would let the client pick a dearer tier privately, so it is
    not offered.
    """
    from .payment.image_pricing import per_image_sats

    book = getattr(model_obj, "image_pricing", None)
    if (
        book is None
        or book.unit != "image"
        or book.trust_upstream_cost
        or book.endpoints
        or book.input_image_usd > 0
        or IMAGE_FORMAT not in (space.get("format") or [])
    ):
        return []
    axes: list[list[tuple[str, str] | None]] = []
    for name, declared in (
        ("resolution", _axis_values(book.resolutions, book.tiers, "resolution")),
        ("quality", _axis_values(book.qualities, book.tiers, "quality")),
    ):
        if not declared:
            axes.append([None])
            continue
        allowed = space.get(name)
        if not isinstance(allowed, list):
            return []
        values = [v for v in declared if v in allowed]
        if not values:
            return []
        axes.append([(name, v) for v in values])
    variants = []
    for res in axes[0]:
        for qual in axes[1]:
            chosen = [p for p in (res, qual) if p is not None]
            sats = per_image_sats(model_obj, dict(chosen))
            msat = sats * 1000.0 * (1.0 + pct / 100.0)
            if not math.isfinite(msat) or msat <= 0:
                continue
            variant: dict[str, Any] = {
                "id": "-".join([v for _k, v in chosen] + [IMAGE_FORMAT]),
                "pins": [[k, v] for k, v in chosen] + [["format", IMAGE_FORMAT]],
                # Rounded first: float noise must not add a millisat.
                "msat_per_image": math.ceil(round(msat, 3)),
            }
            cap = IMAGE_MAX_COUNT_BY_RESOLUTION.get(dict(chosen).get("resolution", ""))
            if cap is not None:
                variant["max_count"] = cap
            variants.append(variant)
    return variants


def priced_image_models(
    side_offer: dict[str, Any], pct: float
) -> dict[str, tuple[Candidate, list[dict]]]:
    """Image models on the sidecar host, within the allowlist, with their
    priced variants; empty unless the sidecar offers the images endpoint."""
    from .payment.image_pricing import produces_images
    from .proxy import get_unique_models

    ep = images_endpoint(side_offer)
    if ep is None:
        return {}
    host = str(side_offer.get("upstream_host", ""))
    allowlist = model_allowlist(side_offer)
    space = ep.get("param_space", {})
    out: dict[str, tuple[Candidate, list[dict]]] = {}
    for model in get_unique_models():
        if not produces_images(model):
            continue
        # Text to image only: inpaint and upscale need an input image.
        arch = getattr(model, "architecture", None)
        if getattr(arch, "input_modalities", None) != ["text"]:
            continue
        cand = candidate_for(model.id, host)
        if cand is None:
            continue
        # The suffix pins the provider's own spelling: the node's public ids
        # are lower-cased, and a provider may not accept that (Venice
        # answers 404 for a mis-cased model).
        # It is also the id the sidecar checks against its allowlist, so the
        # allowlist is matched against it, as for chat.
        upstream_id = upstream_model_id(cand.model)
        if upstream_id is None or not model_allowed(upstream_id, allowlist):
            continue
        try:
            variants = image_variants(cand.model, space, pct)
        except Exception:
            logger.debug("confidential: no image pricing", extra={"model": model.id})
            continue
        if variants:
            out[upstream_id] = (cand, variants)
    return out


def upstream_model_id(model_obj: Any) -> str | None:
    """The id the provider itself serves the model under, as the plain path
    forwards it; ``None`` if it cannot be determined."""
    mid = getattr(model_obj, "forwarded_model_id", None) or getattr(
        model_obj, "id", None
    )
    return mid if isinstance(mid, str) and mid else None


def images_offer_block(side_offer: dict[str, Any], pct: float) -> dict[str, Any] | None:
    """The ``images`` block of the signed offer, or ``None`` without images."""
    ep = images_endpoint(side_offer)
    if ep is None:
        return None
    priced = priced_image_models(side_offer, pct)
    if not priced:
        return None
    block: dict[str, Any] = {
        "head_template": ep["head_template"],
        "response_shape": str(ep.get("response_shape", "venice")),
        "response_idle_s": ep.get("response_idle_s", 300),
        "count_key": ep.get("count_key", DEFAULT_IMAGE_COUNT_KEY),
        "fixed_pins": ep.get("fixed_pins", []),
        "param_space": ep.get("param_space", {}),
        # The sidecar refuses a larger count, so never sign one it would.
        "max_count": min(ep.get("max_count", IMAGE_MAX_COUNT), IMAGE_MAX_COUNT),
        "price_list": {mid: variants for mid, (_c, variants) in priced.items()},
    }
    if _is_int(ep.get("max_response_bytes")):
        block["max_response_bytes"] = ep["max_response_bytes"]
    return block


RATE_KEYS = ("in", "cached_in", "cache_write", "out")

# A signed entry's ``tiers`` (PROTOCOL-V3.md §12.1). An ordinary conversation
# is billed at the entry's own rates: no threshold below the minimum.
MAX_PRICE_TIERS = 4
MIN_TIER_TOKENS = 32_000


def price_entry(model_id: str, cand: Candidate) -> dict[str, Any] | None:
    """msats per 1k tokens, from the same rate function billing uses.

    ``tiers``, when the model's long prompts cost more: the rates of a prompt
    of more than ``above`` tokens, each by the same rule as the entry's own.
    Every step of the prices is listed; ``priced_models`` drops those no
    prompt can reach.
    """
    rows = [getattr(cand, "model", None)]
    if price_basis() == "list":
        listed = _listed_model(model_id, cand)
        if listed is not None:
            rows.append(listed)
    entry = _rates_for_prompt(model_id, cand, rows, 0)
    if entry is None:  # fixed-pricing deployment
        in_rate = float(settings.fixed_per_1k_input_tokens) * 1000.0
        out_rate = float(settings.fixed_per_1k_output_tokens) * 1000.0
        return {
            "in": in_rate,
            "cached_in": in_rate,
            "cache_write": in_rate,
            "out": out_rate,
        }
    tiers: list[dict[str, Any]] = []
    last = entry
    for above in _tier_thresholds(rows):
        rates = _rates_for_prompt(model_id, cand, rows, above + 1)
        if rates is not None and rates != last:
            tiers.append({"above": above, **rates})
            last = rates
    return {**entry, "tiers": tiers} if tiers else entry


def _rates_for_prompt(
    model_id: str, cand: Candidate, rows: list[Any], prompt_tokens: int
) -> dict[str, float] | None:
    """The rates of a prompt of ``prompt_tokens``: what a plain request of the
    model costs (``rows[0]``) and never below the other rows' price."""
    from .payment.cost_calculation import _get_pricing_rates

    entry: dict[str, float] | None = None
    for row in rows:
        try:
            rates = _get_pricing_rates(
                {"model": model_id},
                row,
                getattr(getattr(cand, "upstream", None), "provider_fee", None),
                quote=True,
                prompt_tokens=prompt_tokens,
            )
        except Exception:
            if entry is None:
                raise
            continue  # an unpriced catalogue row
        if rates is None:
            continue
        in_rate, out_rate, cache_read_rate, cache_write_rate = rates[:4]
        found = {
            "in": float(in_rate),
            "cached_in": float(cache_read_rate),
            "cache_write": float(cache_write_rate),
            "out": float(out_rate),
        }
        if entry is None:
            entry = found
        else:
            entry = {k: max(v, found[k]) for k, v in entry.items()}
    return entry


def _tier_thresholds(rows: list[Any]) -> list[int]:
    """The prompt sizes past which a row's rates change, ascending."""
    from .payment.pricing_tiers import resolve_sats_pricing_tiers

    return sorted(
        {
            tier.up_to_tokens
            for row in rows
            for tier in resolve_sats_pricing_tiers(row) or []
            if tier.up_to_tokens is not None
        }
    )


def price_tiers_problem(entry: dict[str, Any], limit: int | None) -> str | None:
    """Why the entry's ``tiers`` break the rules a client holds a signed offer
    to (§12.1); ``None``: they do not. ``limit`` is the context length the
    offer signs for the model."""
    from .payment.rates import is_usable_rate

    if "tiers" not in entry:
        return None
    tiers = entry["tiers"]
    if not isinstance(tiers, list) or not 1 <= len(tiers) <= MAX_PRICE_TIERS:
        return f"not a list of 1 to {MAX_PRICE_TIERS} price tiers"
    if limit is None:
        return "price tiers without a known context length"
    previous = 0
    for tier in tiers:
        if not isinstance(tier, dict):
            return "a price tier is not an object"
        above = tier.get("above")
        if not _is_int(above) or above < MIN_TIER_TOKENS:
            return f"a price tier starts below {MIN_TIER_TOKENS} tokens"
        if above <= previous:
            return "the price tiers' thresholds do not rise"
        if above >= limit:
            return "a price tier starts at or above the context length"
        for key in RATE_KEYS:
            rate = tier.get(key)
            if (
                not isinstance(rate, (int, float))
                or isinstance(rate, bool)
                or not is_usable_rate(rate)
            ):
                return f"a price tier has no usable {key!r} rate"
        previous = above
    return None


def _reachable_tiers(entry: dict[str, Any], limit: int | None) -> dict[str, Any]:
    """``entry`` without the tiers no prompt within ``limit`` can reach."""
    if limit is None or "tiers" not in entry:
        return entry
    tiers = [tier for tier in entry["tiers"] if tier["above"] < limit]
    entry = {k: v for k, v in entry.items() if k != "tiers"}
    return {**entry, "tiers": tiers} if tiers else entry


def rates_for_prompt(entry: dict[str, Any], prompt_tokens: int) -> dict[str, Any]:
    """The rates of a signed entry a request with ``prompt_tokens`` is billed
    at, for all its tokens: those of the last tier with ``above`` below it
    (that tier, ``above`` included), else the entry's own."""
    found = {k: v for k, v in entry.items() if k != "tiers"}
    for tier in entry.get("tiers") or ():
        if tier["above"] < prompt_tokens:
            found = tier
    return dict(found)


def reservation_usage_msats(
    entry: dict[str, Any], limit: int, completion_tokens: int
) -> int:
    """The most a prompt of up to ``limit`` tokens and ``completion_tokens``
    can cost: the dearest of the entry's own rates and its tiers', each with
    the longest prompt it covers (§12.10)."""
    tiers = list(entry.get("tiers") or ())
    longest = [tier["above"] for tier in tiers] + [limit]
    return max(
        math.ceil(
            (
                prompt * max(rates["in"], rates.get("cache_write", 0.0))
                + completion_tokens * rates["out"]
            )
            / 1000
        )
        for rates, prompt in zip([entry, *tiers], longest)
    )


def price_basis() -> str:
    """``CONFIDENTIAL_PRICE_BASIS``: ``served`` (default) or ``list``."""
    basis = str(getattr(settings, "confidential_price_basis", "served") or "served")
    return basis if basis in ("served", "list") else "served"


def _listed_model(model_id: str, cand: Candidate) -> Any:
    """The provider's own catalogue row of the model (its list price times
    ``provider_fee``, before any per-model override row), or ``None`` when the
    provider's cache has no priced row for it."""
    lookup = getattr(getattr(cand, "upstream", None), "get_cached_model_by_id", None)
    if lookup is None:
        return None
    served = getattr(cand, "model", None)
    for key in (
        getattr(served, "forwarded_model_id", None),
        getattr(cand, "provider_model", None),
        getattr(served, "id", None),
        model_id,
    ):
        if isinstance(key, str) and key:
            listed = lookup(key)
            if listed is not None:
                priced = getattr(listed, "sats_pricing", None) is not None
                return listed if priced else None
    return None


def usable_price_entry(model_id: str, cand: Candidate) -> dict[str, Any] | None:
    """``price_entry`` when every rate in it can be billed on, else ``None``."""
    from .payment.rates import is_usable_rate

    try:
        entry = price_entry(model_id, cand)
    except Exception:
        logger.debug("confidential: no usable pricing", extra={"model": model_id})
        return None
    if not entry or not all(
        is_usable_rate(entry.get(k, math.nan)) for k in ("in", "cached_in", "out")
    ):
        return None
    if "cache_write" in entry and not is_usable_rate(entry["cache_write"]):
        return None
    return entry


def priced_models(
    side_offer: dict[str, Any],
) -> dict[str, tuple[Candidate, dict[str, Any]]]:
    """Offered models that have a usable rate entry: the one advertised set."""
    out: dict[str, tuple[Candidate, dict[str, Any]]] = {}
    for model_id, cand in offered_models(side_offer).items():
        problem = pinned_id_problem(model_id, getattr(cand, "provider_model", None))
        if problem is not None:
            _warn_once(
                ("pinned_id", model_id, str(getattr(cand, "provider_model", None))),
                "confidential: model %r left out of the offer: %s",
                model_id,
                problem,
            )
            continue
        if _has_bad_context_length(getattr(cand, "model", None)):
            # ``reserve`` cannot price a full-context prompt for it.
            _warn_once(
                ("context_length", model_id),
                "confidential: model %r left out of the offer: invalid context length",
                model_id,
            )
            continue
        entry = usable_price_entry(model_id, cand)
        if entry is None:
            continue
        limit = prompt_token_limit(getattr(cand, "model", None))
        entry = _reachable_tiers(entry, limit)
        problem = price_tiers_problem(entry, limit)
        if problem is not None:
            _warn_once(
                ("price_tiers", model_id, problem),
                "confidential: model %r left out of the offer: %s",
                model_id,
                problem,
            )
            continue
        out[model_id] = (cand, entry)
    return out


# ---------------------------------------------------------------------------
# Offer
# ---------------------------------------------------------------------------


def confidential_ws_public_url() -> str:
    """The public session URL; relative to the node when ``HTTP_URL`` is unset.

    Never derived from the (internal) sidecar URL.
    """
    public = (settings.http_url or "").rstrip("/")
    return f"{to_ws_url(public) if public else ''}/v1/confidential/ws"


def confidential_offer_url() -> str:
    base = (settings.http_url or "").rstrip("/")
    return f"{base}/v1/confidential/offer"


@dataclass(frozen=True)
class OfferTerms:
    """What a signed offer fixes for billing: rates, fees, surcharge and the
    reservation's completion margin."""

    price_list: dict[str, Any]
    session_fee_msat: int = 0
    rate_surcharge_pct: float = 0.0
    abandon_fee_msat: int = 0
    reserve_margin_tokens: int = 0
    # The signed ``images`` block (variants and prices), when images are offered.
    images: dict[str, Any] | None = None
    # The signed ``h2`` block (the sidecar's), when framing "2" is offered.
    h2: dict[str, Any] | None = None
    # The framings the offer lists, in the sidecar's order.
    http: tuple[str, ...] = ("1.1",)
    # What a setup naming this offer reserves, and when the node closes an
    # idle framing-"2" connection opened on it.
    connection_deposit_msat: int = 0
    idle_timeout_s: int = DEFAULT_IDLE_TIMEOUT_S
    # The offer's connection-level fields (``connection_fields``), canonical
    # JSON: a request may name another offer only when these are equal.
    connection: str = ""
    # Public id -> the provider's id the chat suffix pins, where they differ.
    upstream_models: dict[str, str] = dc_field(default_factory=dict)
    # Public id -> the prompt limit (tokens) a chat request on this offer
    # reserves for: the sidecar host's own catalogue row when the offer was
    # signed. The client bounds ``reserved_msats`` with this number, so it is
    # frozen like the rates.
    context_lengths: dict[str, int] = dc_field(default_factory=dict)
    # The minimum age (seconds) of an unused connection opened on this offer
    # before a newer setup may close it under slot pressure (0: never).
    evict_unused_after_s: int = 0


# sig -> (monotonic time last served, terms), oldest first.
_SIGNED_OFFERS: OrderedDict[str, tuple[float, OfferTerms]] = OrderedDict()
# sig -> [live connections opened on that offer, its terms]: such an offer is
# remembered whatever its age.
_PINNED_OFFERS: dict[str, list[Any]] = {}
_LAST_OFFER: dict[str, Any] = {"payload": None, "offer": None}
# The framings the last offer build found the sidecar serving (``None``
# before the first build): a change is logged, so a withdrawal of "2" and
# its return show in the node's log.
_LAST_FRAMINGS: dict[str, list[str] | None] = {"http": None}

# The fields of an offer that describe the connection rather than a request
# (PROTOCOL-V3 §12.1), plus the ``images`` block without its prices.
CONNECTION_FIELDS = (
    "v",
    "twopc",
    "upstream_host",
    "head_template",
    "chat",
    "h2",
    "connection_deposit_msat",
    "idle_timeout_s",
    "evict_unused_after_s",
)


# The connection-level fields whose change is a change of what the client
# verified about the connection itself (the provider, the head the
# credential is written in, the pinned suffix, the key schedule, the HTTP/2
# rules): a live connection opened on another value of one of them takes no
# further request once the node serves the new offer. The deposit, the idle
# timeout and the eviction age are terms of the connection's money and
# lifetime only: an old connection keeps the ones it was opened on.
SECURITY_FIELDS = tuple(
    f
    for f in CONNECTION_FIELDS
    if f not in ("connection_deposit_msat", "idle_timeout_s", "evict_unused_after_s")
)


def connection_fields(offer: dict[str, Any]) -> str:
    """The connection-level fields of ``offer`` as canonical JSON."""
    out: dict[str, Any] = {k: offer[k] for k in CONNECTION_FIELDS if k in offer}
    images = offer.get("images")
    if isinstance(images, dict):
        out["images"] = {k: v for k, v in images.items() if k != "price_list"}
    return canonical_json(out).decode("utf-8")


def pin_offer(sig: str) -> OfferTerms | None:
    """A connection was opened on the offer ``sig``: keep it remembered until
    ``unpin_offer``. Returns its terms, or ``None`` when it is not known."""
    terms = signed_offer_terms(sig)
    if terms is None:
        return None
    entry = _PINNED_OFFERS.setdefault(sig, [0, terms])
    entry[0] += 1
    return terms


def unpin_offer(sig: str) -> None:
    """A connection opened on the offer ``sig`` ended. Once no connection
    holds it, the offer is remembered only as long as it would have been
    without connections: for ``SIGNED_OFFER_TTL_S`` after the node last
    served it. The end of a connection does not restamp it, so a client that
    keeps opening connections on an old offer cannot keep its prices alive
    (``check_request_offer`` and ``signed_offer_terms`` read that time)."""
    entry = _PINNED_OFFERS.get(sig)
    if entry is None:
        return
    entry[0] -= 1
    if entry[0] <= 0:
        del _PINNED_OFFERS[sig]


def _remember_offer(sig: str, terms: OfferTerms | dict[str, Any]) -> None:
    """Remember a signed offer's terms (a bare price list means no fee)."""
    if not isinstance(terms, OfferTerms):
        terms = OfferTerms(terms)
    now = time.monotonic()
    _SIGNED_OFFERS[sig] = (now, terms)
    _SIGNED_OFFERS.move_to_end(sig)
    while _SIGNED_OFFERS:
        oldest, (at, _) = next(iter(_SIGNED_OFFERS.items()))
        if len(_SIGNED_OFFERS) <= SIGNED_OFFER_MAX and now - at < SIGNED_OFFER_TTL_S:
            break
        del _SIGNED_OFFERS[oldest]


def sidecar_protocol_version(side: dict[str, Any]) -> int:
    """The protocol version the sidecar's offer names (1 if it names none;
    0 if it is not an integer)."""
    version = side.get("v", 1)
    return version if _is_int(version) else 0


def sidecar_framings(side: dict[str, Any]) -> list[str]:
    """The framings the sidecar serves right now, in the operator's order of
    preference (``["1.1"]`` when it names none). It leaves ``"2"`` out while
    it has withdrawn it. Raises ``OfferRefused`` on anything but a non-empty
    list of distinct known framings, or ``"2"`` without an ``h2`` block."""
    http = side.get("http", ["1.1"])
    if (
        not isinstance(http, list)
        or not http
        or len(set(map(str, http))) != len(http)
        or not all(isinstance(f, str) and f in FRAMINGS for f in http)
    ):
        raise OfferRefused("sidecar offer is malformed: http")
    if "2" in http and not isinstance(side.get("h2"), dict):
        raise OfferRefused("sidecar offer is malformed: http lists 2 without h2")
    if "2" in http and sidecar_idle_secs(side["h2"]) is None:
        # Too short an idle limit for the node's margin: framing "2" is not
        # served from this offer at all (``h2_block`` agrees).
        _warn_once(
            ("h2_idle_secs", repr(side["h2"].get("idle_secs"))),
            "confidential: framing 2 not offered: the sidecar's h2.idle_secs "
            "%r is not an integer of at least %d",
            side["h2"].get("idle_secs"),
            MIN_SIDECAR_IDLE_S,
        )
        http = [f for f in http if f != "2"]
        if not http:
            raise OfferRefused(
                "sidecar offer serves only framing 2, with h2.idle_secs "
                f"below {MIN_SIDECAR_IDLE_S}"
            )
    return list(http)


def sidecar_idle_secs(block: dict[str, Any]) -> int | None:
    """The sidecar's idle limit for a framing-``"2"`` connection (its ``h2``
    block's ``idle_secs``, ``DEFAULT_SIDECAR_IDLE_S`` when it names none), or
    ``None`` when it is not an integer of at least ``MIN_SIDECAR_IDLE_S``."""
    idle = block.get("idle_secs", DEFAULT_SIDECAR_IDLE_S)
    if not _is_int(idle) or idle < MIN_SIDECAR_IDLE_S:
        return None
    return int(idle)


def h2_block(side: dict[str, Any]) -> dict[str, Any] | None:
    """The sidecar offer's ``h2`` block while it serves framing ``"2"`` (many
    sequential requests on one HTTP/2 connection), else ``None``. A block
    whose idle limit leaves no room for the node's margin
    (``sidecar_idle_secs``) serves nothing."""
    http, block = side.get("http"), side.get("h2")
    if (
        isinstance(http, list)
        and "2" in http
        and isinstance(block, dict)
        and sidecar_idle_secs(block) is not None
    ):
        return block
    return None


def h2_kinds(block: dict[str, Any], images_offered: bool) -> list[str]:
    """The request kinds a framing-``"2"`` connection serves: the sidecar's
    ``kinds`` (chat only when it names none), with ``images`` only when this
    node's offer also carries the ``images`` block (priced variants)."""
    kinds = block.get("kinds")
    if not isinstance(kinds, list) or "chat" not in kinds:
        return ["chat"]
    return ["chat", "images"] if "images" in kinds and images_offered else ["chat"]


def h2_offer_block(
    side: dict[str, Any], images_offered: bool = False
) -> dict[str, Any] | None:
    """The ``h2`` block of the signed offer: the sidecar's block, present only
    while it serves framing ``"2"``. ``kinds`` is kept only when a connection
    serves more than chat (the default is not serialized)."""
    block = h2_block(side)
    if block is None:
        return None
    out = {k: v for k, v in block.items() if k != "kinds"}
    kinds = h2_kinds(block, images_offered)
    if kinds != ["chat"]:
        out["kinds"] = kinds
    return out


def signed_offer_terms(sig: str) -> OfferTerms | None:
    """The terms of an offer this node signed recently, or on which a
    connection is still open."""
    pinned = _PINNED_OFFERS.get(sig)
    if pinned is not None:
        return pinned[1]
    found = _SIGNED_OFFERS.get(sig)
    if found is None or time.monotonic() - found[0] >= SIGNED_OFFER_TTL_S:
        return None
    return found[1]


def signed_offer_rates(sig: str, model_id: str) -> dict[str, Any] | None:
    """The rates for ``model_id`` in an offer this node signed recently, its
    ``tiers`` included (with the surcharge: they are the rates the client
    verified)."""
    terms = signed_offer_terms(sig)
    if terms is None:
        return None
    entry = terms.price_list.get(model_id)
    return dict(entry) if isinstance(entry, dict) else None


def signed_image_variant(
    terms: OfferTerms, model_id: str, variant_id: str
) -> dict[str, Any] | None:
    """A variant of ``model_id`` in a signed offer's images block."""
    block = terms.images or {}
    for variant in (block.get("price_list") or {}).get(model_id) or []:
        if isinstance(variant, dict) and variant.get("id") == variant_id:
            return variant
    return None


async def build_offer() -> dict[str, Any]:
    """The node's offer, signed with its Nostr key.

    The price list is a signed rate snapshot: a request that names this
    offer's ``sig`` is billed at exactly these rates, and the client checks that
    the receipt never charges more than its usage at them. An unchanged offer
    is served again with the same signature.

    With a rate surcharge the price list already carries the surcharged rates
    (the ones billed), so a client's rate check needs no change; the fees and
    the surcharge are listed beside it (only when set).
    """
    refuse_fixed_pricing()
    side = await cached_sidecar_offer()
    version = sidecar_protocol_version(side)
    if version != CONFIDENTIAL_VERSION or not isinstance(side.get("twopc"), str):
        raise OfferRefused(
            f"the confidential sidecar speaks protocol v{version}; "
            f"this node supports only v{CONFIDENTIAL_VERSION}"
        )
    framings = sidecar_framings(side)
    before = _LAST_FRAMINGS["http"]
    if before is not None and before != framings:
        logger.warning(
            f"confidential: the framings served changed from {before} to {framings}"
        )
    _LAST_FRAMINGS["http"] = list(framings)
    fee, abandon, pct = session_fee_msat(), abandon_fee_msat(), rate_surcharge_pct()
    priced = priced_models(side)
    prices = {mid: surcharged(entry, pct) for mid, (_c, entry) in priced.items()}
    upstream_models = upstream_models_block(priced)
    context_lengths = {
        mid: limit
        for mid, (cand, _e) in priced.items()
        if (limit := prompt_token_limit(getattr(cand, "model", None))) is not None
    }
    margin = reserve_margin_tokens()
    images = images_offer_block(side, pct)
    h2 = h2_offer_block(side, images is not None)
    deposit, idle = connection_deposit_msat(), idle_timeout_s(side)
    evict_after = evict_unused_after_s()
    offer: dict[str, Any] = {
        # Exactly this version: there is no list and no fallback.
        "v": CONFIDENTIAL_VERSION,
        # The framings of the connection to the provider, in the sidecar
        # operator's order of preference, and the key-schedule protocol.
        "http": framings,
        "twopc": side["twopc"],
        # Reserved by a setup (0 = nothing), and how long a framing-"2"
        # connection may have no request in flight.
        "connection_deposit_msat": deposit,
        "idle_timeout_s": idle,
        # How old an unused connection must be before a newer setup may
        # close it under slot pressure (its deposit is then charged); 0:
        # never.
        "evict_unused_after_s": evict_after,
        "upstream_host": str(side.get("upstream_host", "")),
        "ws": confidential_ws_public_url(),
        "notary_pubkey": node_pubkey_hex() or "",
        "notary_pubkey_curve": "secp256k1-schnorr",
        "max_tokens_cap": int(side.get("max_tokens_cap", 4096)),
        "key_length": int(side.get("key_length", 0)),
        "key_alphabet": side.get("key_alphabet", "[A-Za-z0-9_-]"),
        "head_template": side.get("head_template", ""),
        "suffix_keys": side.get("suffix_keys", []),
        "price_list": prices,
        "mints": settings.cashu_mints,
        **pricing_fields(fee, abandon, pct),
    }
    chat = side.get("chat")
    if isinstance(chat, dict):
        # The pinned chat suffix (docs/CHAT-SUFFIX.md in routstr-confidential):
        # the sidecar renders it from this block and checked it at startup;
        # clients render the same bytes from the signed copy.
        offer["chat"] = chat
    if h2 is not None:
        # Only while the sidecar serves framing "2".
        offer["h2"] = h2
    if margin > 0:
        offer["reserve_margin_tokens"] = margin
    if upstream_models:
        # The provider's own id per public id where they differ (an `org/`
        # prefix): the chat suffix pins it. Absent when every id is the
        # provider's own, so such an offer is unchanged.
        offer["upstream_models"] = upstream_models
    if context_lengths:
        # The prompt limit each chat reservation is sized by (PROTOCOL-V3
        # §12.10), per public id: the sidecar host's own row, which need not
        # be the one /v1/models lists (another upstream may rank first for
        # the id). A model without a known limit is absent: its reservation
        # is the model's maximum cost, which the client cannot bound.
        offer["context_lengths"] = context_lengths
    if images is not None:
        # Absent without images.
        offer["capabilities"] = ["chat", "images"]
        offer["images"] = images
    terms = OfferTerms(
        prices,
        fee,
        pct,
        abandon,
        margin,
        images,
        h2,
        tuple(framings),
        deposit,
        idle,
        connection_fields(offer),
        upstream_models,
        context_lengths,
        evict_after,
    )
    payload = canonical_json(offer).decode("utf-8")
    last = _LAST_OFFER["offer"]
    if last is not None and _LAST_OFFER["payload"] == payload:
        _remember_offer(last["sig"], terms)
        return dict(last)
    sig = sign_payload(offer)
    if sig:
        offer["sig_payload"] = payload
        offer["sig"] = sig
        _remember_offer(sig, terms)
        _LAST_OFFER.update(payload=payload, offer=dict(offer))
    else:
        logger.warning("confidential: serving an UNSIGNED offer (no NSEC configured)")
    return offer


confidential_router = APIRouter()


@confidential_router.get("/v1/confidential/offer")
async def confidential_offer() -> dict[str, Any]:
    try:
        return await build_offer()
    except FixedPricingRefused as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (OfferError, httpx.HTTPError) as exc:
        # The cause stays in the log: it can name the sidecar's address.
        logger.warning("confidential: offer unavailable: %s", exc)
        raise HTTPException(
            status_code=502, detail="confidential sidecar unavailable"
        ) from exc


async def models_fields() -> dict[str, dict[str, Any]]:
    """The additive ``confidential_upstream`` field for ``/v1/models``, by model id."""
    try:
        refuse_fixed_pricing()
        side = await cached_sidecar_offer()
    except Exception:
        return {}
    field = {
        "v": CONFIDENTIAL_VERSION,
        "offer_url": confidential_offer_url(),
        # Lets a client size its deposit before it fetches the offer.
        **pricing_fields(session_fee_msat(), abandon_fee_msat(), rate_surcharge_pct()),
    }
    if price_basis() == "list":
        # Confidential requests are priced from the provider's list price, not
        # the model's price here (the signed offer has the exact rates).
        field["price_basis"] = "list"
    out = {model_id: field for model_id in priced_models(side)}
    for model_id in priced_image_models(side, rate_surcharge_pct()):
        # Keyed by the provider's spelling in the offer; /v1/models lists the
        # node's lower-cased public id.
        out[model_id] = out[model_id.lower()] = {**field, "kind": "images"}
    return out


# ---------------------------------------------------------------------------
# Billing: the node's normal reservation / settlement path
# ---------------------------------------------------------------------------


@dataclass
class Billing:
    """One reservation (a request's, or a connection's deposit) against the
    client's ordinary API key."""

    key_hash: str
    model_id: str
    candidate: Candidate | None
    reserved_msats: int
    snapshot: Any  # auth.ReservationSnapshot
    # Frozen at setup: msats per 1k tokens ({"in", "cached_in", "cache_write",
    # "out"}; offers signed before cache writes were priced lack "cache_write";
    # "tiers": the rates of long prompts, ``rates_for_prompt``), surcharge
    # included.
    rates: dict[str, Any]
    # Frozen from the same offer; the larger fee is part of
    # ``reserved_msats``. ``session_fee_msat`` is what this request owes: the
    # offer's fee (``offer_session_fee_msat``) while the connection has no
    # settlement yet, 0 afterwards.
    session_fee_msat: int = 0
    offer_session_fee_msat: int = 0
    rate_surcharge_pct: float = 0.0
    abandon_fee_msat: int = 0
    # Image sessions: the frozen variant, the count and the rendered suffix;
    # the charge is ``msat_per_image × count`` plus the session fee.
    kind: str = "chat"
    variant: str | None = None
    count: int = 1
    msat_per_image: int = 0
    suffix: str = ""
    # Chat sessions: the pinned cap and the offer's completion margin.
    max_tokens: int = 0
    reserve_margin_tokens: int = 0
    # ``kind == "deposit"``: the reservation is a connection's deposit (no
    # model, no rates); ``candidate`` is then ``None``.
    # The id the request's suffix pins (the provider's; ``model_id`` when they
    # are the same, and always for images, whose offer is keyed by it).
    upstream_model: str = ""

    @property
    def pinned_model(self) -> str:
        return self.upstream_model or self.model_id


class BillingError(Exception):
    """A setup or request refused (unknown model, insufficient balance, bad
    credential)."""

    def __init__(
        self,
        message: str,
        status: int = 400,
        detail: Any = None,
        credential: bool = False,
        node_fault: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        # FastAPI-style detail, so clients parse it like a normal proxy error.
        self.detail: Any = detail if detail is not None else message
        # The refusal comes from validating the credential the caller chose
        # (an unknown key, a Cashu token that cannot be redeemed now, the
        # wallet lock its redemption waited for), whatever the status: a
        # caller can bring such a 5xx about at will, so it is no failure of
        # the node's own reservation path.
        self.credential = credential
        # The refusal is a failure of the node's own reservation path (its
        # database, the sidecar offer it could not fetch, its pricing mode),
        # which nothing the request names can bring about. Only such a
        # refusal returns a connection's deposit (§12.10, ``node_failure``);
        # a refusal about the request's model, parameters, offer or
        # credential never does, whatever its status.
        self.node_fault = node_fault and not credential


def _billing_error(exc: HTTPException) -> BillingError:
    """The node's usual HTTP error as a refusal: its body is the ``detail``,
    its message (when the body has one) the reason a client shows."""
    detail = exc.detail
    inner = detail.get("error") if isinstance(detail, dict) else None
    message = inner.get("message") if isinstance(inner, dict) else None
    if not isinstance(message, str) or not message:
        message = str(detail)
    return BillingError(message, exc.status_code, detail)


def _credential_error(exc: HTTPException) -> BillingError:
    """``_billing_error`` for a refusal of the credential itself."""
    out = _billing_error(exc)
    out.credential = True
    return out


def prompt_token_limit(model_obj: Any) -> int | None:
    """The largest prompt the node must reserve for: the model's context length.

    The prompt is opaque, so nothing smaller is safe. In particular the
    visible-body helper's ``context_length - max_completion_tokens`` is *not*
    a bound here: the completion cap pinned by the suffix is usually far below
    the model's own completion limit, so the provider accepts a prompt up to
    ``context_length - max_tokens`` and the difference would go unreserved
    (and, since the charge is capped at the reservation, unbilled).
    ``None`` when no context length is known (the caller then falls back to
    the model's undiscounted maximum cost). Only positive integers count: 0
    means unknown, and a negative value (bad provider metadata) would shrink
    the reservation, so ``reserve`` refuses such a model. The model's own
    context length and its catalogue's ``top_provider`` one can differ (the
    latter may describe another provider): the larger is reserved.
    """
    known = [int(cl) for cl in _context_lengths(model_obj) if _is_int(cl) and cl > 0]
    return max(known) if known else None


def _context_lengths(model_obj: Any) -> list[Any]:
    top = getattr(model_obj, "top_provider", None)
    return [
        getattr(top, "context_length", None) if top else None,
        getattr(model_obj, "context_length", None),
    ]


def _has_bad_context_length(model_obj: Any) -> bool:
    """A context length that is set but neither a non-negative integer: the
    model's derived maximum cost cannot be trusted either."""
    return any(
        cl is not None and not (_is_int(cl) and cl >= 0)
        for cl in _context_lengths(model_obj)
    )


def _undiscounted_max_cost_msats(model_obj: Any) -> int | None:
    """The model's maximum cost in msats without the tolerance discount that
    ``get_max_cost_for_model`` applies to visible-body requests."""
    sats = getattr(model_obj, "sats_pricing", None)
    max_cost = getattr(sats, "max_cost", None) if sats is not None else None
    if not isinstance(max_cost, (int, float)) or not math.isfinite(max_cost):
        return None
    if max_cost <= 0:
        return None
    return math.ceil(float(max_cost) * 1000)


def frozen_cost_msats(
    rates: dict[str, Any], usage: Any, reserved_msats: int
) -> int | None:
    """The cost of the provider-reported usage at the frozen rates (those of
    the tier its prompt selects, when the entry has ``tiers``).

    ``None`` when the usage carries no prompt/completion counts. Prompt tokens
    are billed at ``in``, less the cached reads (at ``cached_in``, never above
    ``in``) and the cache writes (at ``cache_write``, ``in`` when the offer has
    none), both counted inside ``prompt_tokens`` as OpenAI-style usage reports
    them. That is the bound the client checks against its signed offer; the
    cost is never more than the reservation either.
    """
    from .payment.usage import parse_token_count

    if (
        not isinstance(usage, dict)
        or not {
            "prompt_tokens",
            "completion_tokens",
        }
        <= usage.keys()
    ):
        return None
    # Counts that are not plain integers bill as if absent: the reservation.
    if not all(
        isinstance(usage[k], int) and not isinstance(usage[k], bool) and usage[k] >= 0
        for k in ("prompt_tokens", "completion_tokens")
    ):
        return None
    prompt = parse_token_count(usage["prompt_tokens"])
    completion = parse_token_count(usage["completion_tokens"])
    details = usage.get("prompt_tokens_details")
    cached = parse_token_count(
        details.get("cached_tokens") if isinstance(details, dict) else 0
    )
    cached = min(max(cached, 0), prompt)
    written = min(cache_write_tokens(usage), prompt - cached)
    rates = rates_for_prompt(rates, prompt)
    in_rate, out_rate = rates["in"], rates["out"]
    cached_rate = min(rates["cached_in"], in_rate)
    write_rate = rates.get("cache_write", in_rate)
    cost = math.ceil(
        (
            in_rate * (prompt - cached - written)
            + cached_rate * cached
            + write_rate * written
            + out_rate * completion
        )
        / 1000
    )
    return min(max(cost, 0), reserved_msats)


# Where OpenAI-style usage reports prompt-cache writes, first match wins:
# nested under ``prompt_tokens_details`` (Venice, OpenRouter, litellm), then
# Anthropic's top-level name (Venice repeats it there).
_CACHE_WRITE_DETAIL_KEYS = (
    "cache_creation_input_tokens",
    "cache_write_tokens",
    "cache_creation_tokens",
)


def cache_write_tokens(usage: dict[str, Any]) -> int:
    """Prompt tokens the provider reports as written to its prompt cache."""
    details = usage.get("prompt_tokens_details")
    found = (
        [details.get(k) for k in _CACHE_WRITE_DETAIL_KEYS]
        if isinstance(details, dict)
        else []
    )
    found.append(usage.get("cache_creation_input_tokens"))
    for v in found:
        # A whole number written as a float (``400.0``) is the same count: a
        # JavaScript client reads it as one, and both must price the same
        # usage the same way.
        if isinstance(v, float) and v.is_integer() and 0 < v < 2**53:
            v = int(v)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return 0


def _offer_expired(model_id: str) -> BillingError:
    message = (
        f"the signed offer is unknown or expired, or does not price {model_id!r}; "
        "refetch /v1/confidential/offer"
    )
    return BillingError(
        message, 409, {"error": {"type": "offer_expired", "message": message}}
    )


def _fee_not_accepted(fee: int, abandon: int) -> BillingError:
    message = (
        f"this node charges confidential fees (session {fee} msat, "
        f"abandoned request {abandon} msat); the request must accept them "
        "(session_fee_msat and abandon_fee_msat from the signed offer). "
        "Update the client."
    )
    return BillingError(
        message,
        409,
        {
            "error": {
                "type": "session_fee_not_accepted",
                "message": message,
                "session_fee_msat": fee,
                "abandon_fee_msat": abandon,
            }
        },
    )


def _security_view(connection: str, drop: tuple[str, ...] = ()) -> str:
    """The security-relevant part (``SECURITY_FIELDS`` and the images block
    without prices) of a ``connection_fields`` string, without ``drop``."""
    try:
        fields = json.loads(connection)
    except ValueError:
        return connection
    keep = {
        k: v
        for k, v in fields.items()
        if (k in SECURITY_FIELDS or k == "images") and k not in drop
    }
    return canonical_json(keep).decode("utf-8")


# A request that names an offer the node has not served for this long makes
# the node build its current offer first (``refresh_offer_for_request``): a
# quiet node, which nobody fetched an offer from, still judges a request
# against what it would sign now.
OFFER_REFRESH_S = 60.0


async def refresh_offer_for_request(offer_sig: str) -> None:
    """Before ``check_request_offer``: when the offer ``offer_sig`` was not
    served in the last ``OFFER_REFRESH_S``, build the node's current offer
    (``build_offer``, with its caches). An unchanged offer is then served
    again (its prices stay good), a changed one is the current offer the
    security comparison runs against. A failure to build leaves the node's
    memory as it was."""
    found = _SIGNED_OFFERS.get(offer_sig)
    if found is not None and time.monotonic() - found[0] < OFFER_REFRESH_S:
        return
    try:
        await build_offer()
    except Exception as exc:
        logger.warning("confidential: could not build the current offer: %s", exc)


def _connection_view(connection: str, drop: tuple[str, ...]) -> str:
    """A ``connection_fields`` string without the fields ``drop``."""
    if not drop:
        return connection
    try:
        fields = json.loads(connection)
    except ValueError:
        return connection
    if not isinstance(fields, dict):
        return connection
    keep = {k: v for k, v in fields.items() if k not in drop}
    return canonical_json(keep).decode("utf-8")


def check_request_offer(offer_sig: str, opened_on: OfferTerms) -> None:
    """A request on a connection opened on the offer ``opened_on`` names the
    offer ``offer_sig``. Raises ``BillingError`` (409):

    - ``offer_expired``: the node does not remember that offer, or has not
      served it for ``SIGNED_OFFER_TTL_S`` (it serves another one now). A
      connection keeps its opening offer remembered for the connection-level
      comparison, but its *prices* are good only while the node still serves
      it or for ``SIGNED_OFFER_TTL_S`` after it stopped: old rates do not
      outlive a price change by more than that (the client refetches and
      names the new offer; a price-only change keeps the connection).
    - ``offer_changed``: the named offer differs from the opening one in a
      connection-level field, or the offer the node serves now differs from
      the opening one in a security-relevant field (``SECURITY_FIELDS``):
      such a connection takes no further request, whichever offer the
      request names (the client opens a new connection).

    The connection is already open, so the framings the named offer lists
    are not compared: a framing the sidecar withdrew (``"2"``, with its
    ``h2`` block) ends no live connection. ``refresh_offer_for_request``
    runs first."""
    found = _SIGNED_OFFERS.get(offer_sig)
    fresh = found is not None and time.monotonic() - found[0] < SIGNED_OFFER_TTL_S
    terms = found[1] if fresh and found is not None else None
    if terms is None:
        message = (
            "the signed offer is unknown or expired; refetch /v1/confidential/offer"
        )
        raise BillingError(
            message, 409, {"error": {"type": "offer_expired", "message": message}}
        )
    current = _LAST_OFFER.get("offer")
    # A framing "2" the sidecar withdrew (no h2 block now) is not a change of
    # its rules: live connections keep working.
    drop = () if not isinstance(current, dict) or "h2" in current else ("h2",)
    if isinstance(current, dict) and _security_view(
        connection_fields(current), drop
    ) != _security_view(opened_on.connection, drop):
        message = (
            "the node's offer changed in what secures the connection (provider, "
            "head, suffix, key schedule or HTTP/2 rules) since the connection "
            "was opened; open a new connection"
        )
        raise BillingError(
            message, 409, {"error": {"type": "offer_changed", "message": message}}
        )
    if terms is opened_on:
        return
    # A named offer without the ``h2`` block is one served while framing "2"
    # is withdrawn: the connection keeps the HTTP/2 rules it was opened on.
    drop_h2 = ("h2",) if terms.h2 is None else ()
    if _connection_view(terms.connection, drop_h2) != _connection_view(
        opened_on.connection, drop_h2
    ):
        message = (
            "the offer this request names differs, in what describes the "
            "connection, from the one the connection was opened on; open a "
            "new connection"
        )
        raise BillingError(
            message, 409, {"error": {"type": "offer_changed", "message": message}}
        )


# The longest a setup or a request waits for the wallet lock before a
# first-use Cashu token is redeemed. Past it the node refuses with 503
# ``wallet_busy`` (the client may retry): the wait holds a pending setup slot
# or the connection's request, and a lock held by a slow redemption or payout
# must not keep either for longer. Only the wait is bounded: a redemption
# that has the lock runs to the end, under the mint operations' own deadlines.
WALLET_LOCK_TIMEOUT_S = 10.0


async def _validate_bearer(auth: str, session: Any, min_cost: int = 0) -> Any:
    """``auth.validate_bearer_key`` with the wallet-lock bound. A wait past it
    is a ``BillingError`` (503 ``wallet_busy``); the node's usual refusals
    stay ``HTTPException`` for the caller to map."""
    from .auth import validate_bearer_key
    from .wallet import WalletBusyError

    try:
        return await validate_bearer_key(
            auth,
            session,
            min_cost=min_cost,
            wallet_lock_timeout_s=WALLET_LOCK_TIMEOUT_S,
        )
    except HTTPException:
        raise
    except WalletBusyError as exc:
        message = "the node's wallet is busy; retry shortly"
        raise BillingError(
            message,
            503,
            {
                "error": {
                    "type": "wallet_busy",
                    "message": message,
                    "retry_after_s": 1,
                }
            },
            credential=True,
        ) from exc
    except SQLAlchemyError as exc:
        # The node's database failed under the check: whatever credential
        # was named, that is the node's own failure (§12.10 row 6).
        logger.warning(
            "confidential: the credential check hit a database error: %r", exc
        )
        raise BillingError(
            "the node could not check the credential now", 503, node_fault=True
        ) from exc
    except Exception as exc:
        # Anything else the check of a caller-chosen credential raises (a
        # malformed token the parser did not foresee): the credential's
        # refusal, never the node's failure.
        logger.warning("confidential: the credential could not be checked: %r", exc)
        raise BillingError(
            "the credential could not be checked", 500, credential=True
        ) from exc


def _refuse_fixed_pricing_setup() -> None:
    try:
        refuse_fixed_pricing()
    except FixedPricingRefused as exc:
        # The node's pricing mode, whatever the request names.
        raise BillingError(str(exc), 503, node_fault=True) from exc


async def _sidecar_offer_for_reservation() -> dict[str, Any]:
    """The sidecar offer a reservation reads; its absence is the node's."""
    try:
        return await cached_sidecar_offer()
    except BillingError:
        raise
    except Exception as exc:
        logger.warning("confidential: sidecar offer unavailable: %s", exc)
        raise BillingError(
            "confidential sidecar unavailable", 503, node_fault=True
        ) from exc


async def _reserve_funds(
    key: Any, max_cost: int, session: Any, *, exact: bool = False
) -> Any:
    """``pay_for_request`` for an amount already computed, raised to the
    node's minimum request unless ``exact``. Its refusals of
    the amount (402, an expired key's 403) are the request's; a 5xx it
    answers, or any failure of the write itself, is the node's own."""
    from .auth import pay_for_request

    try:
        return await pay_for_request(key, max_cost, session, exact=exact)
    except HTTPException as exc:
        out = _billing_error(exc)
        out.node_fault = exc.status_code >= 500
        raise out from exc
    except Exception as exc:
        logger.exception("confidential: the reservation could not be written")
        raise BillingError("reservation failed", 500, node_fault=True) from exc


def _unreservable(model_id: str, exc: Exception) -> BillingError:
    """A model the node cannot compute a reservation for (its catalogue row
    or rates): a refusal of the model the request named, not the node's
    failure, so naming such a model never returns a deposit."""
    logger.warning("confidential: no reservation for model %r: %r", model_id, exc)
    return BillingError(f"model {model_id!r} cannot be reserved now", 503)


async def check_credential(auth: str, offer_sig: str) -> str:
    """The credential check of a setup (``reserve_deposit`` then reserves
    the connection deposit, no request yet): the
    offer the client verified is one this node signed recently, and the
    bearer is valid with an available balance of at least the node's minimum
    request cost and that offer's fees. Returns the key's hash.

    A Cashu token is redeemed here, as by any first use. The money is
    reserved per ``request`` (``reserve``), which checks the credential again.
    """
    from .core.db import create_session

    _refuse_fixed_pricing_setup()
    terms = signed_offer_terms(offer_sig)
    if terms is None:
        message = (
            "the signed offer is unknown or expired; refetch /v1/confidential/offer"
        )
        raise BillingError(
            message, 409, {"error": {"type": "offer_expired", "message": message}}
        )
    floor = max(
        1,
        int(settings.min_request_msat),
        terms.session_fee_msat,
        terms.abandon_fee_msat,
    )
    async with create_session() as session:
        try:
            key = await _validate_bearer(auth, session, min_cost=floor)
        except HTTPException as exc:
            raise _billing_error(exc) from exc
        return str(key.hashed_key)


async def reserve_deposit(auth: str, offer_sig: str) -> Billing | None:
    """Reserve the connection deposit of a setup, through the node's
    ordinary reservation (``pay_for_request``).

    The amount is the one in the signed offer ``offer_sig`` names
    (``connection_deposit_msat``): the client verified that offer and names
    it in its setup, which is its acceptance. Returns ``None`` when that offer asks for no deposit. A balance that does not cover it is
    refused with 402 and ``connection_deposit_unfunded``: the caller has not
    dialed the sidecar yet, so nothing is garbled for such a client.
    """
    from .auth import pay_for_request
    from .core.db import create_session

    terms = signed_offer_terms(offer_sig)
    if terms is None:
        message = (
            "the signed offer is unknown or expired; refetch /v1/confidential/offer"
        )
        raise BillingError(
            message, 409, {"error": {"type": "offer_expired", "message": message}}
        )
    raw = terms.connection_deposit_msat
    deposit = raw if _is_int(raw) and raw > 0 else 0
    if deposit == 0:
        return None
    async with create_session() as session:
        try:
            key = await _validate_bearer(auth, session, min_cost=deposit)
            snapshot = await pay_for_request(key, deposit, session)
        except HTTPException as exc:
            if exc.status_code != 402:
                raise _billing_error(exc) from exc
            message = (
                f"the balance does not cover the connection deposit of {deposit} "
                "msat (released by the connection's first settled request)"
            )
            detail: Any = exc.detail
            inner = detail.get("error") if isinstance(detail, dict) else None
            if isinstance(inner, dict):
                # The node's usual 402 body (so a client's top-up handling
                # applies), marked as the deposit's.
                detail = {
                    **detail,
                    "error": {
                        **inner,
                        "type": "connection_deposit_unfunded",
                        "message": message,
                        "connection_deposit_msat": deposit,
                    },
                }
            else:
                detail = {
                    "error": {
                        "type": "connection_deposit_unfunded",
                        "message": message,
                        "connection_deposit_msat": deposit,
                    }
                }
            raise BillingError(message, 402, detail) from exc
        return Billing(
            key.hashed_key,
            DEPOSIT_MODEL_ID,
            None,
            snapshot.reserved_msats,
            snapshot,
            {},
            kind="deposit",
        )


async def _chat_reservation_msats(
    model_id: str,
    cand: Candidate,
    terms: OfferTerms,
    rates: dict[str, Any],
    max_tokens: int,
    session: Any,
) -> int:
    """The worst case ``reserve`` holds for a chat request (see there)."""
    from .payment.helpers import get_max_cost_for_model

    fee, pct = terms.session_fee_msat, terms.rate_surcharge_pct
    abandon = max(terms.abandon_fee_msat, fee)
    margin = terms.reserve_margin_tokens
    # The limit the named offer signed (the client checks the reservation
    # against it), else the catalogue's: an offer without the field, or a
    # model it lists none for.
    limit = terms.context_lengths.get(model_id) or prompt_token_limit(cand.model)
    if limit is None:
        if _has_bad_context_length(cand.model):
            raise BillingError(f"model {model_id!r} has an invalid context length", 503)
        undiscounted = _undiscounted_max_cost_msats(cand.model)
        if undiscounted is None:
            undiscounted = await get_max_cost_for_model(model_id, session, cand.model)
        # The full maximum (no tolerance discount: the body is opaque),
        # plus the completion margin, like the context-length branch. The
        # model's maximum prices the prompt at the input rate; a prompt
        # the provider bills as cache writes costs more when that rate is
        # higher, so the maximum is scaled by their ratio. That scales the
        # completion part too and over-reserves slightly, which is the
        # safe side: the charge is capped at the reservation. Clients
        # check the reservation with this exact formula.
        in_rate = rates["in"]
        write_rate = rates.get("cache_write", 0.0)
        ratio = (
            max(1.0, write_rate / in_rate) if in_rate > 0 and write_rate > 0 else 1.0
        )
        max_cost = max(
            settings.min_request_msat,
            math.ceil(
                undiscounted * ratio * (1.0 + pct / 100.0)
                + margin * rates["out"] / 1000
            ),
        )
    else:
        max_cost = max(
            settings.min_request_msat,
            reservation_usage_msats(rates, limit, max_tokens + margin),
        )
    max_cost += max(fee, abandon)
    return int(max_cost)


async def reserve(
    auth: str,
    model_id: str,
    max_tokens: int,
    offer_sig: str,
    accepted_fee_msat: int | None = None,
    accepted_abandon_fee_msat: int | None = None,
    session_fee_due: bool = True,
) -> Billing:
    """Validate the bearer, freeze the rates and reserve the worst case.

    ``session_fee_due`` is False once the connection had a settlement: the
    request then owes no session fee (the client still echoes the offer's).

    The prompt is opaque to the node, so the reservation covers the model's
    full context length (the one the named offer signs in ``context_lengths``)
    plus the pinned ``max_tokens`` (which π_WIN enforces
    before the upstream starts) and the offer's completion margin (a provider
    may bill slightly past the cap), at the frozen rates. Without a known
    context length it is the model's undiscounted maximum cost (no tolerance
    discount) plus the same margin. Refused under fixed pricing (an older
    signed offer may still name the model). The larger of the frozen offer's session
    and abandon fees is added on top; the client must have accepted exactly
    those fees. Everything is frozen from the signed offer ``offer_sig`` names;
    an unknown or expired offer is refused (409).
    """
    from .core.db import create_session

    _refuse_fixed_pricing_setup()
    side = await _sidecar_offer_for_reservation()
    cand = offered_models(side).get(model_id)
    if cand is None:
        raise BillingError(f"model {model_id!r} is not served confidentially")
    terms = signed_offer_terms(offer_sig)
    rates = signed_offer_rates(offer_sig, model_id)
    if terms is None or rates is None:
        raise _offer_expired(model_id)
    # The suffix pins the provider's id as the named offer lists it (the
    # client rendered it from there). Should the provider id have changed
    # since, the client must refetch: the sidecar renders the current one.
    upstream_model = pinned_model(terms, model_id)
    if upstream_model != (getattr(cand, "provider_model", None) or model_id):
        raise _offer_expired(model_id)
    fee, pct = terms.session_fee_msat, terms.rate_surcharge_pct
    abandon = max(terms.abandon_fee_msat, fee)
    margin = terms.reserve_margin_tokens
    if (fee > 0 and accepted_fee_msat != fee) or (
        abandon > 0 and accepted_abandon_fee_msat != abandon
    ):
        raise _fee_not_accepted(fee, abandon)
    async with create_session() as session:
        try:
            key = await _validate_bearer(auth, session)
        except HTTPException as exc:
            raise _credential_error(exc) from exc
        try:
            max_cost = await _chat_reservation_msats(
                model_id, cand, terms, rates, max_tokens, session
            )
        except BillingError:
            raise
        except Exception as exc:
            raise _unreservable(model_id, exc) from exc
        snapshot = await _reserve_funds(key, max_cost, session)
        return Billing(
            key.hashed_key,
            model_id,
            cand,
            snapshot.reserved_msats,
            snapshot,
            rates,
            session_fee_msat=fee if session_fee_due else 0,
            offer_session_fee_msat=fee,
            rate_surcharge_pct=pct,
            abandon_fee_msat=abandon,
            max_tokens=max_tokens,
            reserve_margin_tokens=margin,
            upstream_model=upstream_model,
        )


def _warn_completion_overshoot(billing: Billing, usage: Any) -> None:
    """Log a provider that reports more completion tokens than the pinned
    cap plus the margin (the charge is still capped at the reservation)."""
    completion = usage.get("completion_tokens") if isinstance(usage, dict) else None
    limit = billing.max_tokens + billing.reserve_margin_tokens
    if (
        billing.max_tokens > 0
        and isinstance(completion, int)
        and not isinstance(completion, bool)
        and completion > limit
    ):
        logger.warning(
            "confidential: usage exceeds the pinned max_tokens",
            extra={
                "model": billing.model_id,
                "completion_tokens": completion,
                "max_tokens": billing.max_tokens,
                "reserve_margin_tokens": billing.reserve_margin_tokens,
            },
        )


def _warn_priced_variant(billing: Billing, usage: Any) -> None:
    """Log usage that reports a priced variant (fast mode, US-only inference).

    The charge stays at the frozen rates the client accepted: the offer
    leaves out models with known multipliers, so this is a provider billing
    a variant the node did not know it had, and the node pays the difference.
    """
    from .payment.usage_multipliers import pricing_dimensions, usage_multiplier

    if not isinstance(usage, dict):
        return
    dimensions = pricing_dimensions(usage)
    if dimensions and usage_multiplier(None, dimensions, warn=False) != 1.0:
        logger.warning(
            "confidential: usage reports a priced variant; charged at the frozen rates",
            extra={"model": billing.model_id, **dimensions},
        )


def settle_cost(billing: Billing, usage_event: dict[str, Any]) -> int:
    """What ``settle`` charges for ``usage_event``: the usage at the frozen
    rates plus the session fee the request owes, capped at the reservation;
    the reservation when the event has no token counts."""
    usage_cost = frozen_cost_msats(
        billing.rates, usage_event.get("usage"), billing.reserved_msats
    )
    if usage_cost is None:
        return billing.reserved_msats
    return min(usage_cost + billing.session_fee_msat, billing.reserved_msats)


def billed_rates(billing: Billing, usage_event: dict[str, Any]) -> dict[str, Any]:
    """The receipt's ``rates``: those ``settle_cost`` billed the usage at, with
    ``above`` when they are a tier's; the entry's own for an event without
    token counts (charged the reservation)."""
    usage = usage_event.get("usage")
    prompt = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    return rates_for_prompt(
        billing.rates, prompt if _is_int(prompt) and prompt > 0 else 0
    )


def flat_cost(billing: Billing) -> int:
    """What ``settle_flat`` charges: the frozen price × count plus the session
    fee the request owes, capped at the reservation."""
    return min(
        billing.msat_per_image * billing.count + billing.session_fee_msat,
        billing.reserved_msats,
    )


async def settle(billing: Billing, usage_event: dict[str, Any]) -> dict[str, Any]:
    """Charge the π_C3S-verified usage at the frozen rates, plus the session
    fee the request owes (0 after the connection's first settlement).

    Returns ``{"cost_msats", "balance_msats"}``. The cost is capped at the
    reservation (which includes the fee). A usage event without token counts
    is charged the reservation. Raises if nothing was finalized.
    """
    _warn_completion_overshoot(billing, usage_event.get("usage"))
    _warn_priced_variant(billing, usage_event.get("usage"))
    cost = settle_cost(billing, usage_event)
    if cost == 0:
        return {"cost_msats": 0, "balance_msats": await release(billing)}
    return {"cost_msats": cost, "balance_msats": await _charge(billing, cost)}


async def reserve_image(
    auth: str,
    model_id: str,
    variant_id: str,
    count: int,
    offer_sig: str,
    accepted_fee_msat: int | None = None,
    accepted_abandon_fee_msat: int | None = None,
    session_fee_due: bool = True,
) -> Billing:
    """Validate the bearer and reserve a flat-priced image request.

    The price per image is frozen from the signed offer ``offer_sig`` names;
    the reservation is that price × ``count`` plus the larger of the frozen
    session and abandon fees, which the client must have accepted. An unknown
    or expired offer, model or variant is refused (409), like chat.
    """
    from .core.db import create_session

    _refuse_fixed_pricing_setup()
    side = await _sidecar_offer_for_reservation()
    if images_endpoint(side) is None:
        raise BillingError("this node does not serve confidential images")
    cand = candidate_for(model_id, str(side.get("upstream_host", "")))
    terms = signed_offer_terms(offer_sig)
    variant = (
        signed_image_variant(terms, model_id, variant_id) if terms is not None else None
    )
    if cand is None or terms is None or variant is None or terms.images is None:
        raise _offer_expired(model_id)
    max_count = int(terms.images.get("max_count", 1))
    if _is_int(variant.get("max_count")):
        max_count = min(max_count, variant["max_count"])
    if not _is_int(count) or not 1 <= count <= max_count:
        raise BillingError(f"count must be an integer in [1, {max_count}]")
    raw_price: Any = variant.get("msat_per_image")
    if not _is_int(raw_price) or raw_price <= 0:
        # Signed prices are whole millisats; anything else is not ours.
        raise _offer_expired(model_id)
    per_image: int = raw_price
    fee = terms.session_fee_msat
    abandon = max(terms.abandon_fee_msat, fee)
    if (fee > 0 and accepted_fee_msat != fee) or (
        abandon > 0 and accepted_abandon_fee_msat != abandon
    ):
        raise _fee_not_accepted(fee, abandon)
    try:
        suffix = render_image_suffix(
            model_id,
            str(terms.images.get("count_key", DEFAULT_IMAGE_COUNT_KEY)),
            count,
            terms.images.get("fixed_pins", []),
            variant.get("pins", []),
        )
    except Exception as exc:
        raise _unreservable(model_id, exc) from exc
    async with create_session() as session:
        try:
            key = await _validate_bearer(auth, session)
        except HTTPException as exc:
            raise _credential_error(exc) from exc
        max_cost = per_image * count + max(fee, abandon)
        # Exactly the quote: the reservation is what a request that is never
        # settled costs, and the client was told no minimum above the price.
        snapshot = await _reserve_funds(key, max_cost, session, exact=True)
        return Billing(
            key.hashed_key,
            model_id,
            cand,
            snapshot.reserved_msats,
            snapshot,
            {},
            session_fee_msat=fee if session_fee_due else 0,
            offer_session_fee_msat=fee,
            rate_surcharge_pct=terms.rate_surcharge_pct,
            abandon_fee_msat=abandon,
            kind="images",
            variant=variant_id,
            count=count,
            msat_per_image=per_image,
            suffix=suffix,
        )


async def settle_flat(billing: Billing) -> dict[str, Any]:
    """Charge a flat image request: the frozen price × count plus the session
    fee the request owes, capped at the reservation. Returns ``{"cost_msats", "balance_msats"}``."""
    cost = flat_cost(billing)
    if cost == 0:
        return {"cost_msats": 0, "balance_msats": await release(billing)}
    return {"cost_msats": cost, "balance_msats": await _charge(billing, cost)}


async def charge_fee(billing: Billing, fee_msat: int) -> int | None:
    """Charge exactly ``fee_msat`` (the session fee for a provider refusal, the
    abandon fee for a session that ended without a request) and release the
    rest of the reservation. Returns the key's balance."""
    return await _charge(billing, max(0, min(fee_msat, billing.reserved_msats)))


async def release(billing: Billing) -> int | None:
    """Release the whole reservation: charge nothing (the node itself failed
    or the session never reached the sidecar).

    Returns the key's balance.
    """
    from .auth import release_reservation
    from .core.db import ApiKey, create_session

    async with create_session() as session:
        if not await release_reservation(
            billing.snapshot, session, billing.reserved_msats
        ):
            raise BillingError("reservation could not be released", 500)
        key = await session.get(ApiKey, billing.key_hash)
        return int(key.balance) if key is not None else None


async def charge_reservation(billing: Billing) -> int | None:
    """The upstream received the request but the client disclosed no usage.

    Unlike EHBP, where the node reads the provider's usage itself, here the
    client controls the disclosure: charging nothing would make withholding it
    free. The full reservation is charged instead. Returns the key's balance.
    """
    return await _charge(billing, billing.reserved_msats)


async def _charge(billing: Billing, cost_msats: int) -> int | None:
    """Finalize the reservation, charging ``cost_msats`` (≤ reserved)."""
    from .core.db import ApiKey, create_session
    from .upstream.ehbp import finalize_ehbp_actual_cost_payment

    async with create_session() as session:
        key = await session.get(ApiKey, billing.key_hash)
        if key is None:
            raise BillingError("api key vanished during the session", 500)
        charged = await finalize_ehbp_actual_cost_payment(
            key,
            session,
            billing.reserved_msats,
            billing.model_id,
            {"total_msats": cost_msats},
            billing.snapshot,
        )
        if charged != cost_msats:
            raise BillingError("reservation could not be charged", 500)
        return int(key.balance)
