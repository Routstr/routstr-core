"""The one definition of a billable rate, with no dependencies of its own.

A rate reaches the node from an upstream catalog, the LiteLLM cost map, an
operator's admin edit, a legacy database row and the BTC/USD feed. Each of those
readers needs the same two questions answered — is this value a rate at all, and
is it a rate a request can be billed on — so both answers live here, in a module
that imports nothing from the package. Every guard then shares one definition
instead of drifting, and no caller needs a deferred import to reach it.
"""

import math

# The rates a request can bill on. Derived fields (``max_*_cost``) are excluded
# — they are computed carriers, not charged rates. One definition, shared by the
# admin write edge and the served/routed guards, so they all cover the same set.
BILLABLE_PRICING_FIELDS = (
    "prompt",
    "completion",
    "request",
    "image",
    "image_output",
    "web_search",
    "internal_reasoning",
    "input_cache_read",
    "input_cache_write",
    "input_audio",
)


def is_usable_rate(rate: float) -> bool:
    """True if a single billable rate is a number a request could be billed on.

    The one definition of a usable rate, so every guard that asks the question
    answers it identically. A rate qualifies only when it is finite and
    non-negative; zero is usable (it means "free", which is a real price) but
    ``NaN``, ``±inf`` and negatives are not prices at all.

    Non-finite: ``inf > 0`` is True, so an infinite rate reads as chargeable and
    would be served, routed and billed as ``inf``; ``NaN`` poisons every total it
    enters and defeats ordinary comparisons, since ``NaN > 0``, ``NaN < 0`` and
    ``NaN == 0`` are all False. Negative: a negative rate produces a negative
    cost, which the settlement path subtracts from the balance — it pays the
    caller to make requests. Both reach a stored row from upstream catalogs as
    well as the admin edge (``json.loads`` accepts the bare ``NaN``/``Infinity``
    literals and overflows ``1e999`` to ``inf``).

    This is the rationale for every guard that calls it; the call sites say what
    they do with the answer, not why the answer matters.
    """
    return math.isfinite(rate) and rate >= 0.0


def coerce_rate(value: object) -> float | None:
    """Coerce a value from outside the node to a usable rate, or ``None``.

    The one coercion, shared by every reader of a rate the node did not compute
    itself: an upstream catalog, the LiteLLM cost map, the exchange feed and the
    admin write edge. Each of them was parsing for itself, and they disagreed —
    which is how a boolean became a price on some paths and not others.

    A boolean is rejected outright: it is a change of shape, not a rate, and
    Python would make ``True`` a finite, positive ``1.0`` that passes every
    numeric guard downstream — a dollar per token. A numeric string is accepted,
    because feeds report prices as strings. An oversized integer raises
    ``OverflowError`` rather than ``ValueError``, so that is caught too.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        rate = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return rate if is_usable_rate(rate) else None


def real_request_fee_msats(model_obj: object) -> float:
    """Return a model's real per-request fee in msats, or ``0.0`` when unpriced.

    ``_update_model_sats_pricing`` fills ``sats_pricing.request`` with
    ``min_request_msat`` whenever ``pricing.request <= 0`` for catalog display.
    Only treat ``sats_pricing.request`` as a billable fee when the underlying
    USD ``pricing.request`` is strictly positive.
    """
    if model_obj is None:
        return 0.0
    usd_pricing = getattr(model_obj, "pricing", None)
    sats_pricing = getattr(model_obj, "sats_pricing", None)
    if usd_pricing is None or sats_pricing is None:
        return 0.0
    usd_request = getattr(usd_pricing, "request", 0.0)
    sats_request = getattr(sats_pricing, "request", 0.0)
    if (
        isinstance(usd_request, (int, float))
        and not isinstance(usd_request, bool)
        and is_usable_rate(float(usd_request))
        and usd_request > 0.0
        and isinstance(sats_request, (int, float))
        and not isinstance(sats_request, bool)
        and is_usable_rate(float(sats_request))
        and sats_request > 0.0
    ):
        return float(sats_request) * 1000.0
    return 0.0
