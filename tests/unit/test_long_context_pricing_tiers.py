"""Tests for whole-request long-context pricing tiers on direct native upstreams."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock, patch

import pytest

from routstr.core.db import ModelRow
from routstr.core.settings import settings
from routstr.payment.cost_calculation import (
    CostData,
    MaxCostData,
    calculate_cost,
)
from routstr.payment.helpers import (
    calculate_discounted_max_cost,
    estimate_prompt_tokens,
    get_max_cost_for_model,
)
from routstr.payment.models import (
    Architecture,
    Model,
    Pricing,
    PricingTier,
    TopProvider,
    _row_to_model,
    _update_model_sats_pricing,
)
from routstr.payment.pricing_tiers import (
    backfill_pricing_tiers,
    pricing_tiers_from_litellm_entry,
    resolve_sats_pricing_tiers,
    select_pricing_tier,
)
from routstr.upstream.anthropic import AnthropicUpstreamProvider
from routstr.upstream.azure import AzureUpstreamProvider
from routstr.upstream.gemini import GeminiUpstreamProvider
from routstr.upstream.openai import OpenAIUpstreamProvider
from routstr.upstream.openrouter import OpenRouterUpstreamProvider
from routstr.upstream.xai import XAIUpstreamProvider

# Pin exchange rate at $0.0001/sat ($100k/BTC -> 1 sat = 1e-4 USD) for exact math.
SATS_TO_USD = 1.0e-4


@pytest.fixture(autouse=True)
def _pin_settings_and_price(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(settings, "tolerance_percentage", 0)
    monkeypatch.setattr(settings, "min_request_msat", 1)
    with (
        patch(
            "routstr.payment.cost_calculation.sats_usd_price", return_value=SATS_TO_USD
        ),
        patch("routstr.payment.models.sats_usd_price", return_value=SATS_TO_USD),
        patch("routstr.payment.pricing_tiers.sats_usd_price", return_value=SATS_TO_USD),
    ):
        yield


def _architecture() -> Architecture:
    return Architecture(
        modality="text->text",
        input_modalities=["text"],
        output_modalities=["text"],
        tokenizer="unknown",
        instruct_type=None,
    )


def _make_tiered_model(
    *,
    model_id: str = "claude-sonnet-4.5",
    context_length: int = 1_000_000,
    max_completion_tokens: int = 64_000,
    base_pricing: Pricing | None = None,
    tiers: list[PricingTier] | None = None,
    provider_fee: float = 1.0,
) -> Model:
    pricing = base_pricing or Pricing(
        prompt=3.0e-6,
        completion=15.0e-6,
        input_cache_read=0.3e-6,
        input_cache_write=3.75e-6,
    )
    if tiers is None:
        tiers = [
            PricingTier(
                up_to_tokens=200_000,
                prompt=3.0e-6,
                completion=15.0e-6,
                input_cache_read=0.3e-6,
                input_cache_write=3.75e-6,
            ),
            PricingTier(
                up_to_tokens=None,
                prompt=6.0e-6,
                completion=22.5e-6,
                input_cache_read=0.6e-6,
                input_cache_write=7.5e-6,
            ),
        ]
    model = Model(
        id=model_id,
        name=model_id,
        created=0,
        description="tiered test model",
        context_length=context_length,
        architecture=_architecture(),
        pricing=pricing,
        pricing_tiers=tiers,
        top_provider=TopProvider(
            context_length=context_length,
            max_completion_tokens=max_completion_tokens,
        ),
    )
    upstream = AnthropicUpstreamProvider(api_key="test", provider_fee=provider_fee)
    model = upstream._apply_provider_fee_to_model(model)
    return _update_model_sats_pricing(model, SATS_TO_USD)


# ============================================================================
# 1. Tier Selection & Exact Boundary Tests
# ============================================================================


def test_select_pricing_tier_exact_boundaries() -> None:
    """``up_to_tokens`` is inclusive: 200_000 stays on base, 200_001 steps up."""
    base = PricingTier(up_to_tokens=200_000, prompt=3.0e-6, completion=15.0e-6)
    upper = PricingTier(up_to_tokens=None, prompt=6.0e-6, completion=22.5e-6)

    assert select_pricing_tier([base, upper], 0) == base
    assert select_pricing_tier([base, upper], 200_000) == base
    assert select_pricing_tier([base, upper], 200_001) == upper
    # Unsorted tier lists must resolve identically.
    assert select_pricing_tier([upper, base], 200_000) == base
    assert select_pricing_tier([upper, base], 200_001) == upper
    # Empty / None fall back to None.
    assert select_pricing_tier(None, 250_000) is None
    assert select_pricing_tier([], 250_000) is None


def test_select_pricing_tier_all_finite_falls_back_to_highest() -> None:
    t1 = PricingTier(up_to_tokens=128_000, prompt=1.0e-6, completion=2.0e-6)
    t2 = PricingTier(up_to_tokens=200_000, prompt=2.0e-6, completion=4.0e-6)
    assert select_pricing_tier([t1, t2], 500_000) == t2


@pytest.mark.asyncio
async def test_settlement_exact_boundary_200k_vs_200k_plus_1() -> None:
    """200_000 prompt tokens bills at base rates; 200_001 bills entire request at >200k."""
    model = _make_tiered_model()

    at_boundary = await calculate_cost(
        {
            "model": "claude-sonnet-4.5",
            "usage": {"input_tokens": 200_000, "output_tokens": 1_000},
        },
        max_cost=10_000_000,
        model_obj=model,
    )
    above_boundary = await calculate_cost(
        {
            "model": "claude-sonnet-4.5",
            "usage": {"input_tokens": 200_001, "output_tokens": 1_000},
        },
        max_cost=10_000_000,
        model_obj=model,
    )

    assert isinstance(at_boundary, CostData)
    assert isinstance(above_boundary, CostData)

    # At 200_000: input = 200_000 * $3/M = $0.60, output = 1_000 * $15/M = $0.015 -> $0.615
    # At $1e-4/sat: $0.615 = 6_150 sats = 6_150_000 msats
    assert at_boundary.total_msats == 6_150_000
    assert at_boundary.output_msats == 150_000

    # At 200_001: WHOLE request switches to $6/M input and $22.50/M output!
    # input = 200_001 * $6/M = $1.200006 -> 12_000_060 msats
    # output = 1_000 * $22.50/M = $0.0225 -> 225_000 msats
    # total = 12_225_060 msats
    assert above_boundary.total_msats == 12_225_060
    assert above_boundary.output_msats == 225_000


@pytest.mark.asyncio
async def test_settlement_128k_and_272k_boundaries() -> None:
    """128k (xAI Grok-4) and 272k (OpenAI GPT-5.4) whole-request boundaries."""
    grok = XAIUpstreamProvider(
        api_key="test", provider_fee=1.0
    )._apply_provider_fee_to_model(
        Model(
            id="grok-4",
            name="grok-4",
            created=0,
            description="",
            context_length=256_000,
            architecture=_architecture(),
            pricing=Pricing(
                prompt=3.0e-6, completion=15.0e-6, input_cache_read=0.75e-6
            ),
        )
    )
    grok = _update_model_sats_pricing(grok, SATS_TO_USD)

    grok_at = await calculate_cost(
        {
            "model": "grok-4",
            "usage": {"prompt_tokens": 128_000, "completion_tokens": 1_000},
        },
        max_cost=50_000_000,
        model_obj=grok,
    )
    grok_above = await calculate_cost(
        {
            "model": "grok-4",
            "usage": {"prompt_tokens": 128_001, "completion_tokens": 1_000},
        },
        max_cost=50_000_000,
        model_obj=grok,
    )
    assert isinstance(grok_at, CostData) and isinstance(grok_above, CostData)
    # 128k: $0.384 + $0.015 = $0.399 -> 3_990_000 msats
    assert grok_at.total_msats == 3_990_000
    # 128k+1: 128_001 * $6/M + 1_000 * $30/M = $0.768006 + $0.030 = $0.798006 -> 7_980_060 msats
    assert grok_above.total_msats == 7_980_060

    gpt54 = OpenAIUpstreamProvider(
        api_key="test", provider_fee=1.0
    )._apply_provider_fee_to_model(
        Model(
            id="gpt-5.4",
            name="gpt-5.4",
            created=0,
            description="",
            context_length=1_050_000,
            architecture=_architecture(),
            pricing=Pricing(
                prompt=2.5e-6, completion=15.0e-6, input_cache_read=0.25e-6
            ),
        )
    )
    gpt54 = _update_model_sats_pricing(gpt54, SATS_TO_USD)

    gpt_at = await calculate_cost(
        {
            "model": "gpt-5.4",
            "usage": {"prompt_tokens": 272_000, "completion_tokens": 1_000},
        },
        max_cost=50_000_000,
        model_obj=gpt54,
    )
    gpt_above = await calculate_cost(
        {
            "model": "gpt-5.4",
            "usage": {"prompt_tokens": 272_001, "completion_tokens": 1_000},
        },
        max_cost=50_000_000,
        model_obj=gpt54,
    )
    assert isinstance(gpt_at, CostData) and isinstance(gpt_above, CostData)
    # 272k: 272_000 * $2.5/M ($0.68) + 1_000 * $15/M ($0.015) = $0.695 -> 6_950_000 msats
    assert gpt_at.total_msats == 6_950_000
    # 272k+1: 272_001 * $5/M ($1.360005) + 1_000 * $22.5/M ($0.0225) = $1.382505 -> 13_825_050 msats
    assert gpt_above.total_msats == 13_825_050


# ============================================================================
# 2. Cache + Fresh Prompt Token Sum Tests
# ============================================================================


@pytest.mark.asyncio
async def test_anthropic_cache_plus_fresh_sum_triggers_long_context_tier() -> None:
    """Anthropic additive usage sums input + cache_read + cache_write for tiering."""
    model = _make_tiered_model()

    # 1_000 + 150_000 + 49_000 = 200_000 -> base tier
    at_limit = await calculate_cost(
        {
            "model": "claude-sonnet-4.5",
            "usage": {
                "input_tokens": 1_000,
                "cache_read_input_tokens": 150_000,
                "cache_creation_input_tokens": 49_000,
                "output_tokens": 1_000,
            },
        },
        max_cost=50_000_000,
        model_obj=model,
    )
    # 1_000 + 150_000 + 50_000 = 201_000 -> >200k tier (even though input_tokens=1_000!)
    over_limit = await calculate_cost(
        {
            "model": "claude-sonnet-4.5",
            "usage": {
                "input_tokens": 1_000,
                "cache_read_input_tokens": 150_000,
                "cache_creation_input_tokens": 50_000,
                "output_tokens": 1_000,
            },
        },
        max_cost=50_000_000,
        model_obj=model,
    )

    assert isinstance(at_limit, CostData) and isinstance(over_limit, CostData)

    # Base tier:
    # input: 1_000 * $3/M = $0.003 (30_000 msats)
    # cache_read: 150_000 * $0.30/M = $0.045 (450_000 msats)
    # cache_write: 49_000 * $3.75/M = $0.18375 (1_837_500 msats)
    # output: 1_000 * $15/M = $0.015 (150_000 msats)
    assert at_limit.cache_read_msats == 450_000
    assert at_limit.cache_creation_msats == 1_837_500
    assert at_limit.output_msats == 150_000
    assert at_limit.total_msats == 2_467_500

    # >200k tier:
    # input: 1_000 * $6/M = $0.006 (60_000 msats)
    # cache_read: 150_000 * $0.60/M = $0.090 (900_000 msats)
    # cache_write: 50_000 * $7.50/M = $0.375 (3_750_000 msats)
    # output: 1_000 * $22.50/M = $0.0225 (225_000 msats)
    assert over_limit.cache_read_msats == 900_000
    assert over_limit.cache_creation_msats == 3_750_000
    assert over_limit.output_msats == 225_000
    assert over_limit.total_msats == 4_935_000


@pytest.mark.asyncio
async def test_openai_inclusive_cached_tokens_counted_in_total_prompt_for_tier() -> (
    None
):
    """OpenAI prompt_tokens includes cached_tokens; normalized input + cache_read restores total."""
    gemini = GeminiUpstreamProvider(
        api_key="test", provider_fee=1.0
    )._apply_provider_fee_to_model(
        Model(
            id="google/gemini-2.5-pro",
            name="Gemini 2.5 Pro",
            created=0,
            description="",
            context_length=1_000_000,
            architecture=_architecture(),
            pricing=Pricing(
                prompt=1.25e-6, completion=10.0e-6, input_cache_read=0.125e-6
            ),
        )
    )
    gemini = _update_model_sats_pricing(gemini, SATS_TO_USD)

    # prompt_tokens=210_000 with 200_000 cached -> normalized input=10_000, cache_read=200_000
    # Total prompt = 210_000 > 200_000 -> >200k tier ($2.50/M input, $0.25/M cache read, $15/M output)
    cost = await calculate_cost(
        {
            "model": "gemini-2.5-pro",
            "usage": {
                "prompt_tokens": 210_000,
                "completion_tokens": 2_000,
                "prompt_tokens_details": {"cached_tokens": 200_000},
            },
        },
        max_cost=50_000_000,
        model_obj=gemini,
    )
    assert isinstance(cost, CostData)
    # input: 10_000 * $2.50/M = $0.025 (250_000 msats)
    # cache_read: 200_000 * $0.25/M = $0.050 (500_000 msats)
    # output: 2_000 * $15/M = $0.030 (300_000 msats)
    assert cost.cache_read_msats == 500_000
    assert cost.output_msats == 300_000
    assert cost.total_msats == 1_050_000


# ============================================================================
# 3. Reservation Tests (helpers.py)
# ============================================================================


@pytest.mark.asyncio
async def test_reservation_selects_tier_for_short_vs_long_prompt() -> None:
    """Short prompts reserve at base tier; >200k prompts reserve prompt & completion at >200k tier."""
    model = _make_tiered_model(context_length=1_000_000, max_completion_tokens=64_000)
    envelope = await get_max_cost_for_model(model.id, session=None, model_obj=model)  # type: ignore[arg-type]

    short_body = {
        "model": model.id,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1_000,
    }
    long_body = {
        "model": model.id,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1_000,
    }

    with patch(
        "routstr.payment.helpers._estimate_request_prompt_and_image_tokens",
        return_value=(200_000, 0),
    ):
        at_200k = await calculate_discounted_max_cost(
            envelope, short_body, model_obj=model, path="v1/chat/completions"
        )

    with patch(
        "routstr.payment.helpers._estimate_request_prompt_and_image_tokens",
        return_value=(200_001, 0),
    ):
        above_200k = await calculate_discounted_max_cost(
            envelope, long_body, model_obj=model, path="v1/chat/completions"
        )

    # 200_000 * $3/M + 1_000 * $15/M = $0.615 -> 6_150_000 msats
    assert at_200k == 6_150_000
    # 200_001 * $6/M + 1_000 * $22.50/M = $1.222506 -> 12_225_060 msats
    assert above_200k == 12_225_060


@pytest.mark.asyncio
async def test_reservation_steps_up_uncapped_completion_and_near_limit_prompt() -> None:
    """Uncapped completion and large prompts > base envelope step up above base ceiling."""
    model = _make_tiered_model(context_length=1_000_000, max_completion_tokens=64_000)
    envelope = await get_max_cost_for_model(model.id, session=None, model_obj=model)  # type: ignore[arg-type]

    # Case A: 250k prompt, NO max_tokens -> completion must reserve at $22.50/M (not $15/M)
    uncapped_body = {"model": model.id, "messages": [{"role": "user", "content": "x"}]}
    with patch(
        "routstr.payment.helpers._estimate_request_prompt_and_image_tokens",
        return_value=(250_000, 0),
    ):
        uncapped_hold = await calculate_discounted_max_cost(
            envelope, uncapped_body, model_obj=model, path="v1/chat/completions"
        )
    # 250_000 * $6/M ($1.50) + 64_000 * $22.50/M ($1.44) = $2.94 -> 29_400_000 msats
    assert uncapped_hold == 29_400_000

    # Case B: 800k prompt (exceeds base max_prompt_cost = 936k * $3/M = $2.808 vs 800k * $6/M = $4.80)
    capped_large_body = {
        "model": model.id,
        "messages": [{"role": "user", "content": "x"}],
        "max_tokens": 64_000,
    }
    with patch(
        "routstr.payment.helpers._estimate_request_prompt_and_image_tokens",
        return_value=(800_000, 0),
    ):
        large_hold = await calculate_discounted_max_cost(
            envelope, capped_large_body, model_obj=model, path="v1/chat/completions"
        )
    # 800_000 * $6/M ($4.80) + 64_000 * $22.50/M ($1.44) = $6.24 -> 62_400_000 msats
    assert large_hold == 62_400_000

    # Case C: multi-choice (n=3) on >200k prompt uses >200k completion rate per choice
    multi_choice_body = {
        "model": model.id,
        "messages": [{"role": "user", "content": "x"}],
        "max_tokens": 1_000,
        "n": 3,
    }
    with patch(
        "routstr.payment.helpers._estimate_request_prompt_and_image_tokens",
        return_value=(250_000, 0),
    ):
        multi_hold = await calculate_discounted_max_cost(
            envelope, multi_choice_body, model_obj=model, path="v1/chat/completions"
        )
    # 250_000 * $6/M ($1.50) + 3 * 1_000 * $22.50/M ($0.0675) = $1.5675 -> 15_675_000 msats
    assert multi_hold == 15_675_000


# ============================================================================
# 4. None / Empty Fallback & Backward-Compatible Serialization Tests
# ============================================================================


@pytest.mark.asyncio
async def test_none_and_empty_pricing_tiers_fallback_and_dict_omission() -> None:
    """Models without pricing_tiers omit the fields from dict() and bill on base pricing."""
    empty_tiers: tuple[list[PricingTier] | None, ...] = (None, [])
    for tiers in empty_tiers:
        model = Model(
            id="plain-model",
            name="Plain",
            created=0,
            description="",
            context_length=1_000_000,
            architecture=_architecture(),
            pricing=Pricing(prompt=2.0e-6, completion=8.0e-6, input_cache_read=0.2e-6),
            pricing_tiers=tiers,
            top_provider=TopProvider(
                context_length=1_000_000, max_completion_tokens=16_000
            ),
        )
        model = _update_model_sats_pricing(model, SATS_TO_USD)

        serialized = model.dict()
        assert "pricing_tiers" not in serialized
        assert "sats_pricing_tiers" not in serialized

        cost = await calculate_cost(
            {
                "model": "plain-model",
                "usage": {"prompt_tokens": 300_000, "completion_tokens": 1_000},
            },
            max_cost=50_000_000,
            model_obj=model,
        )
        assert isinstance(cost, CostData)
        # 300_000 * $2/M + 1_000 * $8/M = $0.608 -> 6_080_000 msats
        assert cost.total_msats == 6_080_000


@pytest.mark.asyncio
async def test_tier_none_cache_rate_falls_back_to_base_cache_rate() -> None:
    """When a tier leaves input_cache_read=None, billing falls back to base cache rate."""
    model = _make_tiered_model(
        base_pricing=Pricing(
            prompt=3.0e-6, completion=15.0e-6, input_cache_read=0.75e-6
        ),
        tiers=[
            PricingTier(up_to_tokens=128_000, prompt=3.0e-6, completion=15.0e-6),
            PricingTier(up_to_tokens=None, prompt=6.0e-6, completion=30.0e-6),
        ],
    )
    cost = await calculate_cost(
        {
            "model": model.id,
            "usage": {
                "prompt_tokens": 200_000,
                "completion_tokens": 1_000,
                "prompt_tokens_details": {"cached_tokens": 100_000},
            },
        },
        max_cost=50_000_000,
        model_obj=model,
    )
    assert isinstance(cost, CostData)
    # 100_000 fresh * $6/M ($0.60) + 100_000 cached * base $0.75/M ($0.075) + 1_000 * $30/M ($0.030)
    assert cost.cache_read_msats == 750_000
    assert cost.output_msats == 300_000
    assert cost.total_msats == 7_050_000


@pytest.mark.asyncio
async def test_unusable_tier_rate_rejected_by_rate_guard() -> None:
    """A NaN or negative rate inside a selected tier must never bill."""
    model = Model(
        id="bad-tier",
        name="bad-tier",
        created=0,
        description="",
        context_length=1_000_000,
        architecture=_architecture(),
        pricing=Pricing(prompt=1.0e-6, completion=2.0e-6),
        sats_pricing=Pricing(prompt=0.01, completion=0.02),
        sats_pricing_tiers=[
            PricingTier(up_to_tokens=200_000, prompt=0.01, completion=0.02),
            PricingTier(up_to_tokens=None, prompt=float("nan"), completion=0.04),
        ],
    )
    cost = await calculate_cost(
        {
            "model": "bad-tier",
            "usage": {"prompt_tokens": 250_000, "completion_tokens": 100},
        },
        max_cost=999_999,
        model_obj=model,
    )
    assert isinstance(cost, MaxCostData)
    assert cost.total_msats == 0


# ============================================================================
# 5. Provider Fee, USD->Sats Conversion, Backfill & Round-Trip Tests
# ============================================================================


def test_provider_fee_and_sats_conversion_and_snapshot_roundtrip() -> None:
    """Direct upstreams backfill tiers, apply provider_fee, convert to sats, and round-trip JSON."""
    provider = OpenAIUpstreamProvider(api_key="test", provider_fee=1.05)
    raw = Model(
        id="gpt-5.4",
        name="GPT-5.4",
        created=0,
        description="",
        context_length=1_050_000,
        architecture=_architecture(),
        pricing=Pricing(prompt=2.5e-6, completion=15.0e-6, input_cache_read=0.25e-6),
    )
    with_fee = provider._apply_provider_fee_to_model(raw)
    assert with_fee.pricing_tiers is not None
    assert len(with_fee.pricing_tiers) == 2
    assert with_fee.pricing_tiers[0].up_to_tokens == 272_000
    assert with_fee.pricing_tiers[1].up_to_tokens is None
    assert math.isclose(with_fee.pricing_tiers[1].prompt, 5.0e-6 * 1.05)
    assert math.isclose(with_fee.pricing_tiers[1].completion, 22.5e-6 * 1.05)
    assert math.isclose(
        with_fee.pricing_tiers[1].input_cache_read or 0.0, 0.5e-6 * 1.05
    )

    with_sats = _update_model_sats_pricing(with_fee, SATS_TO_USD)
    assert with_sats.sats_pricing_tiers is not None
    assert math.isclose(
        with_sats.sats_pricing_tiers[1].prompt, (5.0e-6 * 1.05) / SATS_TO_USD
    )
    assert math.isclose(
        with_sats.sats_pricing_tiers[1].completion, (22.5e-6 * 1.05) / SATS_TO_USD
    )

    # Snapshot round-trip via model.dict() -> Model.parse_obj()
    reloaded = Model.parse_obj(with_sats.dict())
    assert reloaded.pricing_tiers == with_sats.pricing_tiers
    assert reloaded.sats_pricing_tiers == with_sats.sats_pricing_tiers
    assert reloaded.dict()["pricing_tiers"][1]["up_to_tokens"] is None


def test_backfill_covers_direct_providers_and_skips_aggregators_and_untiered() -> None:
    """Verify litellm + direct schedules for Anthropic/Gemini/OpenAI/Azure/xAI."""
    # Anthropic Sonnet 4.5 (direct schedule >200k)
    sonnet = backfill_pricing_tiers(
        "claude-sonnet-4.5",
        Pricing(
            prompt=3e-6,
            completion=15e-6,
            input_cache_read=0.3e-6,
            input_cache_write=3.75e-6,
        ),
        provider_type="anthropic",
    )
    assert sonnet is not None
    assert sonnet[0].up_to_tokens == 200_000
    assert math.isclose(sonnet[1].prompt, 6e-6)
    assert math.isclose(sonnet[1].completion, 22.5e-6)
    assert math.isclose(sonnet[1].input_cache_read or 0.0, 0.6e-6)
    assert math.isclose(sonnet[1].input_cache_write or 0.0, 7.5e-6)

    # Anthropic Haiku 5.5 (litellm >100k via dot->hyphen normalization)
    haiku55 = backfill_pricing_tiers(
        "claude-haiku-5.5",
        Pricing(
            prompt=0.1e-6,
            completion=0.5e-6,
            input_cache_read=0.01e-6,
            input_cache_write=0.125e-6,
        ),
        provider_type="anthropic",
    )
    assert haiku55 is not None
    assert haiku55[0].up_to_tokens == 100_000
    assert math.isclose(haiku55[1].prompt, 0.5e-6)

    # Anthropic Sonnet 4.6 has NO >200k surcharge
    assert (
        backfill_pricing_tiers(
            "claude-sonnet-4.6",
            Pricing(prompt=3e-6, completion=15e-6),
            provider_type="anthropic",
        )
        is None
    )

    # Gemini 2.5 Pro (litellm) and Gemini 3 Pro Preview (direct schedule)
    for model_id, base in (
        (
            "google/gemini-2.5-pro",
            Pricing(prompt=1.25e-6, completion=10e-6, input_cache_read=0.125e-6),
        ),
        (
            "google/gemini-3-pro-preview",
            Pricing(prompt=2e-6, completion=12e-6, input_cache_read=0.2e-6),
        ),
    ):
        tiers = backfill_pricing_tiers(model_id, base, provider_type="gemini")
        assert tiers is not None
        assert tiers[0].up_to_tokens == 200_000
        assert math.isclose(tiers[1].prompt, base.prompt * 2.0)
        assert math.isclose(tiers[1].completion, base.completion * 1.5)

    # OpenAI / Azure GPT-5.4 (>272k) vs GPT-5.4-mini (untiered)
    azure = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com",
        api_key="test",
        api_version="2024-02-15-preview",
        provider_fee=1.0,
    )
    azure_gpt = azure._apply_provider_fee_to_model(
        Model(
            id="openai/gpt-5.4",
            name="GPT-5.4",
            created=0,
            description="",
            context_length=1_050_000,
            architecture=_architecture(),
            pricing=Pricing(prompt=2.5e-6, completion=15e-6, input_cache_read=0.25e-6),
        )
    )
    assert azure_gpt.pricing_tiers is not None
    assert azure_gpt.pricing_tiers[0].up_to_tokens == 272_000

    assert (
        backfill_pricing_tiers(
            "gpt-5.4-mini",
            Pricing(prompt=0.75e-6, completion=4.5e-6),
            provider_type="openai",
        )
        is None
    )

    # xAI Grok-4 (>128k, flat cache read) and Grok-4.20 (>200k, proportional scaling on live base)
    grok4_fast = backfill_pricing_tiers(
        "x-ai/grok-4.1-fast",
        Pricing(prompt=0.2e-6, completion=0.5e-6, input_cache_read=0.05e-6),
        provider_type="x-ai",
    )
    assert grok4_fast is not None
    assert grok4_fast[0].up_to_tokens == 128_000
    assert math.isclose(grok4_fast[1].prompt, 0.4e-6)
    assert math.isclose(grok4_fast[1].completion, 1.0e-6)
    assert math.isclose(grok4_fast[1].input_cache_read or 0.0, 0.05e-6)

    grok420 = backfill_pricing_tiers(
        "grok-4.20-beta-0309-reasoning",
        Pricing(prompt=2.0e-6, completion=6.0e-6, input_cache_read=0.2e-6),
        provider_type="x-ai",
    )
    assert grok420 is not None
    assert grok420[0].up_to_tokens == 200_000
    assert math.isclose(grok420[1].prompt, 4.0e-6)
    assert math.isclose(grok420[1].completion, 12.0e-6)
    assert math.isclose(grok420[1].input_cache_read or 0.0, 0.4e-6)

    # Aggregator (OpenRouter) must not backfill direct-provider tiers
    or_provider = OpenRouterUpstreamProvider(api_key="test", provider_fee=1.01)
    or_model = or_provider._apply_provider_fee_to_model(
        Model(
            id="openai/gpt-5.4",
            name="GPT-5.4",
            created=0,
            description="",
            context_length=1_050_000,
            architecture=_architecture(),
            pricing=Pricing(prompt=2.5e-6, completion=15e-6),
        )
    )
    assert or_model.pricing_tiers is None


def test_row_to_model_populates_and_scales_pricing_tiers() -> None:
    """Stored ModelRow on a direct provider receives fee-adjusted pricing_tiers & sats tiers."""
    row = ModelRow(
        id="gemini-2.5-pro",
        name="Gemini 2.5 Pro",
        created=0,
        description="",
        context_length=1_000_000,
        architecture=json.dumps(_architecture().dict()),
        pricing=json.dumps({"prompt": 1.25e-6, "completion": 10.0e-6}),
        upstream_provider_id=1,
    )
    model = _row_to_model(
        row, apply_provider_fee=True, provider_fee=1.02, provider_type="gemini"
    )
    assert model.pricing_tiers is not None
    assert model.sats_pricing_tiers is not None
    assert model.pricing_tiers[0].up_to_tokens == 200_000
    assert math.isclose(model.pricing_tiers[1].prompt, 2.5e-6 * 1.02)
    assert math.isclose(
        model.sats_pricing_tiers[1].prompt, (2.5e-6 * 1.02) / SATS_TO_USD
    )


def test_pricing_tiers_from_litellm_entry_ignores_flex_and_batch_variants() -> None:
    """Only canonical ``*_above_<N>k_tokens`` keys produce tiers."""
    info: dict[str, Any] = {
        "input_cost_per_token": 2.5e-6,
        "output_cost_per_token": 15.0e-6,
        "input_cost_per_token_above_272k_tokens": 5.0e-6,
        "output_cost_per_token_above_272k_tokens": 22.5e-6,
        "input_cost_per_token_above_272k_tokens_flex": 2.5e-6,
        "input_cost_per_token_above_272k_tokens_batches": 2.5e-6,
    }
    tiers = pricing_tiers_from_litellm_entry(
        info, Pricing(prompt=2.5e-6, completion=15.0e-6)
    )
    assert tiers is not None
    assert len(tiers) == 2
    assert tiers[0].up_to_tokens == 272_000
    assert math.isclose(tiers[1].prompt, 5.0e-6)
    assert math.isclose(tiers[1].completion, 22.5e-6)


@pytest.mark.asyncio
async def test_litellm_fallback_settlement_honors_above_272k_tier() -> None:
    """When settling without a configured model_obj, litellm fallback still applies tiers."""
    with patch("routstr.proxy.get_model_instance", return_value=None):
        cost = await calculate_cost(
            {
                "model": "gpt-5.4",
                "usage": {"prompt_tokens": 300_000, "completion_tokens": 1_000},
            },
            max_cost=50_000_000,
            model_obj=None,
            provider_fee=1.0,
        )
    assert isinstance(cost, CostData)
    assert cost.pricing_source == "litellm"
    # 300_000 * $5/M ($1.50) + 1_000 * $22.50/M ($0.0225) = $1.5225 -> 15_225_000 msats
    assert cost.total_msats == 15_225_000


# ============================================================================
# 6. Reservation tier chosen on the reservation's prompt-token estimate
# ============================================================================


def _chat_body(model_id: str, content: str) -> dict:
    return {
        "model": model_id,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 1_000,
    }


def _ascii_body_with_estimate(model_id: str, target_estimate: int) -> dict:
    """ASCII chat body whose prompt estimate is exactly ``target_estimate``."""
    overhead_chars = sum(
        len(s)
        for s in (
            "model",
            model_id,
            "messages",
            "role",
            "user",
            "content",
            "max_tokens",
        )
    )
    body = _chat_body(model_id, "a" * (target_estimate * 3 - overhead_chars))
    assert estimate_prompt_tokens(body) == target_estimate
    return body


async def _reserve(model: Model, body: dict) -> int:
    envelope = await get_max_cost_for_model(model.id, session=None, model_obj=model)  # type: ignore[arg-type]
    return await calculate_discounted_max_cost(
        envelope, body, model_obj=model, path="v1/chat/completions"
    )


def _untiered_twin() -> Model:
    """Same base pricing as ``_make_tiered_model`` with no tiers to backfill."""
    model = _make_tiered_model(model_id="untiered-twin", tiers=[])
    assert model.sats_pricing_tiers is None
    return model


_ENGLISH_PARAGRAPH = (
    "The committee met on Tuesday to review the quarterly budget and agreed "
    "that the travel allowance should be reduced for the remainder of the "
    "year. Several members argued that remote meetings had worked well "
    "during the winter, while others pointed out that some partners still "
    "expected to see the team in person before signing a new contract. "
)

_PYTHON_SNIPPET = """
def settle(rows: list[dict[str, int]], *, limit: int = 10) -> dict[str, int]:
    totals: dict[str, int] = {}
    for row in rows[:limit]:
        key = f"{row['account']}:{row['currency']}"
        totals[key] = totals.get(key, 0) + int(row["amount_msats"])
    return {k: v for k, v in sorted(totals.items()) if v > 0}
