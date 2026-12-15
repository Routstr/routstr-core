"""Tests for cache token handling in cost calculation.

Covers OpenAI, Anthropic and DeepSeek caching formats, dialect precedence,
edge cases, and billing accuracy.
"""

import os
from unittest.mock import patch

import pytest

os.environ.setdefault("UPSTREAM_BASE_URL", "http://test")
os.environ.setdefault("UPSTREAM_API_KEY", "test")
os.environ.setdefault("LIGHTNING_ADDRESS", "test@stm.to")

from routstr.core.settings import settings
from routstr.payment.cost_calculation import (
    CostData,
    CostDataError,
    MaxCostData,
    _calculate_from_tokens,
    calculate_cost,
)
from routstr.payment.models import Architecture, Model, Pricing


@pytest.fixture(autouse=True)
def mock_fixed_pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mock settings and price to use fixed pricing."""
    monkeypatch.setattr(settings, "fixed_pricing", True)
    monkeypatch.setattr(settings, "fixed_per_1k_input_tokens", 0.001)
    monkeypatch.setattr(settings, "fixed_per_1k_output_tokens", 0.001)


@pytest.fixture(autouse=True)
def patch_sats_usd_price() -> None:  # type: ignore[misc]
    """Patch sats_usd_price to avoid initialization issues."""
    with patch("routstr.payment.cost_calculation.sats_usd_price", return_value=5.0e-5):
        yield


# ============================================================================
# Test 1: OpenAI Cache Format
# ============================================================================
@pytest.mark.asyncio
async def test_openai_cache_subtraction() -> None:
    """OpenAI includes cached_tokens in prompt_tokens, subtract them."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 2000,  # ← Includes 1000 cached
            "completion_tokens": 100,
            "prompt_tokens_details": {
                "cached_tokens": 1000  # ← Extracted separately
            },
        },
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 1000  # 2000 - 1000
    assert result.cache_read_input_tokens == 1000
    assert result.output_tokens == 100
    assert result.input_source == result.output_source == "reported"
    assert result.cache_read_source == "reported"
    assert result.cache_creation_source == "missing"


