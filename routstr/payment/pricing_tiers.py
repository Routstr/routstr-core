"""Whole-request long-context pricing tiers for direct native upstreams.

Several direct native providers (Anthropic, Gemini, OpenAI, Azure, xAI) switch
the entire request — prompt, completion, and cache tokens — onto a higher rate
table once total prompt tokens (``input + cache_read + cache_write``) exceed a
model-specific threshold (e.g. 100k, 128k, 200k, or 272k tokens).

Tiers are stored in USD per token on ``Model.pricing_tiers`` (scaled by the
provider fee alongside ``Model.pricing``) and in sats per token on
``Model.sats_pricing_tiers`` (updated on every exchange-rate refresh alongside
``Model.sats_pricing``). Models without tiered pricing leave both fields unset
and omit them from serialized catalog responses.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic.v1 import BaseModel

from .price import sats_usd_price
from .rates import coerce_rate, is_usable_rate

if TYPE_CHECKING:
    from .models import Model, Pricing

# Direct native upstream provider types whose responses settle from local token
# rates rather than an upstream-reported USD total.
DIRECT_TIERED_PROVIDERS: frozenset[str] = frozenset(
    {"anthropic", "gemini", "openai", "azure", "x-ai"}
)

_LITELLM_TIER_KEY_RE = re.compile(
    r"^(input_cost_per_token|output_cost_per_token|"
    r"cache_read_input_token_cost|cache_creation_input_token_cost)"
    r"_above_(\d+)k_tokens$"
)

# Snapshot suffixes: OpenAI ``-YYYY-MM-DD``, Anthropic ``-YYYYMMDD``.
_DATED_SUFFIX_RE = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")
# xAI snapshots use ``-MMDD`` (e.g. ``grok-4-0709``).
_XAI_DATED_SUFFIX_RE = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8}|\d{4})$")


class PricingTier(BaseModel):
    """Whole-request token pricing tier selected by total prompt tokens.

    ``up_to_tokens`` is an inclusive upper bound on total prompt tokens
    (``input + cache_read + cache_write``); ``None`` marks the unbounded top
    tier. Rates are in USD per token on ``Model.pricing_tiers`` and in sats per
    token on ``Model.sats_pricing_tiers``.
    """

    up_to_tokens: int | None = None
    prompt: float
    completion: float
    input_cache_read: float | None = None
    input_cache_write: float | None = None

    class Config:
        extra = "ignore"


@dataclass(frozen=True)
class _TierMultiplierRule:
    """Published long-context step-up relative to a model's base token rates."""

    threshold_tokens: int
    prompt_multiplier: float
    completion_multiplier: float
    cache_read_multiplier: float | None = None
    cache_write_multiplier: float | None = None


_ANTHROPIC_SONNET_4_200K = _TierMultiplierRule(
    threshold_tokens=200_000,
    prompt_multiplier=2.0,
    completion_multiplier=1.5,
    cache_read_multiplier=2.0,
    cache_write_multiplier=2.0,
)

_ANTHROPIC_HAIKU_5_5_100K = _TierMultiplierRule(
    threshold_tokens=100_000,
    prompt_multiplier=5.0,
    completion_multiplier=5.0,
    cache_read_multiplier=5.0,
    cache_write_multiplier=5.0,
)

_GEMINI_PRO_200K = _TierMultiplierRule(
    threshold_tokens=200_000,
    prompt_multiplier=2.0,
    completion_multiplier=1.5,
    cache_read_multiplier=2.0,
)

_OPENAI_272K = _TierMultiplierRule(
    threshold_tokens=272_000,
    prompt_multiplier=2.0,
    completion_multiplier=1.5,
    cache_read_multiplier=2.0,
    cache_write_multiplier=2.0,
)

_XAI_128K = _TierMultiplierRule(
    threshold_tokens=128_000,
    prompt_multiplier=2.0,
    completion_multiplier=2.0,
    cache_read_multiplier=1.0,
)

_XAI_200K = _TierMultiplierRule(
    threshold_tokens=200_000,
    prompt_multiplier=2.0,
    completion_multiplier=2.0,
    cache_read_multiplier=2.0,
)

