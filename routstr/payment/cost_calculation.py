import math
from collections.abc import Mapping
from decimal import ROUND_HALF_EVEN, Decimal
from typing import TYPE_CHECKING, Any

from pydantic.v1 import BaseModel, Field

from ..core import get_logger
from ..core.settings import settings
from .price import sats_usd_price
from .pricing_tiers import (
    pricing_tiers_from_litellm_entry,
    resolve_sats_pricing_tiers,
    select_pricing_tier,
)
from .rates import coerce_rate, is_usable_rate
from .usage import (
    UsageFieldPresence,
    normalize_usage,
    parse_token_count,
    usage_field_presence,
)
from .usage_multipliers import (
    TokenRateMultipliers,
    response_pricing_dimensions,
    service_tier_multipliers,
    usage_multiplier,
)

if TYPE_CHECKING:
    from .models import Model

__all__ = [
    "CostData",
    "CostDataError",
    "CostMetadata",
    "MaxCostData",
    "calculate_cost",
    "calculate_flat_cost",
    "cost_field",
    "flat_request_pricing_active",
    "parse_token_count",
]

logger = get_logger(__name__)


class CostData(BaseModel):
    base_msats: int
    input_msats: int
    output_msats: int
    total_msats: int
    total_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_msats: int = 0
    cache_creation_msats: int = 0
    # Settlement-only metadata must not expand the client cost contract.
    pricing_source: str = Field(default="missing", exclude=True)
    input_source: str = Field(default="missing", exclude=True)
    output_source: str = Field(default="missing", exclude=True)
    cache_read_source: str = Field(default="missing", exclude=True)
    cache_creation_source: str = Field(default="missing", exclude=True)
    # Actual debit after finalization; None means settlement has not run yet.
    charged_msats: int | None = None
    upstream_usd: float = Field(default=0.0, exclude=True)


class MaxCostData(CostData):
    pass


class CostDataError(BaseModel):
    message: str
    code: str


CostMetadata = CostData | MaxCostData | dict[str, Any]


def cost_field(
    cost_data: CostMetadata, field: str, default: int | float = 0
) -> int | float:
    if isinstance(cost_data, dict):
        value = cost_data.get(field, default)
    else:
        value = getattr(cost_data, field, default)
    return value if isinstance(value, (int, float)) else default


def _empty_cost(
    cls: type[CostData] = CostData,
    usage_presence: UsageFieldPresence | None = None,
) -> CostData:
    """Build an all-zero cost object — a full refund for an empty response.

    Shared by the two paths that must not bill: an upstream response with no
    usage data at all, and one that reports a USD cost but carries zero tokens
    in every bucket.
    """
    presence = usage_presence if usage_presence is not None else UsageFieldPresence()
    return cls(
        base_msats=0,
        input_msats=0,
        output_msats=0,
        total_msats=0,
        total_usd=0.0,
        input_tokens=0,
        output_tokens=0,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
        cache_read_msats=0,
        cache_creation_msats=0,
        **presence.sources_dict(),
    )


def unpriced_cost(
    response_data: dict, usage_presence: UsageFieldPresence | None = None
) -> CostData:
    raw_usage = response_data.get("usage")
    presence = usage_presence
    if presence is None or (
        isinstance(raw_usage, dict) and raw_usage.get("estimated") is True
    ):
        presence = usage_field_presence(raw_usage)
    cost = _empty_cost(MaxCostData, presence)
    usage = normalize_usage(raw_usage)
    if usage is not None:
        cost.input_tokens = usage.input_tokens
        cost.output_tokens = usage.output_tokens
        cost.cache_read_input_tokens = usage.cache_read_tokens
        cost.cache_creation_input_tokens = usage.cache_write_tokens
    return cost


def calculate_flat_cost(units: int, sats_per_unit: float) -> CostData:
    """Price a request billed per produced unit instead of per token.

    Image generation is the case this exists for: no usage object, so the
    token path would release the reservation and serve the request free.
    """
    if units <= 0 or not is_usable_rate(sats_per_unit) or sats_per_unit <= 0:
        return _empty_cost()

    total_sats = units * sats_per_unit
    total_msats = math.ceil(total_sats * 1000)
    try:
        total_usd = total_sats * sats_usd_price()
    except Exception:
        total_usd = 0.0
    return CostData(
        base_msats=total_msats,
        input_msats=0,
        output_msats=total_msats,
        total_msats=total_msats,
        total_usd=total_usd,
    )