# ============================================================================
# Test 2: Anthropic Cache Format
# ============================================================================
@pytest.mark.asyncio
async def test_anthropic_cache_additive(mock_fixed_pricing: None) -> None:
    """Anthropic cache tokens are separate (additive) from input_tokens."""
    response = {
        "model": "claude-3-5-sonnet",
        "usage": {
            "input_tokens": 500,  # ← Regular input only
            "output_tokens": 100,
            "cache_creation_input_tokens": 1500,  # ← Additive, not included above
            "cache_read_input_tokens": 0,
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 500
    assert result.cache_creation_input_tokens == 1500
    assert result.cache_read_input_tokens == 0
    assert result.output_tokens == 100


# ============================================================================
# Test 3: Invalid Cache (Edge Case)
# ============================================================================
@pytest.mark.asyncio
async def test_cache_read_exceeds_prompt_tokens(mock_fixed_pricing: None) -> None:
    """Handle buggy upstream reporting cached > prompt_tokens."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "prompt_tokens_details": {
                "cached_tokens": 150  # ← Invalid! Greater than prompt
            }
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    # Should not go negative
    assert isinstance(result, CostData)
    assert result.input_tokens == 0  # max(0, 100 - 150)
    assert result.cache_read_input_tokens == 150
    assert result.output_tokens == 50


# ============================================================================
# Test 4: Malformed Token Values
# ============================================================================
@pytest.mark.asyncio
async def test_malformed_cache_tokens_coerce_to_zero(mock_fixed_pricing: None) -> None:
    """Handle non-numeric cache token values."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "cache_read_input_tokens": "-50",  # ← String, negative
            "prompt_tokens_details": {
                "cached_tokens": "invalid"  # ← Non-numeric string
            }
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    # Both should coerce to 0
    assert isinstance(result, CostData)
    assert result.cache_read_input_tokens == 0
    assert result.input_tokens == 100  # No subtraction if cache_read = 0


# ============================================================================
# Test 5: Anthropic Cache Not Subtracted
# ============================================================================
@pytest.mark.asyncio
async def test_anthropic_cache_not_subtracted(mock_fixed_pricing: None) -> None:
    """Anthropic cache fields should NOT be subtracted from input_tokens."""
    response = {
        "model": "claude-3-5-sonnet",
        "usage": {
            "input_tokens": 500,
            "completion_tokens": 100,
            "cache_read_input_tokens": 200,  # ← Additive, don't subtract
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    # Anthropic: input_tokens stays as-is
    assert isinstance(result, CostData)
    assert result.input_tokens == 500  # NOT 300
    assert result.cache_read_input_tokens == 200


# ============================================================================
# Test 6: Only Cache Read, No Regular Input
# ============================================================================
@pytest.mark.asyncio
async def test_only_cache_read_tokens(mock_fixed_pricing: None) -> None:
    """Handle response with only cache read tokens."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 50,
            "prompt_tokens_details": {
                "cached_tokens": 1000
            }
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 0  # max(0, 0 - 1000)
    assert result.cache_read_input_tokens == 1000
    assert result.output_tokens == 50


# ============================================================================
# Test 7: Only Cache Creation
# ============================================================================
@pytest.mark.asyncio
async def test_only_cache_creation_tokens(mock_fixed_pricing: None) -> None:
    """Handle response with only cache creation tokens (Anthropic)."""
    response = {
        "model": "claude-3-5-sonnet",
        "usage": {
            "input_tokens": 500,
            "output_tokens": 100,
            "cache_creation_input_tokens": 2000,
            "cache_read_input_tokens": 0,
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 500
    assert result.cache_creation_input_tokens == 2000
    assert result.cache_read_input_tokens == 0
    assert result.output_tokens == 100


# ============================================================================
# Test 8: Both Cache Read and Creation
# ============================================================================
@pytest.mark.asyncio
async def test_both_cache_read_and_creation(mock_fixed_pricing: None) -> None:
    """Handle response with both cache read and creation."""
    response = {
        "model": "claude-3-5-sonnet",
        "usage": {
            "input_tokens": 300,
            "output_tokens": 100,
            "cache_creation_input_tokens": 2000,
            "cache_read_input_tokens": 500,
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 300
    assert result.cache_creation_input_tokens == 2000
    assert result.cache_read_input_tokens == 500
    assert result.output_tokens == 100


# ============================================================================
# Test 9: Token Field Fallback
# ============================================================================
@pytest.mark.asyncio
async def test_token_field_fallback_order(mock_fixed_pricing: None) -> None:
    """Verify fallback order for token extraction."""
    # When prompt_tokens is not present, fall back to input_tokens
    response = {
        "model": "gpt-4",
        "usage": {
            "input_tokens": 250,
            "completion_tokens": 50,
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 250
    assert result.output_tokens == 50


# ============================================================================
# Test 10: Float Token Values
# ============================================================================
@pytest.mark.asyncio
async def test_float_token_values_coerced_to_int(mock_fixed_pricing: None) -> None:
    """Handle float token values by converting to int."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 100.7,  # Float
            "completion_tokens": 50.3,  # Float
            "prompt_tokens_details": {"cached_tokens": 25.9},  # Float
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    # cached_tokens are part of prompt_tokens (OpenAI dialect) → subtracted: 100 - 25
    assert result.input_tokens == 75  # Floored
    assert result.output_tokens == 50  # Floored
    assert result.cache_read_input_tokens == 25  # Floored


# ============================================================================
# Test 11: Boolean Cache Tokens
# ============================================================================
@pytest.mark.asyncio
async def test_boolean_cache_tokens_coerced_to_zero(mock_fixed_pricing: None) -> None:
    """Handle boolean cache token values by coercing to zero."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "cache_read_input_tokens": True,  # Boolean
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.cache_read_input_tokens == 0  # Boolean coerced to 0
    assert result.input_tokens == 100  # No subtraction


# ============================================================================
# Test 12: Zero Cache Tokens
# ============================================================================
@pytest.mark.asyncio
async def test_zero_cache_tokens(mock_fixed_pricing: None) -> None:
    """Handle explicit zero cache tokens."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "prompt_tokens_details": {
                "cached_tokens": 0
            }
        }
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.cache_read_input_tokens == 0
    assert result.input_tokens == 100


# ============================================================================
# DeepSeek Cache Format
# DeepSeek emits neither OpenAI's prompt_tokens_details nor Anthropic's
# cache_read_input_tokens — only prompt_cache_hit_tokens and
# prompt_cache_miss_tokens, with the documented guarantee
# prompt_tokens = hit + miss. Hits are ~10x cheaper upstream, so billing
# them as regular input is a large overcharge.
# ============================================================================
@pytest.mark.asyncio
async def test_deepseek_cache_hit_tokens_extracted() -> None:
    """DeepSeek cache hits are extracted and removed from regular input.

    Payload shape verbatim from the DeepSeek API reference (usage object).
    """
    response = {
        "model": "deepseek-chat",
        "usage": {
            "prompt_tokens": 10000,  # = hit + miss
            "completion_tokens": 500,
            "total_tokens": 10500,
            "prompt_cache_hit_tokens": 9000,
            "prompt_cache_miss_tokens": 1000,
        },
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 1000  # only the cache misses
    assert result.cache_read_input_tokens == 9000
    assert result.output_tokens == 500


@pytest.mark.asyncio
async def test_deepseek_all_tokens_cached() -> None:
    """A fully cached DeepSeek prompt bills zero regular input tokens."""
    response = {
        "model": "deepseek-chat",
        "usage": {
            "prompt_tokens": 5000,
            "completion_tokens": 100,
            "prompt_cache_hit_tokens": 5000,
            "prompt_cache_miss_tokens": 0,
        },
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 0
    assert result.cache_read_input_tokens == 5000


@pytest.mark.asyncio
async def test_dialect_precedence_never_double_subtracts() -> None:
    """If a vendor emits both OpenAI-style and DeepSeek-style cache fields for
    the same cached tokens, they are counted once, not subtracted twice."""
    response = {
        "model": "deepseek-chat",
        "usage": {
            "prompt_tokens": 10000,
            "completion_tokens": 500,
            "prompt_tokens_details": {"cached_tokens": 9000},
            "prompt_cache_hit_tokens": 9000,
            "prompt_cache_miss_tokens": 1000,
        },
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 1000  # 10000 - 9000, applied exactly once
    assert result.cache_read_input_tokens == 9000


@pytest.mark.asyncio
async def test_deepseek_malformed_hit_tokens_coerce_to_zero() -> None:
    """Malformed DeepSeek cache fields degrade to billing all input at full
    rate instead of crashing or going negative."""
    response = {
        "model": "deepseek-chat",
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 50,
            "prompt_cache_hit_tokens": "garbage",
            "prompt_cache_miss_tokens": -5,
        },
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 1000
    assert result.cache_read_input_tokens == 0


# ============================================================================
# Truly-empty response with a non-zero USD cost → full refund
#
# When an upstream reports a USD cost but the response carries NO tokens at all
# (input, output, cache-read and cache-creation all zero), billing the
# USD-derived cost charges the user for nothing. Refund in full. The gate is
# tightened relative to PR #489: a cache-read/-creation-only turn legitimately
# reports zero prompt/completion tokens with a real cost and must still bill.
# ============================================================================
@pytest.mark.asyncio
async def test_truly_empty_usd_cost_response_is_refunded(
    mock_fixed_pricing: None,
) -> None:
    """0 input + 0 output + 0 cache tokens with a non-zero USD cost → refund."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_cost": 0.01,  # non-zero USD cost despite no tokens
        },
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.total_msats == 0  # full refund
    assert result.input_msats == 0
    assert result.output_msats == 0
    assert result.total_usd == 0.0
    assert result.input_tokens == 0
    assert result.output_tokens == 0
    assert result.cache_read_input_tokens == 0
    assert result.cache_creation_input_tokens == 0


@pytest.mark.asyncio
async def test_cache_read_only_usd_cost_response_is_billed(
    mock_fixed_pricing: None,
) -> None:
    """Cache-read-only turn (0 prompt/completion, non-zero cost) still bills."""
    response = {
        "model": "claude-3-5-sonnet",
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 1000,  # real cached usage
            "cache_creation_input_tokens": 0,
            "total_cost": 0.01,  # non-zero USD cost
        },
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    # NOT refunded — the USD cost is billed in full. Pinning the exact value
    # guards against any future regression that would over-refund a cache-only
    # turn (the bug in PR #489, which refunded whenever prompt+completion == 0).
    assert result.total_msats == 200000
    assert result.total_usd == 0.01
    assert result.cache_read_input_tokens == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("total_cost", "input_cost", "output_cost", "expected_msats"),
    [
        (0.000471, 0.00023451, 0.00023649, 9420),
        (0.00000004, 0.00000002, 0.00000002, 1),
    ],
)
async def test_small_usd_cost_components_sum_to_rounded_total(
    total_cost: float,
    input_cost: float,
    output_cost: float,
    expected_msats: int,
) -> None:
    """Small USD component costs must retain every billed millisatoshi."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "cost_details": {
                "total_cost": total_cost,
                "input_cost": input_cost,
                "output_cost": output_cost,
            },
        },
    }

    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.total_msats == expected_msats
    assert result.input_msats + result.output_msats == result.total_msats


@pytest.mark.asyncio
async def test_openrouter_upstream_inference_cost_components_are_used() -> None:
    """OpenRouter component aliases must determine the input/output split."""
    response = {
        "model": "gpt-4",
        "usage": {
            "prompt_tokens": 375,
            "completion_tokens": 158,
            "total_tokens": 533,
            "cost": 0.00022354,
            "is_byok": False,
            "prompt_tokens_details": {
                "cached_tokens": 286,
                "cache_write_tokens": 0,
            },
            "cost_details": {
                "upstream_inference_cost": 0.00022354,
                "upstream_inference_prompt_cost": 0.00004974,
                "upstream_inference_completions_cost": 0.0001738,
            },
            "completion_tokens_details": {"reasoning_tokens": 17},
        },
    }

    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_msats == 995
    assert result.output_msats == 3476
    assert result.cache_read_msats == 758
    assert result.cache_creation_msats == 0
    assert result.input_msats + result.output_msats == result.total_msats == 4471


@pytest.mark.asyncio
async def test_usd_cache_breakdown_matches_token_priced_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authoritative USD totals must retain model-specific cache-rate ratios."""
    monkeypatch.setattr(settings, "fixed_pricing", False)
    model = Model(
        id="cache-priced-model",
        name="cache-priced-model",
        created=0,
        description="",
        context_length=8192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="test",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=0.01, completion=0.02),
        sats_pricing=Pricing(
            prompt=0.01,
            completion=0.02,
            input_cache_read=0.001,
            input_cache_write=0.01,
        ),
        per_request_limits=None,
        top_provider=None,
    )
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 900},
    }

    token_result = await calculate_cost(
        {"model": model.id, "usage": usage},
        max_cost=100_000,
        model_obj=model,
    )
    usd_result = await calculate_cost(
        {
            "model": model.id,
            "usage": {
                **usage,
                "cost": 0.000195,
                "cost_details": {
                    "input_cost": 0.000095,
                    "output_cost": 0.0001,
                },
            },
        },
        max_cost=100_000,
        model_obj=model,
        provider_fee=1.0,
    )

    assert isinstance(token_result, CostData)
    assert isinstance(usd_result, CostData)
    assert usd_result.total_msats == token_result.total_msats == 3900
    assert usd_result.input_msats + usd_result.output_msats == usd_result.total_msats
    assert usd_result.cache_read_msats == token_result.cache_read_msats == 900


@pytest.mark.asyncio
async def test_usd_cache_breakdown_does_not_absorb_total_rounding_remainder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sub-msat cache components truncate like the token-priced path."""
    monkeypatch.setattr(settings, "fixed_pricing", False)
    model = Model(
        id="sub-msat-cache-model",
        name="sub-msat-cache-model",
        created=0,
        description="",
        context_length=8192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="test",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=0.001, completion=0.001),
        sats_pricing=Pricing(
            prompt=0.001,
            completion=0.001,
            input_cache_write=0.0006,
        ),
        per_request_limits=None,
        top_provider=None,
    )
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 1,
    }

    token_result = await calculate_cost(
        {"model": model.id, "usage": usage},
        max_cost=100_000,
        model_obj=model,
    )
    usd_result = await calculate_cost(
        {
            "model": model.id,
            "usage": {
                **usage,
                "cost": 0.00000003,
                "cost_details": {"input_cost": 0.00000003},
            },
        },
        max_cost=100_000,
        model_obj=model,
        provider_fee=1.0,
    )

    assert isinstance(token_result, CostData)
    assert isinstance(usd_result, CostData)
    assert usd_result.total_msats == token_result.total_msats == 1
    assert usd_result.cache_creation_msats == token_result.cache_creation_msats == 0