_ANTHROPIC_200K_EXACT: frozenset[str] = frozenset(
    {
        "claude-sonnet-4",
        "claude-sonnet-4-20250514",
        "claude-sonnet-4.5",
        "claude-sonnet-4-5",
        "claude-sonnet-4-5-20250929",
    }
)

_OPENAI_272K_BASES: frozenset[str] = frozenset(
    {
        "gpt-5.4",
        "gpt-5.4-pro",
        "gpt-5.5",
        "gpt-5.5-pro",
    }
)

_XAI_128K_EXACT: frozenset[str] = frozenset(
    {
        "grok-4",
        "grok-4-0709",
        "grok-4-fast",
        "grok-4-fast-reasoning",
        "grok-4-fast-non-reasoning",
        "grok-4.1-fast",
        "grok-4-1-fast",
        "grok-4.1-fast-reasoning",
        "grok-4.1-fast-non-reasoning",
        "grok-4-1-fast-reasoning",
        "grok-4-1-fast-non-reasoning",
    }
)

_XAI_200K_PREFIXES: tuple[str, ...] = (
    "grok-4.20",
    "grok-4-20",
    "grok-4.3",
    "grok-4-3",
    "grok-4.5",
    "grok-4-5",
    "grok-4.6",
    "grok-4-6",
    "grok-4.7",
    "grok-4-7",
    "grok-build-0-1",
)


def allows_pricing_tiers_backfill(provider_type: str | None) -> bool:
    """True when ``provider_type`` is a direct native upstream using tiered pricing."""
    return provider_type in DIRECT_TIERED_PROVIDERS


def _tier_sort_key(tier: PricingTier) -> tuple[bool, int]:
    return (tier.up_to_tokens is None, tier.up_to_tokens or 0)


def select_pricing_tier(
    tiers: Sequence[PricingTier] | None,
    prompt_tokens: int,
) -> PricingTier | None:
    """Return the first tier whose inclusive ``up_to_tokens`` covers ``prompt_tokens``.

    Tiers are ordered by ascending finite ``up_to_tokens`` with unbounded
    (``None``) tiers last. When all tiers carry finite limits and
    ``prompt_tokens`` exceeds them all, falls back to the highest tier.
    Returns ``None`` when ``tiers`` is empty or ``None``.
    """
    if not tiers:
        return None

    ordered = sorted(tiers, key=_tier_sort_key)
    for tier in ordered:
        if tier.up_to_tokens is None or prompt_tokens <= tier.up_to_tokens:
            return tier
    return ordered[-1]


def scale_pricing_tiers(
    tiers: Sequence[PricingTier] | None,
    *,
    multiplier: float = 1.0,
    divisor: float = 1.0,
) -> list[PricingTier] | None:
    """Return ``tiers`` with every rate set to ``rate * multiplier / divisor``.

    Callers pass ``multiplier=provider_fee`` to apply the fee and
    ``divisor=sats_to_usd`` to convert USD to sats, mirroring the operations
    applied to base ``Pricing`` so tier and base rates stay bit-identical.
    """
    if not tiers:
        return None

    def scale(rate: float) -> float:
        return float(rate) * multiplier / divisor

    return [
        PricingTier(
            up_to_tokens=tier.up_to_tokens,
            prompt=scale(tier.prompt),
            completion=scale(tier.completion),
            input_cache_read=(
                scale(tier.input_cache_read)
                if tier.input_cache_read is not None
                else None
            ),
            input_cache_write=(
                scale(tier.input_cache_write)
                if tier.input_cache_write is not None
                else None
            ),
        )
        for tier in tiers
    ]