async def calculate_cost(
    response_data: dict,
    max_cost: int,
    model_obj: "Model | None" = None,
    provider_fee: float | None = None,
    usage_presence: UsageFieldPresence | None = None,
) -> CostData | MaxCostData | CostDataError:
    """Calculate the cost of an API request based on token usage.

    Args:
        response_data: Response data containing usage information
        max_cost: Maximum cost in millisats
        model_obj: The model that actually served the request. When given,
            its pricing is billed directly; without it, pricing is re-derived
            from the response's model string via the alias map, which resolves
            to the best-ranked candidate — not necessarily the serving one.
        provider_fee: The serving provider's fee multiplier, applied on the
            USD-cost path and the litellm pricing fallback (configured model
            pricing already carries the fee baked in). Without it, the fee is
            re-derived from the response's model string, which yields the
            best-ranked provider's fee.
        usage_presence: Raw presence retained when a stream rebuilt its usage.

    Returns:
        Cost data or error information

    The response's usage object is normalized with the default union parser;
    this function holds no vendor-dialect knowledge of its own.
    """
    logger.debug(
        "Starting cost calculation",
        extra={
            "max_cost_msats": max_cost,
            "has_usage_data": "usage" in response_data,
            "response_model": response_data.get("model", "unknown"),
        },
    )

    raw_usage = response_data.get("usage")
    presence = (
        usage_presence
        if usage_presence is not None
        else usage_field_presence(raw_usage)
    )
    usage = normalize_usage(raw_usage)

    if isinstance(raw_usage, dict) and raw_usage.get("estimated") is True:
        presence = usage_field_presence(raw_usage)

    if usage is None:
        logger.warning(
            "No usage data or local estimate in response — releasing the "
            "reservation without charging it as usage. Dashboard will show "
            "this request as `(0+0)` tokens. Most common cause: upstream "
            "stream did not include a final usage chunk (OpenAI-compat "
            "backends require `stream_options.include_usage=true`).",
            extra={
                "max_cost_msats": max_cost,
                "model": response_data.get("model", "unknown"),
                "response_keys": sorted(response_data.keys())
                if isinstance(response_data, dict)
                else None,
            },
        )
        return _empty_cost(MaxCostData, presence)

    usage_data = response_data.get("usage") or {}
    if not isinstance(usage_data, dict):
        usage_data = {}

    input_tokens = usage.input_tokens
    output_tokens = usage.output_tokens
    cache_read_tokens = usage.cache_read_tokens
    cache_creation_tokens = usage.cache_write_tokens
    total_prompt_tokens = input_tokens + cache_read_tokens + cache_creation_tokens

    usd_cost = _resolve_usd_cost(usage_data, response_data)
    if flat_request_pricing_active():
        return _calculate_flat_request_cost(
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_creation_tokens,
            usd_cost,
            presence,
            max_cost,
        )

    # Try USD cost first
    if usd_cost > 0:
        truly_empty = (
            input_tokens == 0
            and output_tokens == 0
            and cache_read_tokens == 0
            and cache_creation_tokens == 0
        )
        if truly_empty:
            logger.warning(
                "Upstream reported a USD cost but the response carries no "
                "tokens at all (input, output, cache-read and cache-creation "
                "are all zero) — refunding in full rather than billing the "
                "USD-derived cost for an empty response.",
                extra={
                    "model": response_data.get("model", "unknown"),
                    "usd_cost": usd_cost,
                    "usage_keys": sorted(usage_data.keys())
                    if isinstance(usage_data, dict)
                    else None,
                },
            )
            return _empty_cost(usage_presence=presence)
        if input_tokens == 0 and output_tokens == 0:
            logger.warning(
                "Upstream reported a USD cost but no token counts — "
                "billing the USD-derived cost while the dashboard will "
                "show this request as `(0+0)` tokens. Check that the "
                "upstream actually emits `usage.input_tokens` and "
                "`usage.output_tokens` (OpenAI-compat streams require "
                "`stream_options.include_usage=true`).",
                extra={
                    "model": response_data.get("model", "unknown"),
                    "usd_cost": usd_cost,
                    "usage_keys": sorted(usage_data.keys())
                    if isinstance(usage_data, dict)
                    else None,
                },
            )
        try:
            cost_details = usage_data.get("cost_details", {})
            if not isinstance(cost_details, dict):
                cost_details = {}
            # Coerce each spelling before choosing between them: `inf` and `NaN`
            # are truthy, so a malformed first field would otherwise win the
            # fallback and the usable figure beside it would never be read.
            input_usd = _coerce_usd(cost_details.get("input_cost")) or _coerce_usd(
                cost_details.get("upstream_inference_prompt_cost")
            )
            output_usd = _coerce_usd(cost_details.get("output_cost")) or _coerce_usd(
                cost_details.get("upstream_inference_completions_cost")
            )
            cache_pricing_rates: tuple[float, float, float, float] | None = None
            if cache_read_tokens > 0 or cache_creation_tokens > 0:
                try:
                    reported_rates = _get_pricing_rates(
                        response_data,
                        model_obj,
                        provider_fee,
                        prompt_tokens=total_prompt_tokens,
                    )
                    if reported_rates is not None:
                        cache_pricing_rates = reported_rates[:4]
                except ValueError:
                    logger.warning(
                        "Cache pricing unavailable for USD cost breakdown; "
                        "leaving cache cost components unknown",
                        extra={"model": response_data.get("model", "unknown")},
                    )
                if cache_pricing_rates is None and settings.fixed_pricing:
                    fixed_input_rate = (
                        float(settings.fixed_per_1k_input_tokens) * 1000.0
                    )
                    cache_pricing_rates = (
                        fixed_input_rate,
                        float(settings.fixed_per_1k_output_tokens) * 1000.0,
                        fixed_input_rate,
                        fixed_input_rate,
                    )
            return _calculate_from_usd_cost(
                usd_cost,
                input_usd,
                output_usd,
                input_tokens,
                cache_read_tokens,
                cache_creation_tokens,
                output_tokens,
                response_data,
                provider_fee,
                cache_pricing_rates,
                presence,
            )
        except Exception as e:
            logger.warning(
                "Error calculating cost from usage data",
                extra={
                    "error": str(e),
                    "usd_cost": usd_cost,
                    "model": response_data.get("model", "unknown"),
                },
            )

    # Fall back to token-based pricing
    dimensions = {
        **response_pricing_dimensions(response_data),
        **usage.pricing_dimensions,
    }
    try:
        pricing_rates = _get_pricing_rates(
            response_data,
            model_obj,
            provider_fee,
            dimensions,
            prompt_tokens=total_prompt_tokens,
        )
    except ValueError as e:
        return CostDataError(message=str(e), code="pricing_error")

    if pricing_rates is None:
        input_rate = float(settings.fixed_per_1k_input_tokens) * 1000.0
        output_rate = float(settings.fixed_per_1k_output_tokens) * 1000.0
        cache_read_rate = input_rate
        cache_creation_rate = input_rate
        pricing_source = "fixed"
    else:
        (
            input_rate,
            output_rate,
            cache_read_rate,
            cache_creation_rate,
            pricing_source,
        ) = pricing_rates

    # Truthiness is not the question: `NaN` and a negative rate are both truthy
    # and sailed past this gate into the token math, while a rate of zero is a
    # price — free — and reading it as a missing one charged the whole
    # reservation for a request the model serves for nothing.
    rates = (input_rate, output_rate, cache_read_rate, cache_creation_rate)
    if not all(is_usable_rate(rate) for rate in rates):
        logger.warning(
            "No usable token pricing — releasing the reservation instead of "
            "treating its ceiling as the charge. Token counts %s in the "
            "upstream response but cannot be converted to money; the request "
            "will appear in dashboards with raw counts and a zero charge.",
            "are present" if (input_tokens > 0 or output_tokens > 0) else "are zero",
            extra={
                "base_cost_msats": max_cost,
                "model": response_data.get("model", "unknown"),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "input_rate": input_rate,
                "output_rate": output_rate,
            },
        )
        return MaxCostData(
            base_msats=0,
            input_msats=0,
            output_msats=0,
            total_msats=0,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read_tokens,
            cache_creation_input_tokens=cache_creation_tokens,
            cache_read_msats=0,
            cache_creation_msats=0,
            **presence.sources_dict(),
        )

    web_search_msats = Decimal(0)
    if pricing_rates is not None and model_obj and model_obj.sats_pricing:
        search_price_sats = Decimal(str(model_obj.sats_pricing.web_search))
        web_search_msats = usage.web_search_requests * search_price_sats * 1000

    return _calculate_from_tokens(
        input_tokens,
        output_tokens,
        cache_read_tokens,
        cache_creation_tokens,
        usage.cache_write_1h_tokens if pricing_rates is not None else 0,
        input_rate,
        output_rate,
        cache_read_rate,
        cache_creation_rate,
        response_data,
        web_search_msats,
        presence,
        pricing_source,
    )