# ============================================================================
# PPQ.AI BYOK: upstream_inference_cost + BYOK fee billing
#
# PPQ.AI (bring-your-own-key) returns a small ~5 % BYOK routing fee in
# ``usage.cost`` and the real inference cost in
# ``cost_details.upstream_inference_cost``.  The old code billed only the fee,
# under-charging by ~20×.  The fix bills ``upstream_inference_cost + byok_fee``
# — what PPQ actually deducts from the balance.
# Payload numbers are from a live ``glm-5.2-fast`` request (GitHub issue #615).
# ============================================================================
@pytest.mark.asyncio
async def test_ppq_byok_bills_upstream_inference_cost_plus_fee() -> None:
    """PPQ.AI BYOK must bill upstream_inference_cost + byok_fee, not just the
    fee.  Mirrors the live request from GitHub issue #615."""
    response = {
        "model": "glm-5.2-fast",
        "usage": {
            "prompt_tokens": 164371,  # includes 159301 cached
            "completion_tokens": 99,
            "cost": 0.002260057305,  # ~5% BYOK routing fee
            "is_byok": True,
            "prompt_tokens_details": {"cached_tokens": 159301},
            "cost_details": {
                "upstream_inference_cost": 0.04475361,
                "upstream_inference_prompt_cost": 0.04410021,
                "upstream_inference_completions_cost": 0.0006534,
            },
        },
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    # The fix bills upstream_inference_cost + byok_fee (~0.047 USD → ~940k
    # msats), not the fee alone (~0.0023 USD → ~45k msats).  ~20× correction.
    assert result.total_msats == 940274
    assert result.input_msats + result.output_msats == result.total_msats
    assert result.input_msats == 926547
    assert result.output_msats == 13727
    assert result.total_usd == pytest.approx(0.047013667305)
    # Token normalisation (OpenAI dialect: cached included in prompt_tokens)
    assert result.input_tokens == 5070  # 164371 - 159301
    assert result.cache_read_input_tokens == 159301
    assert result.cache_read_msats == 897966
    assert result.cache_creation_msats == 0
    assert result.output_tokens == 99


@pytest.mark.asyncio
async def test_ppq_byok_fee_only_would_undercharge() -> None:
    """Sanity check: billing only usage.cost (the BYOK fee) under-charges by
    ~20×.  This documents the regression the fix prevents."""
    response = {
        "model": "glm-5.2-fast",
        "usage": {
            "prompt_tokens": 164371,
            "completion_tokens": 99,
            "cost": 0.002260057305,  # BYOK fee only — no upstream_inference_cost
            "is_byok": True,
            "prompt_tokens_details": {"cached_tokens": 159301},
        },
    }
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    # Without upstream_inference_cost, only the fee is billed — the old bug.
    assert result.total_msats == 45202


# ============================================================================
# Test 13: Missing Usage Block
# ============================================================================
@pytest.mark.asyncio
async def test_missing_upstream_cost_uses_litellm_model_pricing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Token usage without an upstream cost is priced from LiteLLM."""
    # Fixed pricing without per-1k rates bills a flat fee per request, so the
    # LiteLLM fallback is only reached with fixed pricing off.
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(
        "routstr.payment.models.litellm_cost_entry",
        lambda model: {
            "input_cost_per_token": 0.000001,
            "output_cost_per_token": 0.000002,
        },
    )
    response = {
        "model": "priced-by-litellm",
        "usage": {
            "prompt_tokens": 90,
            "completion_tokens": 80,
            "total_tokens": 170,
            "prompt_tokens_details": {"cached_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 74},
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 90,
        },
    }

    result = await calculate_cost(response, max_cost=10000)

    assert isinstance(result, CostData)
    assert not isinstance(result, MaxCostData)
    assert result.input_msats == 1800
    assert result.output_msats == 3200
    assert result.input_msats + result.output_msats == result.total_msats == 5000


@pytest.mark.asyncio
async def test_missing_usage_block(mock_fixed_pricing: None) -> None:
    """When usage is missing, return MaxCostData with zero tokens."""
    response = {"model": "gpt-4", "choices": [{"message": {"content": "test"}}]}
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, MaxCostData)
    assert result.input_tokens == 0
    assert result.cache_read_input_tokens == 0
    assert result.output_tokens == 0
    assert result.input_source == result.output_source == "missing"
    assert result.cache_read_source == result.cache_creation_source == "missing"


# ============================================================================
# Test 14: Null Usage Block
# ============================================================================
@pytest.mark.asyncio
async def test_null_usage_block(mock_fixed_pricing: None) -> None:
    """When usage is null, return MaxCostData with zero tokens."""
    response = {"model": "gpt-4", "usage": None}
    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, MaxCostData)
    assert result.input_tokens == 0
    assert result.cache_read_input_tokens == 0


@pytest.mark.asyncio
async def test_explicit_zero_presence_survives_cost_calculation(
    mock_fixed_pricing: None,
) -> None:
    response = {
        "model": "gpt-4",
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    }

    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_source == result.output_source == "reported"
    assert result.cache_read_source == result.cache_creation_source == "reported"
    assert "input_source" not in result.dict()
    assert "pricing_source" not in result.dict()


@pytest.mark.asyncio
async def test_estimated_usage_cost_is_not_reported(mock_fixed_pricing: None) -> None:
    response = {
        "model": "gpt-4",
        "usage": {
            "input_tokens": 12,
            "output_tokens": 3,
            "estimated": True,
        },
    }

    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert result.input_tokens == 12
    assert result.output_tokens == 3
    assert result.input_source == result.output_source == "estimated"
    assert result.cache_read_source == result.cache_creation_source == "missing"
    assert result.pricing_source == "fixed"


def test_unpriced_estimate_keeps_estimated_provenance() -> None:
    from routstr.payment.cost_calculation import unpriced_cost
    from routstr.payment.usage import UsageFieldPresence

    result = unpriced_cost(
        {"usage": {"input_tokens": 12, "output_tokens": 3, "estimated": True}},
        UsageFieldPresence(),
    )
    assert result.total_msats == 0
    assert result.input_tokens == 12 and result.output_tokens == 3
    assert result.input_source == result.output_source == "estimated"
    assert result.pricing_source == "missing"


# ============================================================================
# 1h Cache Write Clamping
# ============================================================================
@pytest.mark.asyncio
async def test_one_hour_cache_writes_without_cache_creation_total_does_not_subtract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting cache_creation_input_tokens while reporting ephemeral_1h must
    not produce a negative 5m term that discounts the 1h charge."""
    monkeypatch.setattr(settings, "fixed_pricing", False)
    model = Model(
        id="claude-sonnet-4-5",
        name="claude-sonnet-4-5",
        created=0,
        description="",
        context_length=8192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="test",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=0.001, completion=0.002),
        sats_pricing=Pricing(
            prompt=0.001,
            completion=0.002,
            input_cache_read=0.0001,
            input_cache_write=0.00125,
        ),
        per_request_limits=None,
        top_provider=None,
    )
    response = {
        "model": model.id,
        "usage": {
            "input_tokens": 300,
            "output_tokens": 100,
            "cache_creation": {"ephemeral_1h_input_tokens": 1000},
        },
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model)

    assert isinstance(result, CostData)
    # 300 @ 1 + 100 @ 2 + 1000 @ (2 * 1) = 2500 (not 300 + 200 - 1250 + 2000 = 1250)
    assert result.cache_creation_input_tokens == 1000
    assert result.cache_creation_source == "reported"
    assert result.cache_creation_msats == 2000
    assert result.total_msats == 2500


