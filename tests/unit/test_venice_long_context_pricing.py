"""Venice's ``extended`` rates: a prompt past the threshold is billed whole at
them, one up to it exactly as before."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from routstr.algorithm import create_model_mappings
from routstr.core.db import ModelRow
from routstr.core.settings import settings
from routstr.payment.cost_calculation import CostData, calculate_cost
from routstr.payment.models import Model, _update_model_sats_pricing
from routstr.upstream.venice import VeniceUpstreamProvider

USD_PER_SAT = 1.0e-4

# As the public catalogue lists qwen-3-7-plus and grok-4-6 (no cache_write).
QWEN: dict[str, Any] = {
    "input": {"usd": 0.5, "diem": 0.5},
    "cache_input": {"usd": 0.05, "diem": 0.05},
    "cache_write": {"usd": 0.625, "diem": 0.625},
    "output": {"usd": 2, "diem": 2},
    "extended": {
        "context_token_threshold": 256000,
        "input": {"usd": 1.5, "diem": 1.5},
        "output": {"usd": 6, "diem": 6},
        "cache_input": {"usd": 0.15, "diem": 0.15},
        "cache_write": {"usd": 1.875, "diem": 1.875},
    },
}
GROK: dict[str, Any] = {
    "input": {"usd": 2.27, "diem": 2.27},
    "cache_input": {"usd": 0.57, "diem": 0.57},
    "output": {"usd": 6.8, "diem": 6.8},
    "extended": {
        "context_token_threshold": 200000,
        "input": {"usd": 4.53, "diem": 4.53},
        "output": {"usd": 13.6, "diem": 13.6},
        "cache_input": {"usd": 1.13, "diem": 1.13},
    },
}


@pytest.fixture(autouse=True)
def _prices(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(settings, "min_request_msat", 1)
    with patch(
        "routstr.payment.cost_calculation.sats_usd_price", return_value=USD_PER_SAT
    ):
        yield


def _parsed(pricing: dict[str, Any], model_type: str = "text") -> Model:
    model = VeniceUpstreamProvider("k")._parse_model(
        {
            "id": "m",
            "type": model_type,
            "model_spec": {"availableContextTokens": 1_000_000, "pricing": pricing},
        }
    )
    assert model is not None
    return model


def _served(pricing: dict[str, Any], fee: float = 1.0) -> Model:
    """The model as the node serves it: provider fee, then the sats refresh."""
    provider = VeniceUpstreamProvider("k", provider_fee=fee)
    model = provider._apply_provider_fee_to_model(_parsed(pricing))
    return _update_model_sats_pricing(model, USD_PER_SAT)


async def _cost(model: Model, prompt: int, completion: int, **details: int) -> int:
    cost = await calculate_cost(
        {
            "model": "m",
            "usage": {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "prompt_tokens_details": details,
            },
        },
        max_cost=1,
        model_obj=model,
    )
    assert isinstance(cost, CostData)
    return cost.total_msats


def test_the_extended_rates_are_the_unbounded_tier() -> None:
    model = _parsed(QWEN)
    assert model.pricing_tiers is not None
    low, high = model.pricing_tiers
    assert (low.up_to_tokens, high.up_to_tokens) == (256000, None)
    assert low.prompt == model.pricing.prompt == 0.5 / 1_000_000
    assert low.completion == model.pricing.completion
    assert low.input_cache_read == model.pricing.input_cache_read
    assert low.input_cache_write == model.pricing.input_cache_write
    assert (high.prompt, high.completion) == (1.5 / 1_000_000, 6 / 1_000_000)
    assert high.input_cache_read == 0.15 / 1_000_000
    assert high.input_cache_write == 1.875 / 1_000_000


@pytest.mark.parametrize(
    "prompt,completion,details,msats",
    [
        # 1 USD = 10_000 sats = 10_000_000 msats, so 1 USD/M is 10 msats a token.
        (256_000, 10, {}, 256_000 * 5 + 10 * 20),
        (256_001, 10, {}, 256_001 * 15 + 10 * 60),
        # Cached reads count toward the threshold.
        (256_001, 10, {"cached_tokens": 256_000}, 15 + 256_000 * 1.5 + 10 * 60),
    ],
)
async def test_a_plain_request_is_billed_at_the_tier_its_prompt_selects(
    prompt: int, completion: int, details: dict[str, int], msats: float
) -> None:
    # (``max_cost=1``: the reservation does not cap the cost of the usage.)
    cost = await _cost(_served(QWEN), prompt, completion, **details)
    assert cost == pytest.approx(msats, abs=1)


async def test_the_provider_fee_covers_the_tier() -> None:
    cost = await _cost(_served(QWEN, fee=1.2), 300_000, 1000)
    assert cost == pytest.approx((300_000 * 15 + 1000 * 60) * 1.2, abs=1)


async def test_cache_writes_without_a_rate_cost_the_tiers_input_rate() -> None:
    cost = await _cost(_served(GROK), 200_001, 0, cache_creation_input_tokens=200_001)
    assert cost == pytest.approx(200_001 * 45.3, abs=1)


@pytest.mark.parametrize("pricing", [QWEN, GROK])
@pytest.mark.parametrize("prompt", [0, 1, 999, 31_999, 199_999, 200_000])
async def test_up_to_the_threshold_nothing_changes(
    pricing: dict[str, Any], prompt: int
) -> None:
    flat = {k: v for k, v in pricing.items() if k != "extended"}
    for fee in (1.0, 1.01, 1.37):
        tiered, untiered = _served(pricing, fee), _served(flat, fee)
        assert untiered.pricing_tiers is None
        assert tiered.sats_pricing == untiered.sats_pricing  # and the reservation
        details = {"cached_tokens": prompt // 3}
        assert await _cost(tiered, prompt, 777, **details) == await _cost(
            untiered, prompt, 777, **details
        )


@pytest.mark.parametrize(
    "extended",
    [
        [],
        5,
        {},
        {**QWEN["extended"], "context_token_threshold": 0},
        {**QWEN["extended"], "context_token_threshold": True},
        {**QWEN["extended"], "context_token_threshold": "256000"},
        {**QWEN["extended"], "input": {"usd": -1}},
        {**QWEN["extended"], "output": {"usd": float("nan")}},
        {**QWEN["extended"], "cache_input": {"diem": 1}},
    ],
)
def test_a_malformed_block_leaves_the_base_rates(extended: Any) -> None:
    model = _parsed({**QWEN, "extended": extended})
    assert model.pricing_tiers is None
    assert model.pricing.prompt == 0.5 / 1_000_000


def test_a_rate_the_block_does_not_name_stays_the_base_one() -> None:
    extended = {"context_token_threshold": 1000, "input": {"usd": 1.5}}
    tiers = _parsed({**QWEN, "extended": extended}).pricing_tiers
    assert tiers is not None
    assert tiers[1].prompt == 1.5 / 1_000_000
    assert tiers[1].completion == 2 / 1_000_000


def test_images_have_no_token_tiers() -> None:
    model = _parsed({"generation": {"usd": 0.1}, "extended": QWEN["extended"]}, "image")
    assert model.pricing_tiers is None


def _overridden(
    pricing: dict[str, Any], row_pricing: dict[str, float], fee: float = 1.0
) -> Model:
    """The model as the node serves it when an override row sets its price."""
    provider = VeniceUpstreamProvider("k", provider_fee=fee)
    provider.db_id = 1
    provider._models_cache = [
        provider._apply_provider_fee_to_model(_parsed(pricing)),
    ]
    row = ModelRow(
        id="m",
        name="m",
        description="",
        created=0,
        context_length=1_000_000,
        architecture=_parsed(pricing).architecture.json(),
        pricing=json.dumps(row_pricing),
        upstream_provider_id=1,
        enabled=True,
    )
    with patch("routstr.payment.models.sats_usd_price", return_value=USD_PER_SAT):
        _, _, unique = create_model_mappings(
            upstreams=[provider],
            overrides_by_key={("m", 1): (row, fee)},
            disabled_model_keys=set(),
        )
    return unique["m"]


HALF_QWEN = {
    "prompt": 0.25 / 1_000_000,
    "completion": 1.2 / 1_000_000,
    "input_cache_read": 0.02 / 1_000_000,
}


@pytest.mark.parametrize("fee", [1.0, 1.37])
async def test_an_override_price_steps_up_as_the_providers_does(fee: float) -> None:
    model = _overridden(QWEN, HALF_QWEN, fee)
    # 2.5, 12 and 0.2 msats a token, all three times as much past 256k.
    cost = await _cost(model, 256_000, 1000, cached_tokens=1000)
    assert cost == pytest.approx((255_000 * 2.5 + 1000 * 0.2 + 1000 * 12) * fee, abs=1)
    cost = await _cost(model, 256_001, 1000, cached_tokens=1001)
    assert cost == pytest.approx((255_000 * 7.5 + 1001 * 0.6 + 1000 * 36) * fee, abs=1)


async def test_an_override_without_a_cache_rate_bills_the_tiers_input_rate() -> None:
    row = {k: v for k, v in HALF_QWEN.items() if k != "input_cache_read"}
    cost = await _cost(_overridden(QWEN, row), 300_000, 0, cached_tokens=300_000)
    assert cost == pytest.approx(300_000 * 7.5, abs=1)


@pytest.mark.parametrize("prompt", [0, 31_999, 256_000])
async def test_an_override_costs_the_same_up_to_the_threshold(prompt: int) -> None:
    flat = {k: v for k, v in QWEN.items() if k != "extended"}
    for fee in (1.0, 1.01, 1.37):
        tiered = _overridden(QWEN, HALF_QWEN, fee)
        untiered = _overridden(flat, HALF_QWEN, fee)
        assert tiered.pricing_tiers and untiered.pricing_tiers is None
        assert tiered.sats_pricing == untiered.sats_pricing
        details = {"cached_tokens": prompt // 3}
        assert await _cost(tiered, prompt, 777, **details) == await _cost(
            untiered, prompt, 777, **details
        )
