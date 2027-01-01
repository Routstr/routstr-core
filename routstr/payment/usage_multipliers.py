"""Price multipliers keyed on what a response's usage says it was served with.

Some upstreams bill one model at several prices depending on how the request
ran, and report which one in ``usage`` or the response envelope: Anthropic's
fast mode (``usage.speed == "fast"``), US-only inference
(``usage.inference_geo == "us"``), and paid processing tiers
(``service_tier == "priority"`` on OpenAI, Azure, Fireworks, and Gemini).
The multipliers are model data, not code: each model carries
``{usage_field: {value: multiplier}}``, filled at discovery by a
:class:`UsageMultiplierSource`, and billing multiplies every token rate by
the product of the entries the response matches. Published prices are a floor
a source can only raise, never lower.

Request fees (``request``, ``web_search``) are not token rates and stay as is.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, TypeGuard

from ..core import get_logger
from ..core.settings import settings

if TYPE_CHECKING:
    from .models import Model

logger = get_logger(__name__)

UsageMultipliers = dict[str, dict[str, float]]

# Usage fields a multiplier may key on. Kept explicit so an arbitrary string an
# upstream echoes in ``usage`` can never select a price.
PRICING_DIMENSIONS = ("speed", "inference_geo", "service_tier")

# Values that cost nothing extra. A response reporting one needs no
# multiplier, so a model without an entry for it is not a gap.
BASELINE_VALUES = {
    "speed": {"standard"},
    "inference_geo": {"global", "not_available"},
    "service_tier": {
        "auto",
        "default",
        "on_demand",
        "scale",
        "standard",
        "standard_only",
    },
}

# OpenAI renamed the priority tier to "fast"; responses may report either.
_SERVICE_TIER_ALIASES = {"fast": "priority"}

# Published price floors: Anthropic fast mode 2x and US-only inference 1.1x.
# The node is charged at least this whenever the response reports the variant,
# so a missing, failed or lower lookup must not bill below it.
#
# ``service_tier`` differs per model (priority runs from 1.25x on Fireworks to
# 2.5x on gpt-5.5), so its entries are only a floor for the reservation.
# Settlement uses ``service_tier_multipliers``. Flex costs half or less of
# standard, but is held and, without a known price, billed at the base rate.
PUBLISHED_MULTIPLIERS: UsageMultipliers = {
    "speed": {"fast": 2.0},
    "inference_geo": {"us": 1.1},
    "service_tier": {"priority": 2.5, "flex": 1.0},
}


class TokenRateMultipliers(NamedTuple):
    input: float
    output: float
    cache_read: float
    cache_write: float

    @classmethod
    def uniform(cls, multiplier: float) -> TokenRateMultipliers:
        return cls(multiplier, multiplier, multiplier, multiplier)


class UsageMultiplierSource(Protocol):
    """Where model multipliers come from; swap implementations via settings."""

    async def fetch(self, model_ids: Iterable[str]) -> dict[str, UsageMultipliers]:
        """Return multipliers for the models the source knows.

        Models the source has no data for are omitted, not mapped to ``{}``,
        so callers can keep a previously known value.
        """
        ...


def _is_valid_multiplier(rate: object) -> TypeGuard[int | float]:
    return (
        isinstance(rate, (int, float))
        and not isinstance(rate, bool)
        and math.isfinite(rate)
        and rate > 0
    )


def _normalize_dimension_value(value: object, field: str = "") -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if field == "service_tier":
        normalized = _SERVICE_TIER_ALIASES.get(normalized, normalized)
    return normalized or None


def pricing_dimensions(usage_data: Mapping[str, object]) -> dict[str, str]:
    """Pick the price-relevant fields a response's usage reported."""
    dims: dict[str, str] = {}
    for field in PRICING_DIMENSIONS:
        normalized = _normalize_dimension_value(usage_data.get(field), field)
        # ``auto`` asks the upstream to choose; it never names a served tier.
        if normalized is not None and normalized != "auto":
            dims[field] = normalized
    return dims


def response_pricing_dimensions(
    response_data: Mapping[str, object],
) -> dict[str, str]:
    """Pick price-relevant fields from a response envelope and its ``usage``.

    Anthropic reports ``speed``, ``inference_geo``, and ``service_tier`` inside
    ``usage``. OpenAI-family endpoints report ``service_tier`` at the top level
    of the response JSON (or inside ``response`` on streaming Responses API
    events). ``usage`` fields take precedence over outer envelope fields when
    both are present.
    """
    dims: dict[str, str] = {}
    nested_response = response_data.get("response")
    nested_message = response_data.get("message")

    for envelope in (response_data, nested_response, nested_message):
        if isinstance(envelope, Mapping):
            dims.update(
                pricing_dimensions({"service_tier": envelope.get("service_tier")})
            )

    for usage in (
        nested_response.get("usage") if isinstance(nested_response, Mapping) else None,
        nested_message.get("usage") if isinstance(nested_message, Mapping) else None,
        response_data.get("usage"),
    ):
        if isinstance(usage, Mapping):
            dims.update(pricing_dimensions(usage))

    return dims


def is_billable_service_tier(value: object, model: Model | None = None) -> bool:
    """True for a tier that costs no more than standard or has a known price."""
    normalized = _normalize_dimension_value(value, "service_tier")
    if normalized is None:
        return False
    if normalized == "flex" or normalized in BASELINE_VALUES["service_tier"]:
        return True
    if model is None:
        return False
    return (
        known_tier_multipliers(
            model.usage_multipliers, normalized, model.id, model.litellm_cost_key
        )
        is not None
    )