@pytest.mark.asyncio
async def test_one_hour_cache_writes_exceeding_total_clamps_five_min_to_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ephemeral_1h_input_tokens exceeds cache_creation_input_tokens, the
    5m portion clamps to 0 and total cache write tokens is at least 1h."""
    monkeypatch.setattr(settings, "fixed_pricing", False)
    model = Model(
        id="claude-sonnet-4-5",
        name="claude-sonnet-4-5",
        created=0,
        description="",
        context_length=8192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="test",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=0.001, completion=0.002),
        sats_pricing=Pricing(
            prompt=0.001,
            completion=0.002,
            input_cache_read=0.0001,
            input_cache_write=0.00125,
        ),
        per_request_limits=None,
        top_provider=None,
    )
    response = {
        "model": model.id,
        "usage": {
            "input_tokens": 300,
            "output_tokens": 100,
            "cache_creation_input_tokens": 200,
            "cache_creation": {"ephemeral_1h_input_tokens": 1000},
        },
    }

    result = await calculate_cost(response, max_cost=100000, model_obj=model)

    assert isinstance(result, CostData)
    assert result.cache_creation_input_tokens == 1000
    assert result.cache_creation_msats == 2000
    assert result.total_msats == 2500


@pytest.mark.parametrize("cache_creation_tokens", [0, 200])
def test_calculate_from_tokens_clamps_five_min_cache_writes_directly(
    cache_creation_tokens: int,
) -> None:
    """_calculate_from_tokens itself clamps (cache_creation - 1h) at zero."""
    result = _calculate_from_tokens(
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cache_creation_tokens=cache_creation_tokens,
        cache_write_1h_tokens=1000,
        input_rate=1000.0,
        output_rate=2000.0,
        cache_read_rate=100.0,
        cache_creation_rate=1250.0,
        response_data={"model": "claude-sonnet-4-5"},
        web_search_msats=0.0,
        pricing_source="configured",
    )

    assert result.cache_creation_msats == 2000
    assert result.total_msats == 2000


# ============================================================================
# LiteLLM Fallback: Zero-Output / Zero-Input & Invalid Rates
# ============================================================================
@pytest.mark.asyncio
async def test_litellm_fallback_allows_zero_output_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Embedding / decision models with input_usd > 0 and output_usd == 0 are
    valid in the LiteLLM fallback path."""
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(
        "routstr.payment.models.litellm_cost_entry",
        lambda _model: {
            "input_cost_per_token": 0.000001,
            "output_cost_per_token": 0.0,
        },
    )
    response = {
        "model": "jev-1.14.0",
        "usage": {"prompt_tokens": 500, "completion_tokens": 100},
    }

    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert not isinstance(result, MaxCostData)
    assert result.pricing_source == "litellm"
    assert result.input_msats == 10000
    assert result.output_msats == 0
    assert result.total_msats == 10000


