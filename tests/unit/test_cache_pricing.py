"""Tests for cache-aware pricing of cached input tokens.

Specifies two things:

1. ``backfill_cache_pricing`` — when the OpenRouter model feed omits cache
   rates (it does for most DeepSeek models and e.g. openai/gpt-4o), they are
   filled from litellm's bundled cost map instead of silently billing cache
   reads at the full input rate. Existing OpenRouter values are never
   overwritten, and provider fees apply to backfilled rates like any other.
2. ``calculate_cost`` — cached tokens are billed at the cache rates from the
   model's sats_pricing; the full input rate remains only as the documented
   last resort when no cache rate could be resolved anywhere.
"""

import math
import os
from decimal import Decimal
from unittest.mock import Mock, patch

import litellm
import pytest

os.environ.setdefault("UPSTREAM_BASE_URL", "http://test")
os.environ.setdefault("UPSTREAM_API_KEY", "test")
os.environ.setdefault("LIGHTNING_ADDRESS", "test@stm.to")

from routstr.core.settings import settings
from routstr.payment.cost_calculation import (
    CostData,
    _msats_per_token,
    _round_token_msats,
    calculate_cost,
)
from routstr.payment.models import (
    Architecture,
    Model,
    Pricing,
    backfill_cache_pricing,
)
from routstr.upstream import GenericUpstreamProvider


def _make_model(model_id: str, pricing: Pricing) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        created=0,
        description="",
        context_length=64000,
        architecture=Architecture(
            modality="text->text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="Other",
            instruct_type=None,
        ),
        pricing=pricing,
    )


# ============================================================================
# backfill_cache_pricing — litellm as fallback source for missing cache rates
# ============================================================================


def test_backfill_deepseek_cache_read_from_litellm() -> None:
    """deepseek/deepseek-chat has no input_cache_read on OpenRouter; litellm
    knows the real rate (10x cheaper than input)."""
    pricing = Pricing(prompt=2.8e-07, completion=4.2e-07)

    result = backfill_cache_pricing("deepseek/deepseek-chat", pricing)

    expected = litellm.model_cost["deepseek/deepseek-chat"][
        "cache_read_input_token_cost"
    ]
    assert result.input_cache_read == expected
    assert result.input_cache_read < pricing.prompt  # sanity: it's a discount


def test_backfill_strips_vendor_prefix_for_litellm_lookup() -> None:
    """OpenRouter ids are vendor-prefixed (openai/gpt-4o); litellm keys most
    non-DeepSeek models without the prefix (gpt-4o)."""
    pricing = Pricing(prompt=2.5e-06, completion=1e-05)

    result = backfill_cache_pricing("openai/gpt-4o", pricing)

    expected = litellm.model_cost["gpt-4o"]["cache_read_input_token_cost"]
    assert result.input_cache_read == expected


def test_backfill_case_insensitive_lookup() -> None:
    """A generic upstream may report a mixed-case id
    (deepseek-ai/DeepSeek-V4-Flash); litellm keys are lowercase. The
    case-insensitive fallback still resolves the cache rate."""
    pricing = Pricing(prompt=1.4e-07, completion=2.8e-07)

    result = backfill_cache_pricing("deepseek-ai/DeepSeek-V4-Flash", pricing)

    expected = litellm.model_cost["deepseek-v4-flash"]["cache_read_input_token_cost"]
    assert result.input_cache_read == expected
    assert result.input_cache_read < pricing.prompt  # sanity: it's a discount


def test_backfill_fills_cache_write_rate() -> None:
    """Anthropic cache writes cost more than input (1.25x); billing them at
    the input rate undercharges. litellm carries the write rate."""
    pricing = Pricing(prompt=3e-06, completion=1.5e-05)

    result = backfill_cache_pricing("anthropic/claude-sonnet-4-5", pricing)

    expected = litellm.model_cost["claude-sonnet-4-5"][
        "cache_creation_input_token_cost"
    ]
    assert result.input_cache_write == expected
    assert result.input_cache_write > pricing.prompt  # sanity: write premium