def rebase_pricing_tiers(
    tiers: Sequence[PricingTier] | None,
    listed: "Pricing",
    served: "Pricing",
) -> list[PricingTier] | None:
    """The provider's ``tiers`` for a model sold at ``served`` base rates.

    An operator's override row replaces a model's base price. Its long prompts
    step up from that price by the factor the provider's step up from
    ``listed``, its own base price, as for the direct native upstreams.
    ``tiers`` and ``listed`` must carry the same provider fee, if any.
    """
    if not tiers:
        return None

    def rate(tier_rate: float, listed_rate: float, served_rate: float) -> float:
        if listed_rate <= 0:  # nothing to scale by
            return max(tier_rate, served_rate)
        return served_rate * (tier_rate / listed_rate)

    def cache_rate(
        tier_rate: float | None, listed_rate: float, served_rate: float
    ) -> float | None:
        # An unset cache rate means the input rate, in a tier as in the base.
        if tier_rate is None or served_rate <= 0:
            return None
        return rate(tier_rate, listed_rate, served_rate)

    return [
        PricingTier(
            up_to_tokens=tier.up_to_tokens,
            prompt=rate(tier.prompt, listed.prompt, served.prompt),
            completion=rate(tier.completion, listed.completion, served.completion),
            input_cache_read=cache_rate(
                tier.input_cache_read, listed.input_cache_read, served.input_cache_read
            ),
            input_cache_write=cache_rate(
                tier.input_cache_write,
                listed.input_cache_write,
                served.input_cache_write,
            ),
        )
        for tier in tiers
    ]


def resolve_sats_pricing_tiers(model_obj: "Model | None") -> list[PricingTier] | None:
    """Return sats-denominated pricing tiers for ``model_obj``, if any.

    Prefers the precomputed ``sats_pricing_tiers`` maintained by
    ``_update_model_sats_pricing``. When a caller constructed a ``Model`` with
    USD ``pricing_tiers`` directly without running the sats refresh, falls back
    to converting ``pricing_tiers`` with the current exchange rate.
    """
    if model_obj is None:
        return None
    # Callers may pass duck-typed model objects (e.g. ``Mock``) whose missing
    # attributes are truthy non-sequences; only real tier lists count.
    sats_tiers = getattr(model_obj, "sats_pricing_tiers", None)
    if isinstance(sats_tiers, (list, tuple)) and sats_tiers:
        return list(sats_tiers)
    usd_tiers = getattr(model_obj, "pricing_tiers", None)
    if not isinstance(usd_tiers, (list, tuple)) or not usd_tiers:
        return None
    try:
        usd_per_sat = sats_usd_price()
        if not is_usable_rate(usd_per_sat) or usd_per_sat <= 0:
            return None
        return scale_pricing_tiers(usd_tiers, divisor=usd_per_sat)
    except Exception:
        return None


def _scale_above_rate(
    base_rate: float,
    litellm_base: float | None,
    litellm_above: float | None,
) -> float | None:
    """Resolve a tier's rate from a litellm entry relative to ``base_rate``.

    When ``base_rate`` matches litellm's base rate, returns ``litellm_above``
    directly to avoid float drift. When the live catalog's base rate has
    diverged from bundled litellm data, scales ``base_rate`` by litellm's
    tier ratio so an upper tier never drops below the live base rate.
    """
    if litellm_above is None:
        return None
    if (
        litellm_base is not None
        and litellm_base > 0
        and base_rate > 0
        and not math.isclose(base_rate, litellm_base, rel_tol=1e-6, abs_tol=1e-12)
    ):
        return base_rate * (litellm_above / litellm_base)
    return litellm_above