# ============================================================================
# Helper Functions (ordered by call sequence in calculate_cost)
# ============================================================================


def flat_request_pricing_active() -> bool:
    """Whether fixed pricing bills a flat fee per request.

    Fixed pricing without a per-1k token override reserves
    ``fixed_cost_per_request`` and must settle at that same amount; with an
    override set, tokens are priced at the override rates instead.
    """
    return bool(
        settings.fixed_pricing
        and not (
            settings.fixed_per_1k_input_tokens or settings.fixed_per_1k_output_tokens
        )
    )


def _calculate_flat_request_cost(
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    upstream_usd: float,
    usage_presence: UsageFieldPresence,
    max_cost: int,
) -> CostData:
    """Charge the flat per-request fee, whatever the tokens or upstream cost.

    Token counts and the upstream-reported USD are kept for reporting only.
    A response with no tokens in any bucket is empty and refunded in full,
    matching the empty-response rule of the other pricing paths.
    """
    if (
        input_tokens == 0
        and output_tokens == 0
        and cache_read_tokens == 0
        and cache_creation_tokens == 0
    ):
        return _empty_cost(usage_presence=usage_presence)

    # The configured fee can change while an upstream response is in flight.
    total_msats = max(0, min(settings.fixed_cost_per_request * 1000, max_cost))
    try:
        total_usd = total_msats / 1000 * sats_usd_price()
    except Exception:
        total_usd = 0.0
    # As in ``calculate_flat_cost``, the fee is shown as output so a dashboard
    # rendering I / O / T still sees ``input + output == total``.
    return CostData(
        base_msats=total_msats,
        input_msats=0,
        output_msats=total_msats,
        total_msats=total_msats,
        total_usd=total_usd,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read_tokens,
        cache_creation_input_tokens=cache_creation_tokens,
        upstream_usd=upstream_usd,
        pricing_source="fixed_request",
        **usage_presence.sources_dict(),
    )