@pytest.mark.asyncio
async def test_litellm_fallback_allows_zero_input_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Models with input_usd == 0 and output_usd > 0 are valid in the LiteLLM
    fallback path."""
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(
        "routstr.payment.models.litellm_cost_entry",
        lambda _model: {
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.000002,
        },
    )
    response = {
        "model": "output-only-model",
        "usage": {"prompt_tokens": 500, "completion_tokens": 100},
    }

    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostData)
    assert not isinstance(result, MaxCostData)
    assert result.pricing_source == "litellm"
    assert result.input_msats == 0
    assert result.output_msats == 4000
    assert result.total_msats == 4000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry",
    [
        {"input_cost_per_token": 0.0, "output_cost_per_token": 0.0},
        {"input_cost_per_token": 0.000001, "output_cost_per_token": -1.0},
        {"input_cost_per_token": 0.000001, "output_cost_per_token": float("nan")},
        {"input_cost_per_token": float("inf"), "output_cost_per_token": 0.0},
        {"input_cost_per_token": 0.000001},
        {"input_cost_per_token": True, "output_cost_per_token": 0.0},
    ],
    ids=[
        "both-zero",
        "negative-output",
        "nan-output",
        "inf-input",
        "missing-output",
        "bool-input",
    ],
)
async def test_litellm_fallback_rejects_both_zero_or_unusable_rates(
    monkeypatch: pytest.MonkeyPatch, entry: dict[str, object]
) -> None:
    """LiteLLM fallback still rejects both-zero, negative, non-finite, missing,
    and boolean rates."""
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr("routstr.payment.models.litellm_cost_entry", lambda _model: entry)
    response = {
        "model": "bad-litellm-model",
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }

    result = await calculate_cost(response, max_cost=100000)

    assert isinstance(result, CostDataError)
    assert result.code == "pricing_error"
    assert "Incomplete LiteLLM pricing" in result.message