def pricing_tiers_from_litellm_entry(
    info: Mapping[str, object],
    base_pricing: "Pricing",
) -> list[PricingTier] | None:
    """Extract long-context ``PricingTier`` entries from a litellm cost dict."""
    by_threshold: dict[int, dict[str, float]] = {}
    for key, raw_value in info.items():
        if not isinstance(key, str):
            continue
        match = _LITELLM_TIER_KEY_RE.match(key)
        if not match:
            continue
        rate = coerce_rate(raw_value)
        if rate is None:
            continue
        field_name, threshold_k = match.group(1), int(match.group(2))
        if threshold_k <= 0:
            continue
        by_threshold.setdefault(threshold_k * 1000, {})[field_name] = rate

    if not by_threshold:
        return None

    litellm_in = coerce_rate(info.get("input_cost_per_token"))
    litellm_out = coerce_rate(info.get("output_cost_per_token"))
    litellm_cr = coerce_rate(info.get("cache_read_input_token_cost"))
    litellm_cw = coerce_rate(info.get("cache_creation_input_token_cost"))

    base_cr = (
        base_pricing.input_cache_read if base_pricing.input_cache_read > 0 else None
    )
    base_cw = (
        base_pricing.input_cache_write if base_pricing.input_cache_write > 0 else None
    )

    thresholds = sorted(by_threshold)
    tiers: list[PricingTier] = [
        PricingTier(
            up_to_tokens=thresholds[0],
            prompt=base_pricing.prompt,
            completion=base_pricing.completion,
            input_cache_read=base_cr,
            input_cache_write=base_cw,
        )
    ]

    prev_prompt = base_pricing.prompt
    prev_completion = base_pricing.completion
    has_step = False

    for index, threshold in enumerate(thresholds):
        entry = by_threshold[threshold]
        next_limit = thresholds[index + 1] if index + 1 < len(thresholds) else None

        prompt_rate = _scale_above_rate(
            base_pricing.prompt, litellm_in, entry.get("input_cost_per_token")
        )
        completion_rate = _scale_above_rate(
            base_pricing.completion, litellm_out, entry.get("output_cost_per_token")
        )
        cr_rate = _scale_above_rate(
            base_pricing.input_cache_read,
            litellm_cr,
            entry.get("cache_read_input_token_cost"),
        )
        cw_rate = _scale_above_rate(
            base_pricing.input_cache_write,
            litellm_cw,
            entry.get("cache_creation_input_token_cost"),
        )

        resolved_prompt = prompt_rate if prompt_rate is not None else prev_prompt
        resolved_completion = (
            completion_rate if completion_rate is not None else prev_completion
        )
        if (
            not math.isclose(resolved_prompt, base_pricing.prompt)
            or not math.isclose(resolved_completion, base_pricing.completion)
            or (
                cr_rate is not None
                and base_cr is not None
                and not math.isclose(cr_rate, base_cr)
            )
            or (
                cw_rate is not None
                and base_cw is not None
                and not math.isclose(cw_rate, base_cw)
            )
        ):
            has_step = True

        tiers.append(
            PricingTier(
                up_to_tokens=next_limit,
                prompt=resolved_prompt,
                completion=resolved_completion,
                input_cache_read=cr_rate,
                input_cache_write=cw_rate,
            )
        )
        prev_prompt = resolved_prompt
        prev_completion = resolved_completion

    return tiers if has_step else None


def _litellm_candidates_for_provider(
    model_id: str,
    provider_type: str | None,
) -> list[str]:
    """Candidate keys in ``litellm.model_cost`` for ``model_id`` and ``provider_type``."""
    bare = model_id.rsplit("/", 1)[-1]
    bare_hyphen = bare.replace(".", "-")
    bare_dot = re.sub(r"(\d)-(\d)", r"\1.\2", bare)

    prefixes: tuple[str, ...] = ()
    if provider_type == "anthropic":
        prefixes = ("anthropic/",)
    elif provider_type == "gemini":
        prefixes = ("gemini/",)
    elif provider_type == "openai":
        prefixes = ("openai/",)
    elif provider_type == "azure":
        prefixes = ("azure/", "openai/")
    elif provider_type == "x-ai":
        prefixes = ("xai/",)

    raw_candidates: list[str] = [model_id, bare]
    for prefix in prefixes:
        raw_candidates.append(f"{prefix}{bare}")
    if bare_hyphen != bare:
        raw_candidates.append(bare_hyphen)
        for prefix in prefixes:
            raw_candidates.append(f"{prefix}{bare_hyphen}")
    if bare_dot != bare:
        raw_candidates.append(bare_dot)
        for prefix in prefixes:
            raw_candidates.append(f"{prefix}{bare_dot}")

    deduped: list[str] = []
    seen: set[str] = set()
    for candidate in raw_candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            deduped.append(candidate)
    return deduped


def _lookup_litellm_entry(
    model_id: str,
    provider_type: str | None,
) -> dict | None:
    import litellm

    candidates = _litellm_candidates_for_provider(model_id, provider_type)
    for key in candidates:
        info = litellm.model_cost.get(key)
        if isinstance(info, dict):
            return info

    lowered = {c.lower() for c in candidates}
    for key, info in litellm.model_cost.items():
        if isinstance(key, str) and key.lower() in lowered and isinstance(info, dict):
            return info
    return None