def _coerce_usd(value: object) -> float:
    """Coerce an upstream-reported USD figure to a usable amount, else ``0.0``.

    These values come straight off the upstream response, where ``json.loads``
    accepts the bare ``NaN``/``Infinity`` literals and overflows ``1e999`` to
    ``inf``. A non-finite figure is not a cost, and letting one through poisoned
    the proportional split in ``_calculate_from_usd_cost`` (``inf / inf`` is
    ``NaN``): the resulting exception was absorbed by the broad handler around
    the USD path, so a request whose *total* cost was perfectly valid fell
    through to token-estimated pricing and was billed a fraction of what the
    upstream charged.

    ``0.0`` means "no usable figure" to every caller, which is the same thing an
    absent field means, so the caller's existing ``> 0`` checks handle it.
    """
    # A cost figure is coerced exactly like a rate; only the way an unusable one
    # is reported differs. A negative is rejected here, where the previous
    # `max(0.0, …)` clamped it.
    amount = coerce_rate(value)
    return amount if amount is not None else 0.0


def _resolve_usd_cost(usage_data: dict, response_data: dict) -> float:
    """Resolve USD cost with clear priority order.

    Priority:

    1. ``cost_details.total_cost``
    2. ``cost_details.upstream_inference_cost`` (BYOK — see below)
    3. ``total_cost`` → ``cost`` (in both usage and response)

    **BYOK path (PPQ.AI):** when ``is_byok`` is true the ``usage.cost`` field
    is only a small (~5 %) routing fee, not the inference cost.  The real cost
    lives in ``cost_details.upstream_inference_cost`` and the provider's
    balance is debited by ``upstream_inference_cost + byok_fee``.  Billing just
    the fee under-charges by ~20×.
    """
    cost_details = usage_data.get("cost_details")
    if isinstance(cost_details, dict):
        cost = _coerce_usd(cost_details.get("total_cost"))
        if cost > 0:
            return cost

        # PPQ.AI BYOK: upstream_inference_cost is the real inference cost;
        # usage.cost is only a ~5 % BYOK routing fee.  Bill the sum — what PPQ
        # actually deducts from the balance.  For non-BYOK providers (e.g.
        # OpenRouter) usage.cost already equals upstream_inference_cost, so we
        # fall through to the normal ``cost`` lookup below.
        upstream_cost = _coerce_usd(cost_details.get("upstream_inference_cost"))
        if upstream_cost > 0 and usage_data.get("is_byok"):
            byok_fee = _coerce_usd(usage_data.get("cost"))
            return upstream_cost + byok_fee

    for source in [usage_data, response_data]:
        if not isinstance(source, dict):
            continue
        for field in ("total_cost", "cost"):
            value = source.get(field)
            if isinstance(value, dict):
                value = value.get("total_usd")
            cost = _coerce_usd(value)
            if cost > 0:
                return cost

    return 0.0