"""


def _litellm_prompt_tokens(text: str) -> int:
    from litellm import token_counter

    return int(
        token_counter(model="gpt-4o", messages=[{"role": "user", "content": text}])
    )


def test_estimate_prompt_tokens_counts_ascii_per_three_and_other_chars_per_token() -> (
    None
):
    assert estimate_prompt_tokens({"a": "b" * 299}) == 100
    # One token per CJK/Cyrillic/Greek char, two per char outside the BMP.
    assert estimate_prompt_tokens({"": "漢字テスト"}) == 5
    assert estimate_prompt_tokens({"": "Привет"}) == 6
    assert estimate_prompt_tokens({"": "🙂🚀"}) == 4
    # ASCII chars are pooled across strings and keys before dividing.
    assert estimate_prompt_tokens({"ab": "c漢", "d": "ef"}) == 2 + 1
    assert estimate_prompt_tokens({"": "\ud800"}) == 1
    assert estimate_prompt_tokens({"prompt": [[1, 2], [3, 4, 5]]}) == 2 + 5


def test_estimate_prompt_tokens_covers_english_and_code_without_tripling_them() -> None:
    """ASCII text reserves above a cl100k count but well under its byte length."""
    for text in (_ENGLISH_PARAGRAPH * 200, _PYTHON_SNIPPET * 200):
        counted = _litellm_prompt_tokens(text)
        estimate = estimate_prompt_tokens({"": text})
        assert counted <= estimate <= 2 * counted < len(text) / 1.5


def test_estimate_prompt_tokens_counts_cjk_at_least_one_token_per_char() -> None:
    cjk = "長文脈価格設定" * 1_000
    assert estimate_prompt_tokens({"": cjk}) == len(cjk)


@pytest.mark.asyncio
async def test_reservation_estimate_at_threshold_reserves_at_base_rate() -> None:
    model = _make_tiered_model()
    for target_estimate in (199_999, 200_000):
        body = _ascii_body_with_estimate(model.id, target_estimate)
        reserved = await _reserve(model, body)
        # estimate * $3/M + 1_000 * $15/M
        assert reserved == target_estimate * 30 + 150_000
        assert reserved == await _reserve(_untiered_twin(), body)


@pytest.mark.asyncio
async def test_reservation_estimate_above_threshold_reserves_at_tier_rate() -> None:
    model = _make_tiered_model()
    body = _ascii_body_with_estimate(model.id, 200_001)

    reserved = await _reserve(model, body)
    settled = await calculate_cost(
        {
            "model": model.id,
            "usage": {"input_tokens": 200_001, "output_tokens": 1_000},
        },
        max_cost=reserved,
        model_obj=model,
    )
    assert isinstance(settled, CostData)

    # 200_001 * $6/M + 1_000 * $22.50/M = $1.2225060 -> 12_225_060 msats
    assert reserved == 12_225_060
    assert settled.total_msats == reserved
    assert reserved > await _reserve(_untiered_twin(), body)


@pytest.mark.asyncio
async def test_reservation_english_far_below_threshold_keeps_base_rate() -> None:
    """~250 KB of English is ~55k tokens: its estimate stays far from 200k."""
    model = _make_tiered_model()
    text = _ENGLISH_PARAGRAPH * 750
    assert len(text.encode()) > 250_000
    assert _litellm_prompt_tokens(text) < 65_000
    body = _chat_body(model.id, text)
    assert estimate_prompt_tokens(body) < 100_000

    assert await _reserve(model, body) == await _reserve(_untiered_twin(), body)


@pytest.mark.asyncio
async def test_reservation_cjk_prompt_below_threshold_covers_one_token_per_char() -> (
    None
):
    model = _make_tiered_model()
    body = _chat_body(model.id, "長文脈価格設定" * 10_000)
    estimate = estimate_prompt_tokens(body)
    assert 70_000 <= estimate < 200_000

    reserved = await _reserve(model, body)
    settled = await calculate_cost(
        {
            "model": model.id,
            "usage": {"input_tokens": 70_000, "output_tokens": 1_000},
        },
        max_cost=reserved,
        model_obj=model,
    )
    assert isinstance(settled, CostData)
    assert reserved == estimate * 30 + 150_000
    assert reserved >= settled.total_msats


@pytest.mark.asyncio
async def test_reservation_cjk_prompt_over_threshold_reserves_at_tier_rate() -> None:
    model = _make_tiered_model()
    body = _chat_body(model.id, "長文脈価格設定" * 30_000)
    estimate = estimate_prompt_tokens(body)
    assert estimate > 210_000

    reserved = await _reserve(model, body)
    # estimate * $6/M + 1_000 * $22.50/M, i.e. tier rates on both sides.
    assert reserved == estimate * 60 + 225_000
    assert reserved > await _reserve(_untiered_twin(), body)


@pytest.mark.asyncio
async def test_reservation_code_prompt_covers_its_cl100k_count() -> None:
    model = _make_tiered_model()
    text = _PYTHON_SNIPPET * 2_000
    body = _chat_body(model.id, text)

    reserved = await _reserve(model, body)
    settled = await calculate_cost(
        {
            "model": model.id,
            "usage": {
                "input_tokens": _litellm_prompt_tokens(text),
                "output_tokens": 1_000,
            },
        },
        max_cost=reserved,
        model_obj=model,
    )
    assert isinstance(settled, CostData)
    assert reserved >= settled.total_msats


def test_resolve_sats_pricing_tiers_ignores_non_sequence_attributes() -> None:
    """Duck-typed models (``Mock``) expose truthy non-list attributes."""
    assert resolve_sats_pricing_tiers(Mock()) is None


def test_dated_snapshots_inherit_direct_schedule_tiers() -> None:
    """New dated snapshots absent from litellm keep their base model's tiers."""
    base = Pricing(prompt=3e-6, completion=15e-6)
    for model_id, provider_type, threshold in (
        ("claude-sonnet-4-5-20260101", "anthropic", 200_000),
        ("gpt-5.5-2026-03-05", "openai", 272_000),
        ("gpt-5.4-pro-2026-03-05", "azure", 272_000),
        ("grok-4-1-fast-0101", "x-ai", 128_000),
        ("grok-4-fast-reasoning-20260101", "x-ai", 128_000),
    ):
        tiers = backfill_pricing_tiers(model_id, base, provider_type=provider_type)
        assert tiers is not None, model_id
        assert tiers[0].up_to_tokens == threshold, model_id
        assert tiers[1].prompt > base.prompt, model_id