def _direct_schedule_rule(
    model_id: str,
    provider_type: str | None,
) -> _TierMultiplierRule | None:
    """Published direct-provider schedule when litellm lacks tier keys.

    Dated snapshot ids (e.g. ``claude-sonnet-4-5-20260101``) resolve to the
    schedule of their undated base model.
    """
    bare = model_id.rsplit("/", 1)[-1].lower()
    dated_suffix_re = (
        _XAI_DATED_SUFFIX_RE if provider_type == "x-ai" else _DATED_SUFFIX_RE
    )
    names = (bare, dated_suffix_re.sub("", bare))

    if provider_type == "anthropic":
        if any(name in _ANTHROPIC_200K_EXACT for name in names):
            return _ANTHROPIC_SONNET_4_200K
        if any(name in {"claude-haiku-5.5", "claude-haiku-5-5"} for name in names):
            return _ANTHROPIC_HAIKU_5_5_100K
        return None

    if provider_type == "gemini":
        if any(
            name == "gemini-2.5-pro"
            or name.startswith("gemini-2.5-pro-preview")
            or name == "gemini-pro-latest"
            or name.startswith("gemini-3-pro")
            or name.startswith("gemini-3.1-pro")
            for name in names
        ):
            return _GEMINI_PRO_200K
        return None

    if provider_type in {"openai", "azure"}:
        if any(name in _OPENAI_272K_BASES for name in names):
            return _OPENAI_272K
        return None

    if provider_type == "x-ai":
        if any(name in _XAI_128K_EXACT for name in names):
            return _XAI_128K
        if any(
            name == prefix or name.startswith(f"{prefix}-")
            for name in names
            for prefix in _XAI_200K_PREFIXES
        ):
            return _XAI_200K
        return None

    return None


def _tiers_from_rule(
    rule: _TierMultiplierRule,
    base_pricing: "Pricing",
) -> list[PricingTier]:
    base_cr = (
        base_pricing.input_cache_read if base_pricing.input_cache_read > 0 else None
    )
    base_cw = (
        base_pricing.input_cache_write if base_pricing.input_cache_write > 0 else None
    )
    upper_cr = (
        base_cr * rule.cache_read_multiplier
        if (base_cr is not None and rule.cache_read_multiplier is not None)
        else None
    )
    upper_cw = (
        base_cw * rule.cache_write_multiplier
        if (base_cw is not None and rule.cache_write_multiplier is not None)
        else None
    )
    return [
        PricingTier(
            up_to_tokens=rule.threshold_tokens,
            prompt=base_pricing.prompt,
            completion=base_pricing.completion,
            input_cache_read=base_cr,
            input_cache_write=base_cw,
        ),
        PricingTier(
            up_to_tokens=None,
            prompt=base_pricing.prompt * rule.prompt_multiplier,
            completion=base_pricing.completion * rule.completion_multiplier,
            input_cache_read=upper_cr,
            input_cache_write=upper_cw,
        ),
    ]


def backfill_pricing_tiers(
    model_id: str,
    pricing: "Pricing",
    *,
    provider_type: str | None = None,
) -> list[PricingTier] | None:
    """Resolve USD long-context pricing tiers for a direct native model.

    Published direct-provider schedules take precedence over bundled litellm
    entries so stale litellm thresholds cannot under-price known models; models
    not listed in a direct schedule fall back to litellm's
    ``*_above_<N>k_tokens`` cost entries. Returns ``None`` for untiered models
    or non-direct providers.
    """
    if not allows_pricing_tiers_backfill(provider_type):
        return None

    rule = _direct_schedule_rule(model_id, provider_type)
    if rule is not None:
        return _tiers_from_rule(rule, pricing)

    info = _lookup_litellm_entry(model_id, provider_type)
    if info is not None:
        tiers = pricing_tiers_from_litellm_entry(info, pricing)
        if tiers:
            return tiers

    return None