def _get_pricing_rates(
    response_data: dict,
    model_obj: "Model | None",
    provider_fee: float | None,
    pricing_dimensions: Mapping[str, str] | None = None,
    *,
    prompt_tokens: int | None = None,
) -> tuple[float, float, float, float, str] | None:
    """Get configured rates, falling back to LiteLLM's model cost map.

    The served ``model_obj`` (when the caller has it) is billed directly;
    otherwise the response's model string is resolved through the alias map,
    which yields the best-ranked candidate rather than the serving one.

    ``pricing_dimensions`` (what the response reported it ran as, e.g. fast
    mode) scale every token rate by the model's usage multipliers. Callers
    pricing an upstream-reported cost leave it out: that cost already
    includes them.

    When ``prompt_tokens`` is provided (total ``input + cache_read +
    cache_write``), selects the matching inclusive long-context pricing tier.

    Returns rates and their source (configured or LiteLLM).
    ``None`` means configured fixed pricing should be used by the caller.
    """
    if settings.fixed_pricing and (
        settings.fixed_per_1k_input_tokens or settings.fixed_per_1k_output_tokens
    ):
        return None

    from ..proxy import get_model_instance
    from .models import Pricing, litellm_cost_entry

    response_model = response_data.get("model", "")
    if model_obj is None:
        logger.warning(
            "Settling without routed model identity — re-deriving pricing "
            "from the response's model string via the alias map",
            extra={"response_model": response_model},
        )
        model_obj = get_model_instance(response_model)

    if model_obj and model_obj.sats_pricing:
        try:
            active_tier = (
                select_pricing_tier(
                    resolve_sats_pricing_tiers(model_obj), prompt_tokens
                )
                if prompt_tokens is not None
                else None
            )
            mspp = float(
                active_tier.prompt
                if active_tier is not None
                else model_obj.sats_pricing.prompt
            )
            mspc = float(
                active_tier.completion
                if active_tier is not None
                else model_obj.sats_pricing.completion
            )
            raw_mscr = (
                active_tier.input_cache_read
                if (
                    active_tier is not None and active_tier.input_cache_read is not None
                )
                else model_obj.sats_pricing.input_cache_read
            )
            raw_mscw = (
                active_tier.input_cache_write
                if (
                    active_tier is not None
                    and active_tier.input_cache_write is not None
                )
                else model_obj.sats_pricing.input_cache_write
            )
            mscr = float(raw_mscr) if raw_mscr is not None else 0.0
            mscw = float(raw_mscw) if raw_mscw is not None else 0.0

            mspp_1k = mspp * 1_000_000.0
            mspc_1k = mspc * 1_000_000.0
            mscr_1k = mscr * 1_000_000.0 if mscr > 0 else mspp_1k
            mscw_1k = mscw * 1_000_000.0 if mscw > 0 else mspp_1k
            source = "configured"
        except Exception as e:
            logger.error("Invalid pricing data", extra={"error": str(e)})
            raise ValueError("Invalid pricing data") from e
    else:
        pricing_model = (
            model_obj.forwarded_model_id if model_obj else None
        ) or response_model
        pricing = litellm_cost_entry(pricing_model)
        if pricing is None:
            logger.error(
                "Model pricing not found in configured models or LiteLLM",
                extra={
                    "response_model": response_model,
                    "pricing_model": pricing_model,
                },
            )
            raise ValueError(f"Pricing not found for model: {response_model}")

        input_usd = _coerce_usd(pricing.get("input_cost_per_token"))
        output_usd = _coerce_usd(pricing.get("output_cost_per_token"))
        if input_usd <= 0 or output_usd <= 0:
            raise ValueError(f"Incomplete LiteLLM pricing for model: {pricing_model}")

        cache_read_usd = _coerce_usd(pricing.get("cache_read_input_token_cost"))
        cache_write_usd = _coerce_usd(pricing.get("cache_creation_input_token_cost"))

        if prompt_tokens is not None:
            litellm_tiers = pricing_tiers_from_litellm_entry(
                pricing,
                Pricing(
                    prompt=input_usd,
                    completion=output_usd,
                    input_cache_read=cache_read_usd,
                    input_cache_write=cache_write_usd,
                ),
            )
            litellm_tier = select_pricing_tier(litellm_tiers, prompt_tokens)
            if litellm_tier is not None:
                input_usd = litellm_tier.prompt
                output_usd = litellm_tier.completion
                if litellm_tier.input_cache_read is not None:
                    cache_read_usd = litellm_tier.input_cache_read
                if litellm_tier.input_cache_write is not None:
                    cache_write_usd = litellm_tier.input_cache_write

        if provider_fee is None:
            provider_fee = _resolve_provider_fee(response_model)
        usd_per_sat = sats_usd_price()
        mspp_1k = input_usd * provider_fee * 1_000_000.0 / usd_per_sat
        mspc_1k = output_usd * provider_fee * 1_000_000.0 / usd_per_sat
        mscr_1k = (
            cache_read_usd * provider_fee * 1_000_000.0 / usd_per_sat
            if cache_read_usd > 0
            else mspp_1k
        )
        mscw_1k = (
            cache_write_usd * provider_fee * 1_000_000.0 / usd_per_sat
            if cache_write_usd > 0
            else mspp_1k
        )
        source = "litellm"

    dimensions = dict(pricing_dimensions or {})
    service_tier = dimensions.pop("service_tier", None)
    usage_multipliers = model_obj.usage_multipliers if model_obj else None
    multiplier = usage_multiplier(usage_multipliers, dimensions, response_model)
    tier_multipliers = TokenRateMultipliers.uniform(1.0)
    if service_tier is not None:
        # ``forwarded_model_id`` is the public alias; upstreams are sent ``id``.
        tier_multipliers = service_tier_multipliers(
            usage_multipliers,
            service_tier,
            model_obj.id if model_obj else response_model,
            model_obj.litellm_cost_key if model_obj else None,
        )
    mspp_1k, mspc_1k, mscr_1k, mscw_1k = (
        rate * multiplier * tier_multiplier
        for rate, tier_multiplier in zip(
            (mspp_1k, mspc_1k, mscr_1k, mscw_1k), tier_multipliers
        )
    )

    logger.info(
        "Applied model-specific pricing",
        extra={
            "model": response_model,
            "pricing_source": source,
            "usage_multiplier": multiplier,
            "service_tier_multipliers": tier_multipliers,
            "input_price_msats_per_1k": mspp_1k,
            "output_price_msats_per_1k": mspc_1k,
            "cache_read_price_msats_per_1k": mscr_1k,
            "cache_write_price_msats_per_1k": mscw_1k,
        },
    )
    return mspp_1k, mspc_1k, mscr_1k, mscw_1k, source