def test_backfill_never_overwrites_openrouter_rates() -> None:
    """When OpenRouter provides a cache rate, it is authoritative."""
    pricing = Pricing(prompt=2.1e-07, completion=7.9e-07, input_cache_read=1.3e-07)

    result = backfill_cache_pricing("deepseek/deepseek-chat", pricing)

    assert result.input_cache_read == 1.3e-07


def test_backfill_unknown_model_unchanged() -> None:
    """Models litellm doesn't know stay untouched (last-resort fallback to
    the input rate happens later, at billing time)."""
    pricing = Pricing(prompt=1e-06, completion=2e-06)

    result = backfill_cache_pricing("artificial-dumbness/dumb-1", pricing)

    assert result.input_cache_read == 0.0
    assert result.input_cache_write == 0.0


def test_provider_fee_applies_to_backfilled_cache_rates() -> None:
    """Backfill happens before the provider fee, so cache rates carry the
    same markup as every other price component."""
    provider = GenericUpstreamProvider(
        base_url="http://upstream.example", provider_fee=2.0
    )
    model = _make_model(
        "deepseek/deepseek-chat", Pricing(prompt=2.8e-07, completion=4.2e-07)
    )

    adjusted = provider._apply_provider_fee_to_model(model)

    litellm_read = litellm.model_cost["deepseek/deepseek-chat"][
        "cache_read_input_token_cost"
    ]
    assert adjusted.pricing.input_cache_read == pytest.approx(litellm_read * 2.0)
    assert adjusted.pricing.prompt == pytest.approx(2.8e-07 * 2.0)


def test_row_to_model_backfills_cache_rate() -> None:
    """The DB-override path (admin-configured providers, e.g. a generic
    upstream) stores pricing without cache rates. ``_row_to_model`` must
    backfill them from litellm just like ``_apply_provider_fee_to_model``,
    otherwise cache reads bill at the full input rate."""
    import json

    from routstr.core.db import ModelRow
    from routstr.payment.models import _row_to_model

    row = ModelRow(
        id="deepseek-v4-flash",
        name="deepseek-v4-flash",
        created=0,
        description="",
        context_length=1000000,
        architecture=json.dumps(
            {
                "modality": "text",
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "tokenizer": "unknown",
                "instruct_type": None,
            }
        ),
        # Stored pricing omits input_cache_read (generic provider never sets it).
        pricing=json.dumps({"prompt": 1.4e-07, "completion": 2.8e-07}),
        enabled=True,
        upstream_provider_id=1,
    )

    with patch("routstr.payment.models.sats_usd_price", return_value=5.0e-5):
        model = _row_to_model(row, apply_provider_fee=True, provider_fee=1.0)

    litellm_read = litellm.model_cost["deepseek-v4-flash"][
        "cache_read_input_token_cost"
    ]
    assert model.pricing.input_cache_read == pytest.approx(litellm_read)
    assert model.pricing.input_cache_read < model.pricing.prompt  # a discount
    assert model.sats_pricing is not None
    assert model.sats_pricing.input_cache_read > 0


def test_row_to_model_backfills_via_forwarded_model_id() -> None:
    """An alias row (id != forwarded_model_id) must backfill cache rates from
    the *forwarded* model name — the real upstream model litellm prices —
    not the alias id, which litellm doesn't know."""
    import json

    from routstr.core.db import ModelRow
    from routstr.payment.models import _row_to_model

    row = ModelRow(
        id="local-alias",  # litellm has no such key
        name="local-alias",
        created=0,
        description="",
        context_length=1000000,
        architecture=json.dumps(
            {
                "modality": "text",
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "tokenizer": "unknown",
                "instruct_type": None,
            }
        ),
        pricing=json.dumps({"prompt": 1.4e-07, "completion": 2.8e-07}),
        enabled=True,
        upstream_provider_id=1,
        forwarded_model_id="deepseek-v4-flash",
    )

    with patch("routstr.payment.models.sats_usd_price", return_value=5.0e-5):
        model = _row_to_model(row, apply_provider_fee=True, provider_fee=1.0)

    litellm_read = litellm.model_cost["deepseek-v4-flash"][
        "cache_read_input_token_cost"
    ]
    assert model.pricing.input_cache_read == pytest.approx(litellm_read)
    assert model.pricing.input_cache_read < model.pricing.prompt