def is_forwarded_service_tier(
    value: object, model: Model | None = None, reports_usd_cost: bool = False
) -> bool:
    """True for a tier this node can bill, so it may reach the upstream.

    ``priority`` (alias ``fast``) needs no known price when the upstream reports
    its own USD cost. Fixed pricing bills no multiplier, so it forwards no tier
    that costs more than standard.
    """
    if settings.fixed_pricing:
        return is_billable_service_tier(value)
    return is_billable_service_tier(value, model) or (
        reports_usd_cost
        and _normalize_dimension_value(value, "service_tier") == "priority"
    )


def sanitize_request_service_tier(
    data: dict[str, Any],
    model: Model | None = None,
    reports_usd_cost: bool = False,
) -> bool:
    """Ensure forwarded requests never carry an unpriced ``service_tier``.

    Tiers accepted by ``is_forwarded_service_tier`` are normalized. Anything
    else is stripped, so the request runs, and is billed, at the standard rate.

    Returns ``True`` if ``data`` was modified.
    """
    if "service_tier" not in data:
        return False
    raw = data["service_tier"]
    normalized = _normalize_dimension_value(raw, "service_tier")
    if is_forwarded_service_tier(raw, model, reports_usd_cost):
        if raw != normalized:
            data["service_tier"] = normalized
            return True
        return False
    logger.warning(
        "Stripping unpriced service_tier from upstream request",
        extra={"service_tier": raw},
    )
    data.pop("service_tier", None)
    return True


def usage_multiplier(
    multipliers: UsageMultipliers | None,
    dimensions: Mapping[str, str],
    model_id: str = "",
    *,
    warn: bool = True,
) -> float:
    """Product of the multipliers matching the reported dimensions.

    Each is the larger of the published floor and the model's own value.
    ``warn=False`` silences the unknown-variant warning for callers reading
    client-supplied values (the reservation) rather than upstream usage.
    """
    if not isinstance(multipliers, dict):
        multipliers = {}
    factor = 1.0
    for field, value in dimensions.items():
        normalized = _normalize_dimension_value(value, field)
        if normalized is None:
            continue
        if normalized in BASELINE_VALUES.get(field, ()):
            continue
        known = [
            float(rate)
            for rate in (
                PUBLISHED_MULTIPLIERS.get(field, {}).get(normalized),
                multipliers.get(field, {}).get(normalized),
            )
            if _is_valid_multiplier(rate)
        ]
        if not known:
            # The upstream says the request ran on a priced variant with no
            # published or sourced multiplier, so this bills at the base
            # rate. Loud, because it may under-bill.
            if warn:
                logger.warning(
                    "No usage multiplier for reported pricing dimension; billing base rate",
                    extra={"model": model_id, "field": field, "value": normalized},
                )
            continue
        factor *= max(known)
    return factor


def known_tier_multipliers(
    multipliers: UsageMultipliers | None,
    tier: str,
    model_id: str,
    cost_key: str | None = None,
) -> TokenRateMultipliers | None:
    """The model's own multiplier, else its tier rates in LiteLLM's cost map."""
    own = (multipliers or {}).get("service_tier", {}).get(tier)
    if _is_valid_multiplier(own):
        return TokenRateMultipliers.uniform(own)
    if tier == "priority" and "claude" in model_id.lower():
        # Anthropic reports "priority" for prepaid committed capacity, which
        # has no per-token surcharge.
        return TokenRateMultipliers.uniform(1.0)
    if tier in ("priority", "flex"):
        return litellm_tier_multipliers(model_id, tier, cost_key)
    return None


def service_tier_multipliers(
    multipliers: UsageMultipliers | None,
    tier: str,
    model_id: str = "",
    cost_key: str | None = None,
) -> TokenRateMultipliers:
    """What the served ``service_tier`` costs relative to the standard rates.

    Falls back to the published default for a tier the upstream chose itself.
    """
    return known_tier_multipliers(
        multipliers, tier, model_id, cost_key
    ) or TokenRateMultipliers.uniform(
        usage_multiplier(None, {"service_tier": tier}, model_id)
    )


def litellm_tier_multipliers(
    model_id: str, tier: str, cost_key: str | None = None
) -> TokenRateMultipliers | None:
    """Tier-to-standard ratio of each token rate LiteLLM lists for the model.

    ``cost_key`` names the serving provider's entry. The bare id can belong to
    another provider with other tier rates (Vertex for Gemini, OpenAI for Azure).
    """
    from .models import litellm_cost_entry

    entry = (
        (litellm_cost_entry(cost_key) if cost_key else None)
        or litellm_cost_entry(model_id)
        or {}
    )
    ratios = [
        round(tier_rate / base_rate, 6)
        if _is_valid_multiplier(base_rate := entry.get(field))
        and _is_valid_multiplier(tier_rate := entry.get(f"{field}_{tier}"))
        else None
        for field in (
            "input_cost_per_token",
            "output_cost_per_token",
            "cache_read_input_token_cost",
            "cache_creation_input_token_cost",
        )
    ]
    known = [ratio for ratio in ratios if ratio is not None]
    low, high = (
        (1.0, PUBLISHED_MULTIPLIERS["service_tier"]["priority"])
        if tier == "priority"
        else (0.0, 1.0)
    )
    # The map has typos (gpt-5-nano priority at 50x); do not bill on those.
    if not known or min(known) < low or max(known) > high:
        return None
    # A priority listed at the standard rate (gemini-2.5-pro) has no known premium.
    if tier == "priority" and max(known) == 1.0:
        return None
    return TokenRateMultipliers(
        *(max(known) if ratio is None else ratio for ratio in ratios)
    )