def _resolve_provider_fee(model_id: str) -> float:
    """Resolve the provider fee multiplier for the given model id.

    Falls back to 1.0 (no markup) when the provider cannot be resolved so
    the USD cost path never silently double-applies or omits the fee.
    """
    from ..proxy import get_provider_for_model

    if not model_id:
        return 1.0
    providers = get_provider_for_model(model_id)
    if not providers:
        return 1.0
    return float(providers[0].provider_fee)


def _calculate_from_usd_cost(
    usd_cost: float,
    input_usd: float,
    output_usd: float,
    input_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    output_tokens: int,
    response_data: dict,
    provider_fee: float | None,
    pricing_rates: tuple[float, float, float, float] | None = None,
    usage_presence: UsageFieldPresence | None = None,
) -> CostData:
    """Calculate cost from USD figures, deriving input/output split from tokens."""
    if provider_fee is None:
        provider_fee = _resolve_provider_fee(response_data.get("model", ""))
    reported_usd = usd_cost
    usd_cost = usd_cost * provider_fee
    input_usd = input_usd * provider_fee
    output_usd = output_usd * provider_fee
    sats_per_usd = 1.0 / sats_usd_price()
    cost_in_sats = usd_cost * sats_per_usd
    raw_cost_msats = cost_in_sats * 1000
    cost_in_msats = math.ceil(raw_cost_msats)
    raw_input_msats = 0.0

    if input_usd > 0 or output_usd > 0:
        # The total is the authoritative billed amount. Allocating that integer
        # total proportionally avoids losing sub-millisatoshi remainders when
        # input and output components are each truncated independently.
        component_usd = input_usd + output_usd
        # Match the token-priced path: truncate the visible output component
        # and assign the authoritative total's rounding remainder to input.
        output_msats = math.floor(cost_in_msats * output_usd / component_usd)
        input_msats = cost_in_msats - output_msats
        raw_input_msats = raw_cost_msats * input_usd / component_usd
    else:
        effective_input_tokens = (
            input_tokens + cache_read_tokens + cache_creation_tokens
        )
        total_tokens = effective_input_tokens + output_tokens
        input_msats = (
            int(cost_in_msats * effective_input_tokens / total_tokens)
            if total_tokens > 0
            else 0
        )
        output_msats = cost_in_msats - input_msats
        raw_input_msats = (
            raw_cost_msats * effective_input_tokens / total_tokens
            if total_tokens > 0
            else 0.0
        )

    # Preserve the same cache-rate ratios as the token-priced path while the
    # upstream USD total remains authoritative. Cache values are informational
    # subcomponents of the inclusive input cost.
    cache_read_msats = 0
    cache_creation_msats = 0
    if pricing_rates is not None:
        input_rate, _, cache_read_rate, cache_creation_rate = pricing_rates
        regular_weight = input_tokens * input_rate
        cache_read_weight = cache_read_tokens * cache_read_rate
        cache_creation_weight = cache_creation_tokens * cache_creation_rate
        total_input_weight = regular_weight + cache_read_weight + cache_creation_weight
        if total_input_weight > 0:
            cache_read_msats = int(
                round(
                    raw_input_msats * cache_read_weight / total_input_weight,
                    3,
                )
            )
            cache_creation_msats = int(
                round(
                    raw_input_msats * cache_creation_weight / total_input_weight,
                    3,
                )
            )

    logger.info(
        "Using cost from usage data/details",
        extra={
            "usd_cost": usd_cost,
            "cost_in_sats": cost_in_sats,
            "cost_in_msats": cost_in_msats,
            "cache_read_msats": cache_read_msats,
            "cache_creation_msats": cache_creation_msats,
            "model": response_data.get("model", "unknown"),
        },
    )

    presence = usage_presence if usage_presence is not None else UsageFieldPresence()
    return CostData(
        base_msats=0,
        input_msats=input_msats,
        output_msats=output_msats,
        total_msats=cost_in_msats,
        total_usd=usd_cost,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read_tokens,
        cache_creation_input_tokens=cache_creation_tokens,
        cache_read_msats=cache_read_msats,
        cache_creation_msats=cache_creation_msats,
        upstream_usd=reported_usd,
        pricing_source="reported_usd",
        **presence.sources_dict(),
    )