# ============================================================================
# calculate_cost — cached tokens billed at cache rates
# ============================================================================


@pytest.fixture(autouse=True)
def patch_sats_usd_price() -> None:  # type: ignore[misc]
    with patch("routstr.payment.cost_calculation.sats_usd_price", return_value=5.0e-5):
        yield


@pytest.fixture
def model_pricing(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Model-based pricing: 1 msat per input token, 2 per output token,
    0.1 per cache-read token, 1.25 per cache-write token."""
    monkeypatch.setattr(settings, "fixed_pricing", False)
    model = Mock()
    model.sats_pricing = Pricing(
        prompt=0.001,
        completion=0.002,
        input_cache_read=0.0001,
        input_cache_write=0.00125,
    )
    model.usage_multipliers = None
    return model


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cache_read_price", "expected_msats"),
    [
        (0.00001, 3),  # 0.1 + 2.7 + 0.2 is exactly 3 msats.
        # The 10.025 msat/1k rate reaches the engine as Decimal("10.025"), so
        # 20 cached tokens cost an exact 0.2005 tie that rounds half-even to
        # 0.200 (pinned directly in test_round_token_msats_half_even).
        (0.000010025, 3),
        (0.00001005, 4),  # 3.001 must still round up.
    ],
)
async def test_token_cost_ceiling_after_component_rounding(
    model_pricing: Mock, cache_read_price: float, expected_msats: int
) -> None:
    model_pricing.sats_pricing = Pricing(
        prompt=0.0001, completion=0.0003, input_cache_read=cache_read_price
    )
    response = {
        "model": "claude-haiku-5.5",
        "usage": {
            "input_tokens": 1,
            "output_tokens": 9,
            "cache_read_input_tokens": 20,
        },
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model_pricing)

    assert isinstance(result, CostData)
    assert result.total_msats == expected_msats
    assert result.output_msats == 2
    assert result.input_msats + result.output_msats == result.total_msats


@pytest.mark.parametrize(
    ("msats", "expected"),
    [
        (Decimal("0.2005"), Decimal("0.200")),
        (Decimal("0.2015"), Decimal("0.202")),
        (Decimal("0.20051"), Decimal("0.201")),
    ],
)
def test_round_token_msats_half_even(msats: Decimal, expected: Decimal) -> None:
    assert _round_token_msats(msats) == expected


def test_msats_per_token_tie_survives_ceiling() -> None:
    """20 tokens at 10.025 msat/1k is an exact tie; the ceiling sees 3.000."""
    cache_read = _round_token_msats(20 * _msats_per_token(0.000010025 * 1_000_000))
    output = _round_token_msats(9 * _msats_per_token(300.0))
    input_ = _round_token_msats(1 * _msats_per_token(100.0))

    assert cache_read == Decimal("0.200")
    assert math.ceil(input_ + output + cache_read) == 3
    assert math.ceil(input_ + output + Decimal("0.201")) == 4


@pytest.mark.asyncio
async def test_deepseek_cache_hits_billed_at_cache_rate(model_pricing: Mock) -> None:
    """The reported overcharge scenario: a 10k-token prompt with 90% cache
    hits costs 2900 msats at honest rates, not the 11000 msats that billing
    every prompt token at the full input rate would charge."""
    response = {
        "model": "deepseek-chat",
        "usage": {
            "prompt_tokens": 10000,
            "completion_tokens": 500,
            "prompt_cache_hit_tokens": 9000,
            "prompt_cache_miss_tokens": 1000,
        },
    }

    with patch("routstr.proxy.get_model_instance", return_value=model_pricing):
        result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    # 1000 input @ 1 msat + 9000 cache reads @ 0.1 msat + 500 output @ 2 msat.
    # input_msats folds the cache-read cost in (1000 + 900) so a dashboard
    # rendering I/O/T sees input + output == total; the cache portion stays
    # visible in cache_read_msats.
    assert result.cache_read_msats == 900
    assert result.output_msats == 1000
    assert result.input_msats == 1900
    assert result.input_msats + result.output_msats == result.total_msats
    assert result.total_msats == 2900


@pytest.mark.asyncio
async def test_anthropic_cache_write_billed_at_write_rate(model_pricing: Mock) -> None:
    """Cache writes carry their premium rate (1.25x input here), instead of
    being silently billed at the plain input rate."""
    response = {
        "model": "claude-sonnet-4-5",
        "usage": {
            "input_tokens": 300,
            "output_tokens": 100,
            "cache_read_input_tokens": 500,
            "cache_creation_input_tokens": 2000,
        },
    }

    with patch("routstr.proxy.get_model_instance", return_value=model_pricing):
        result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    # 300 @ 1 + 500 @ 0.1 + 2000 @ 1.25 + 100 @ 2
    assert result.cache_read_msats == 50
    assert result.cache_creation_msats == 2500
    assert result.total_msats == 3050


@pytest.mark.asyncio
async def test_one_hour_cache_writes_billed_at_twice_input(
    model_pricing: Mock,
) -> None:
    response = {
        "model": "claude-haiku-5.5",
        "usage": {
            "input_tokens": 300,
            "output_tokens": 100,
            "cache_creation_input_tokens": 1000,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 200,
                "ephemeral_1h_input_tokens": 800,
            },
        },
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model_pricing)

    assert isinstance(result, CostData)
    assert result.cache_creation_msats == 1850
    assert result.total_msats == 2350


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requests", "price_sats", "expected_msats"),
    [
        (9, 0.001, 10),  # 1 msat of input plus exactly 9 msats of search fees.
        (1, 0.0000001, 2),  # Search fees keep precision below 0.001 msat.
    ],
)
async def test_web_search_fee_in_token_cost_ceiling(
    model_pricing: Mock, requests: int, price_sats: float, expected_msats: int
) -> None:
    model_pricing.sats_pricing.web_search = price_sats
    response = {
        "model": "claude-haiku-5.5",
        "usage": {
            "input_tokens": 1,
            "output_tokens": 0,
            "server_tool_use": {"web_search_requests": requests},
        },
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model_pricing)

    assert isinstance(result, CostData)
    assert result.total_msats == expected_msats


@pytest.mark.asyncio
async def test_web_search_requests_billed_at_listed_rate(model_pricing: Mock) -> None:
    model_pricing.sats_pricing.web_search = 10.0
    response = {
        "model": "claude-haiku-5.5",
        "usage": {
            "input_tokens": 300,
            "output_tokens": 100,
            "server_tool_use": {"web_search_requests": 2},
        },
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model_pricing)

    assert isinstance(result, CostData)
    # 300 @ 1 + 100 @ 2 + 2 searches @ 10 sats
    assert result.total_msats == 20500


ANTHROPIC_MULTIPLIERS = {"speed": {"fast": 2.0}, "inference_geo": {"us": 1.1}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported", "expected_msats"),
    [
        # 300 @ 1 + 100 @ 2 = 500 at base rates
        ({}, 500),
        ({"inference_geo": "us"}, 550),
        ({"speed": "fast"}, 1000),
        ({"speed": "fast", "inference_geo": "us"}, 1100),
        ({"speed": "standard", "inference_geo": "global"}, 500),
    ],
)
async def test_usage_multipliers_scale_token_rates(
    model_pricing: Mock, reported: dict, expected_msats: int
) -> None:
    model_pricing.usage_multipliers = ANTHROPIC_MULTIPLIERS
    response = {
        "model": "claude-opus-5.5",
        "usage": {"input_tokens": 300, "output_tokens": 100, **reported},
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model_pricing)

    assert isinstance(result, CostData)
    assert result.total_msats == expected_msats


@pytest.mark.asyncio
async def test_usage_multiplier_scales_cache_rates_but_not_search_fees(
    model_pricing: Mock,
) -> None:
    model_pricing.usage_multipliers = ANTHROPIC_MULTIPLIERS
    model_pricing.sats_pricing.web_search = 0.01
    response = {
        "model": "claude-opus-5.5",
        "usage": {
            "input_tokens": 300,
            "output_tokens": 100,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 400,
            "server_tool_use": {"web_search_requests": 1},
            "speed": "fast",
        },
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model_pricing)

    assert isinstance(result, CostData)
    # (300 @ 1 + 100 @ 2 + 1000 @ 0.1 + 400 @ 1.25) x 2, plus one search at
    # its unscaled 10 msats
    assert result.total_msats == 2200 + 10


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("multipliers", "reported", "expected_msats"),
    [
        # No sourced value (source off, lookup failed, not listed yet): the
        # published 2x / 1.1x still apply.
        (None, {"speed": "fast"}, 1000),
        (None, {"inference_geo": "us"}, 550),
        ({"inference_geo": {"us": 1.1}}, {"speed": "fast"}, 1000),
        # A source below the floor cannot lower it.
        (
            {"speed": {"fast": 1.5}, "inference_geo": {"us": 1.0}},
            {"speed": "fast", "inference_geo": "us"},
            1100,
        ),
        # A source above the floor raises it.
        ({"speed": {"fast": 3.0}}, {"speed": "fast"}, 1500),
    ],
)
async def test_published_multipliers_are_a_floor(
    model_pricing: Mock,
    multipliers: dict | None,
    reported: dict,
    expected_msats: int,
) -> None:
    model_pricing.usage_multipliers = multipliers
    response = {
        "model": "claude-opus-5.5",
        "usage": {"input_tokens": 300, "output_tokens": 100, **reported},
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model_pricing)

    assert isinstance(result, CostData)
    assert result.total_msats == expected_msats


@pytest.mark.asyncio
async def test_unknown_variant_bills_base_rate(model_pricing: Mock) -> None:
    """A variant with neither a published nor a sourced multiplier is billed at
    base rates (with a warning) rather than guessed at."""
    model_pricing.usage_multipliers = ANTHROPIC_MULTIPLIERS
    response = {
        "model": "claude-opus-5.5",
        "usage": {"input_tokens": 300, "output_tokens": 100, "speed": "turbo"},
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model_pricing)

    assert isinstance(result, CostData)
    assert result.total_msats == 500


@pytest.mark.asyncio
async def test_reported_cost_is_not_multiplied_again(model_pricing: Mock) -> None:
    """An upstream that reports its own charge (OpenRouter's ``usage.cost``)
    already priced fast mode; the multiplier must not apply on top."""
    model_pricing.usage_multipliers = ANTHROPIC_MULTIPLIERS
    usage = {
        "prompt_tokens": 300,
        "completion_tokens": 100,
        "cost": 0.0024,
        "speed": "fast",
    }
    response = {"model": "anthropic/claude-opus-5.5", "usage": usage}
    unmultiplied = {**response, "usage": {**usage, "speed": "standard"}}

    fast = await calculate_cost(
        response, max_cost=10**7, model_obj=model_pricing, provider_fee=1.0
    )
    base = await calculate_cost(
        unmultiplied, max_cost=10**7, model_obj=model_pricing, provider_fee=1.0
    )

    assert isinstance(fast, CostData) and isinstance(base, CostData)
    assert fast.total_msats == base.total_msats > 0


@pytest.mark.asyncio
async def test_missing_cache_rate_falls_back_to_input_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Documented last resort: when no cache rate could be resolved anywhere
    (OpenRouter and litellm both silent), cache reads bill at the input rate —
    never cheaper, never free."""
    monkeypatch.setattr(settings, "fixed_pricing", False)
    model = Mock()
    model.sats_pricing = Pricing(prompt=0.001, completion=0.002)

    response = {
        "model": "dumb-1",
        "usage": {
            "prompt_tokens": 10000,
            "completion_tokens": 500,
            "prompt_cache_hit_tokens": 9000,
            "prompt_cache_miss_tokens": 1000,
        },
    }

    with patch("routstr.proxy.get_model_instance", return_value=model):
        result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    # 1000 @ 1 + 9000 @ 1 (fallback) + 500 @ 2
    assert result.total_msats == 11000
