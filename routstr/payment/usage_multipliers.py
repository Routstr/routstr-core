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
from typing import Any, Protocol, TypeGuard

from ..core import get_logger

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
    "service_tier": {"auto", "default", "standard", "scale"},
}

# Published price floors: Anthropic fast mode 2x and US-only inference 1.1x;
# priority service tier 2.5x (covering OpenAI up to 2.5x, Azure up to 2.5x,
# Fireworks up to 2.0x, and Gemini 1.8x). The node is charged at least this
# whenever the response reports the variant, so a missing, failed or lower
# lookup must not bill below it.
PUBLISHED_MULTIPLIERS: UsageMultipliers = {
    "speed": {"fast": 2.0},
    "inference_geo": {"us": 1.1},
    "service_tier": {"priority": 2.5},
}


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


def _normalize_dimension_value(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized or None


def pricing_dimensions(usage_data: Mapping[str, object]) -> dict[str, str]:
    """Pick the price-relevant fields a response's usage reported."""
    dims: dict[str, str] = {}
    for field in PRICING_DIMENSIONS:
        normalized = _normalize_dimension_value(usage_data.get(field))
        if normalized is not None:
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
            tier = _normalize_dimension_value(envelope.get("service_tier"))
            if tier is not None:
                dims["service_tier"] = tier

    for usage in (
        nested_response.get("usage") if isinstance(nested_response, Mapping) else None,
        nested_message.get("usage") if isinstance(nested_message, Mapping) else None,
        response_data.get("usage"),
    ):
        if isinstance(usage, Mapping):
            dims.update(pricing_dimensions(usage))

    return dims


def is_known_service_tier(
    value: object,
    multipliers: UsageMultipliers | None = None,
) -> bool:
    """True when ``value`` is a known baseline or priced ``service_tier``."""
    normalized = _normalize_dimension_value(value)
    if normalized is None:
        return False
    if normalized in BASELINE_VALUES.get("service_tier", ()):
        return True
    if normalized in PUBLISHED_MULTIPLIERS.get("service_tier", {}):
        return True
    if isinstance(multipliers, Mapping):
        tier_rates = multipliers.get("service_tier")
        if isinstance(tier_rates, Mapping) and _is_valid_multiplier(
            tier_rates.get(normalized)
        ):
            return True
    return False


def sanitize_request_service_tier(
    data: dict[str, Any],
    multipliers: UsageMultipliers | None = None,
) -> bool:
    """Ensure forwarded requests never carry an unpriced ``service_tier``.

    Baseline tiers (``auto``, ``default``, ``standard``, ``scale``) and priced
    tiers (``priority`` or any model-configured tier with a valid multiplier)
    are normalized to lowercase and forwarded. Any unknown, empty, or
    non-string value is stripped so clients cannot trigger an unpriced
    upstream tier.

    Returns ``True`` if ``data`` was modified.
    """
    if "service_tier" not in data:
        return False
    raw = data["service_tier"]
    if is_known_service_tier(raw, multipliers):
        normalized = _normalize_dimension_value(raw)
        assert normalized is not None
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
        normalized = _normalize_dimension_value(value)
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