def _msats_per_token(rate_per_1k: float) -> Decimal:
    return Decimal(str(rate_per_1k)) / 1000


def _round_token_msats(msats: Decimal) -> Decimal:
    return msats.quantize(Decimal("0.001"), rounding=ROUND_HALF_EVEN)


def _calculate_from_tokens(
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    cache_write_1h_tokens: int,
    input_rate: float,
    output_rate: float,
    cache_read_rate: float,
    cache_creation_rate: float,
    response_data: dict,
    web_search_msats: Decimal | float,
    usage_presence: UsageFieldPresence | None = None,
    pricing_source: str = "missing",
) -> CostData:
    """Calculate cost from token counts using pricing rates."""
    # Keep the rounded components in decimal through the ceiling: even a tiny
    # float error above a whole msat would add an extra msat to the bill.
    input_msats_per_token = _msats_per_token(input_rate)
    calc_input_msats = _round_token_msats(input_tokens * input_msats_per_token)
    calc_output_msats = _round_token_msats(
        output_tokens * _msats_per_token(output_rate)
    )
    calc_cache_read_msats = _round_token_msats(
        cache_read_tokens * _msats_per_token(cache_read_rate)
    )
    calc_cache_write_msats = _round_token_msats(
        (cache_creation_tokens - cache_write_1h_tokens)
        * _msats_per_token(cache_creation_rate)
        + cache_write_1h_tokens * input_msats_per_token * 2
    )
    token_based_cost = math.ceil(
        calc_input_msats
        + calc_output_msats
        + calc_cache_read_msats
        + calc_cache_write_msats
        + Decimal(str(web_search_msats))
    )
    total_usd = (token_based_cost / 1000.0) * sats_usd_price()

    logger.info(
        "Calculated token-based cost",
        extra={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_input_tokens": cache_read_tokens,
            "cache_creation_input_tokens": cache_creation_tokens,
            "input_cost_msats": float(calc_input_msats),
            "output_cost_msats": float(calc_output_msats),
            "cache_read_cost_msats": float(calc_cache_read_msats),
            "cache_creation_cost_msats": float(calc_cache_write_msats),
            "total_cost_msats": token_based_cost,
            "total_usd": total_usd,
            "model": response_data.get("model", "unknown"),
        },
    )

    # Fold the cache-read/write cost into the visible ``input_msats`` so a
    # dashboard that renders I / O / T sees ``input + output == total``
    # exactly. This mirrors ``_fold_cache_into_input_tokens`` (which rolls the
    # cache token counts into the visible prompt total). The standalone
    # ``cache_read_msats`` / ``cache_creation_msats`` fields stay populated for
    # clients that want the breakdown; nothing sums the components to derive
    # ``total_msats`` (it is computed independently above), so this is
    # display-only and does not change what is billed.
    visible_output_msats = int(calc_output_msats)
    visible_input_msats = token_based_cost - visible_output_msats

    presence = usage_presence if usage_presence is not None else UsageFieldPresence()
    return CostData(
        base_msats=0,
        input_msats=visible_input_msats,
        output_msats=visible_output_msats,
        total_msats=token_based_cost,
        total_usd=total_usd,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read_tokens,
        cache_creation_input_tokens=cache_creation_tokens,
        cache_read_msats=int(calc_cache_read_msats),
        cache_creation_msats=int(calc_cache_write_msats),
        pricing_source=pricing_source,
        **presence.sources_dict(),
    )
