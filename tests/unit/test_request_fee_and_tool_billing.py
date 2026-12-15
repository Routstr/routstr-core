"""Tests for per-request fees, cross-provider web searches, and audio input tokens."""

import math
import os
from unittest.mock import patch

import pytest

os.environ.setdefault("UPSTREAM_BASE_URL", "http://test")
os.environ.setdefault("UPSTREAM_API_KEY", "test")
os.environ.setdefault("LIGHTNING_ADDRESS", "CPRV_fa083c7bf07752a81dc4bcadd0882e6a_END")

from routstr.core.settings import settings  # noqa: E402
from routstr.payment.cost_calculation import CostData, calculate_cost  # noqa: E402
from routstr.payment.helpers import (  # noqa: E402
    calculate_discounted_max_cost,
    get_max_cost_for_model,
)
from routstr.payment.models import (  # noqa: E402
    Architecture,
    Model,
    Pricing,
    _update_model_sats_pricing,
    has_usable_pricing,
)
from routstr.payment.usage import (  # noqa: E402
    extract_web_search_requests,
    normalize_usage,
)

SATS_USD = 5.0e-4  # 1 sat = $0.0005 -> $0.005 = 10 sats = 10_000 msats


def _make_model(
    *,
    prompt: float = 1e-6,
    completion: float = 2e-6,
    request: float = 0.0,
    web_search: float = 0.0,
    input_cache_read: float = 0.0,
    input_audio: float = 0.0,
    context_length: int = 8192,
    usage_multipliers: dict[str, dict[str, float]] | None = None,
) -> Model:
    pricing = Pricing(
        prompt=prompt,
        completion=completion,
        request=request,
        web_search=web_search,
        input_cache_read=input_cache_read,
        input_audio=input_audio,
        max_prompt_cost=context_length * prompt,
        max_completion_cost=context_length * completion,
        max_cost=context_length * max(prompt, completion),
    )
    model = Model(
        id="direct/test-model",
        name="Test Model",
        created=0,
        description="",
        context_length=context_length,
        architecture=Architecture(
            modality="text+audio->text",
            input_modalities=["text", "audio"],
            output_modalities=["text"],
            tokenizer="test",
            instruct_type=None,
        ),
        pricing=pricing,
        usage_multipliers=usage_multipliers,
    )
    return _update_model_sats_pricing(model, SATS_USD)


@pytest.fixture(autouse=True)
def _base_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(settings, "tolerance_percentage", 0)
    monkeypatch.setattr(settings, "min_request_msat", 1000)


@pytest.fixture(autouse=True)
def _patch_sats_usd() -> None:  # type: ignore[misc]
    with patch(
        "routstr.payment.cost_calculation.sats_usd_price", return_value=SATS_USD
    ):
        yield


# ============================================================================
# 1. Per-request fee billing and reservation
# ============================================================================


@pytest.mark.asyncio
async def test_request_fee_billed_when_usd_pricing_request_positive() -> None:
    # $0.005 / $0.0005 = 10 sats = 10_000 msats request fee.
    # prompt = $1e-6 -> 0.002 sats/tok = 2 msats/tok (1000 tok = 2000 msats)
    # completion = $2e-6 -> 0.004 sats/tok = 4 msats/tok (500 tok = 2000 msats)
    model = _make_model(prompt=1e-6, completion=2e-6, request=0.005)
    response = {
        "model": model.id,
        "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
    }

    cost = await calculate_cost(response, max_cost=100_000, model_obj=model)

    assert isinstance(cost, CostData)
    assert cost.base_msats == 10_000
    assert cost.total_msats == 2_000 + 2_000 + 10_000
    assert cost.input_msats + cost.output_msats == cost.total_msats


@pytest.mark.asyncio
async def test_zero_usd_request_fee_not_billed_despite_sats_min_floor() -> None:
    # _update_model_sats_pricing overwrites sats.request to min_req_sats (1.0 sat)
    # when pricing.request == 0.0; settlement must NOT bill that synthetic floor.
    model = _make_model(prompt=1e-6, completion=2e-6, request=0.0)
    assert model.sats_pricing is not None
    assert model.sats_pricing.request == pytest.approx(1.0)  # min_request_msat=1000

    response = {
        "model": model.id,
        "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
    }
    cost = await calculate_cost(response, max_cost=100_000, model_obj=model)

    assert isinstance(cost, CostData)
    assert cost.base_msats == 0
    assert cost.total_msats == 2_000 + 2_000


@pytest.mark.asyncio
async def test_request_fee_reserved_and_covers_settlement() -> None:
    model = _make_model(prompt=1e-6, completion=2e-6, request=0.005)
    body = {
        "model": model.id,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 10,
    }
    envelope = await get_max_cost_for_model(model.id, session=None, model_obj=model)  # type: ignore[arg-type]
    trail: dict = {"discounts": {}}
    reserved = await calculate_discounted_max_cost(
        envelope, body, model_obj=model, path="v1/chat/completions", pricing_trail=trail
    )

    assert trail["discounts"]["request_fee_msats"] == 10_000
    assert reserved >= 10_000

    response = {
        "model": model.id,
        "usage": {"prompt_tokens": 10, "completion_tokens": 10},
    }
    cost = await calculate_cost(response, max_cost=reserved, model_obj=model)
    assert isinstance(cost, CostData)
    assert cost.total_msats == 20 + 40 + 10_000
    assert cost.total_msats <= reserved


@pytest.mark.asyncio
async def test_zero_request_fee_not_double_charged_in_reservation() -> None:
    model_free_req = _make_model(prompt=1e-6, completion=2e-6, request=0.0)
    assert model_free_req.sats_pricing is not None
    assert model_free_req.sats_pricing.request == pytest.approx(1.0)

    body = {
        "model": model_free_req.id,
        "messages": [{"role": "user", "content": "hello world"}],
        "max_tokens": 1000,
    }
    envelope = await get_max_cost_for_model(
        model_free_req.id,
        session=None,  # type: ignore[arg-type]
        model_obj=model_free_req,
    )
    reserved = await calculate_discounted_max_cost(
        envelope, body, model_obj=model_free_req, path="v1/chat/completions"
    )

    # Compare against a model whose pricing.request is $0.005 (10_000 msats).
    model_with_req = _make_model(prompt=1e-6, completion=2e-6, request=0.005)
    envelope_req = await get_max_cost_for_model(
        model_with_req.id,
        session=None,  # type: ignore[arg-type]
        model_obj=model_with_req,
    )
    reserved_req = await calculate_discounted_max_cost(
        envelope_req, body, model_obj=model_with_req, path="v1/chat/completions"
    )
    assert reserved_req - reserved == 10_000


@pytest.mark.asyncio
async def test_zero_token_rate_request_fee_model_does_not_double_charge_min_request() -> (
    None
):
    # A model with zero token prices and a 10_000 msat request fee gets floored
    # to min_request_msat (1000) in get_max_cost_for_model; reservation must be
    # 10_000, not 11_000.
    model = _make_model(prompt=0.0, completion=0.0, request=0.005)
    body = {
        "model": model.id,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 10,
    }
    envelope = await get_max_cost_for_model(model.id, session=None, model_obj=model)  # type: ignore[arg-type]
    reserved = await calculate_discounted_max_cost(
        envelope, body, model_obj=model, path="v1/chat/completions"
    )

    assert reserved == 10_000


@pytest.mark.asyncio
async def test_small_request_fee_floors_at_min_request_msat_without_stacking() -> None:
    # Request fee of 400 msats ($0.0002) with tiny token estimate floors at 1000.
    model = _make_model(prompt=0.0, completion=0.0, request=0.0002)
    body = {
        "model": model.id,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1,
    }
    envelope = await get_max_cost_for_model(model.id, session=None, model_obj=model)  # type: ignore[arg-type]
    reserved = await calculate_discounted_max_cost(
        envelope, body, model_obj=model, path="v1/chat/completions"
    )

    assert reserved == 1000


@pytest.mark.asyncio
async def test_request_fee_is_not_scaled_by_usage_multipliers() -> None:
    model = _make_model(
        prompt=1e-6,
        completion=2e-6,
        request=0.005,
        usage_multipliers={"speed": {"fast": 2.0}},
    )
    response = {
        "model": model.id,
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 500,
            "speed": "fast",
        },
    }
    cost = await calculate_cost(response, max_cost=100_000, model_obj=model)

    assert isinstance(cost, CostData)
    # Tokens doubled: (2000 + 2000) * 2 = 8000; request fee stays 10_000.
    assert cost.total_msats == 8_000 + 10_000


# ============================================================================
# 2. Cross-provider web search extraction and billing
# ============================================================================


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        # Anthropic native
        (
            {
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "server_tool_use": {"web_search_requests": 3},
                }
            },
            3,
        ),
        # OpenAI Responses API: output items with type == "web_search_call"
        (
            {
                "output": [
                    {"type": "reasoning", "id": "rs_1"},
                    {"type": "web_search_call", "id": "ws_1", "status": "completed"},
                    {"type": "web_search_call", "id": "ws_2", "status": "completed"},
                    {"type": "function_call", "id": "fc_1"},
                    {"type": "message", "id": "msg_1"},
                ],
                "usage": {
                    "input_tokens": 100,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 50,
                },
            },
            2,
        ),
        # OpenAI Responses SSE response.completed envelope
        (
            {
                "type": "response.completed",
                "response": {
                    "output": [
                        {"type": "web_search_call", "id": "ws_1"},
                        {"type": "message", "id": "msg_1"},
                    ],
                },
                "usage": {
                    "input_tokens": 100,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 50,
                },
            },
            1,
        ),
        # Gemini: candidates[*].groundingMetadata.webSearchQueries
        (
            {
                "candidates": [
                    {
                        "groundingMetadata": {
                            "webSearchQueries": ["btc price", "lightning network"]
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
            2,
        ),
        # Gemini: top-level groundingMetadata.webSearchQueries
        (
            {
                "groundingMetadata": {"webSearchQueries": ["query 1", "q 2", "q 3"]},
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
            3,
        ),
        # Gemini: empty webSearchQueries list -> 0
        (
            {
                "candidates": [{"groundingMetadata": {"webSearchQueries": []}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
            0,
        ),
        # xAI: usage.num_sources_used
        (
            {
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                    "num_sources_used": 4,
                }
            },
            4,
        ),
        # xAI: usage.server_side_tool_usage (counts web search, ignores code exec)
        (
            {
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                    "server_side_tool_usage": {
                        "SERVER_SIDE_TOOL_WEB_SEARCH": 2,
                        "SERVER_SIDE_TOOL_CODE_EXECUTION": 5,
                    },
                }
            },
            2,
        ),
        # xAI: top-level server_side_tool_usage
        (
            {
                "server_side_tool_usage": {"web_search": 3},
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
            3,
        ),
        # No double-counting when both output items and server_side_tool_usage exist
        (
            {
                "output": [
                    {"type": "web_search_call", "id": "ws_1"},
                    {"type": "web_search_call", "id": "ws_2"},
                ],
                "server_side_tool_usage": {"SERVER_SIDE_TOOL_WEB_SEARCH": 2},
                "usage": {
                    "input_tokens": 100,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 50,
                },
            },
            2,
        ),
        # Malformed values coerce safely to 0
        (
            {
                "groundingMetadata": {"webSearchQueries": "not-a-list"},
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                    "num_sources_used": True,
                    "server_side_tool_usage": {"SERVER_SIDE_TOOL_WEB_SEARCH": -3},
                },
            },
            0,
        ),
    ],
)
def test_extract_web_search_requests_across_providers(
    response: dict, expected: int
) -> None:
    usage = normalize_usage(response.get("usage"), response)
    assert usage is not None
    assert usage.web_search_requests == expected
    assert extract_web_search_requests(response.get("usage"), response) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected_searches"),
    [
        (
            {
                "model": "direct/test-model",
                "output": [
                    {"type": "web_search_call", "id": "ws_1"},
                    {"type": "web_search_call", "id": "ws_2"},
                ],
                "usage": {
                    "input_tokens": 1000,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 500,
                },
            },
            2,
        ),
        (
            {
                "model": "direct/test-model",
                "candidates": [
                    {
                        "groundingMetadata": {
                            "webSearchQueries": ["q1", "q2", "q3"],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
            },
            3,
        ),
        (
            {
                "model": "direct/test-model",
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "num_sources_used": 4,
                },
            },
            4,
        ),
        (
            {
                "model": "direct/test-model",
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "server_side_tool_usage": {"SERVER_SIDE_TOOL_WEB_SEARCH": 2},
                },
            },
            2,
        ),
    ],
)
async def test_web_search_billed_across_providers(
    response: dict, expected_searches: int
) -> None:
    # web_search = $0.005 -> 10 sats = 10_000 msats per search
    model = _make_model(prompt=1e-6, completion=2e-6, web_search=0.005)
    cost = await calculate_cost(response, max_cost=200_000, model_obj=model)

    assert isinstance(cost, CostData)
    # Tokens: 1000 * 2 + 500 * 4 = 4_000 msats
    assert cost.total_msats == 4_000 + expected_searches * 10_000


# ============================================================================
# 3. Audio input token extraction and input_audio pricing
# ============================================================================


def test_normalize_usage_extracts_audio_tokens_from_prompt_and_input_details() -> None:
    # OpenAI Chat Completions with nested cached_tokens_details.audio_tokens
    chat_usage = normalize_usage(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "prompt_tokens_details": {
                "cached_tokens": 300,
                "audio_tokens": 400,
                "cached_tokens_details": {"audio_tokens": 100},
            },
        }
    )
    assert chat_usage is not None
    assert chat_usage.input_tokens == 700
    assert chat_usage.cache_read_tokens == 300
    assert chat_usage.audio_input_tokens == 400
    assert chat_usage.cached_audio_input_tokens == 100

    # OpenAI Responses API with input_tokens_details and flat cached_audio_tokens
    responses_usage = normalize_usage(
        {
            "input_tokens": 900,
            "output_tokens": 50,
            "input_tokens_details": {
                "cached_tokens": 200,
                "audio_tokens": 350,
                "cached_audio_tokens": 50,
            },
        }
    )
    assert responses_usage is not None
    assert responses_usage.input_tokens == 700
    assert responses_usage.cache_read_tokens == 200
    assert responses_usage.audio_input_tokens == 350
    assert responses_usage.cached_audio_input_tokens == 50


def test_pricing_input_audio_default_and_validation() -> None:
    default_pricing = Pricing(prompt=1e-6, completion=2e-6)
    assert default_pricing.input_audio == 0.0
    assert has_usable_pricing(default_pricing)

    bad_neg = Pricing(prompt=1e-6, completion=2e-6, input_audio=-1e-6)
    assert not has_usable_pricing(bad_neg)

    bad_nan = Pricing(prompt=1e-6, completion=2e-6, input_audio=math.nan)
    assert not has_usable_pricing(bad_nan)


@pytest.mark.asyncio
async def test_audio_input_tokens_billed_at_input_audio_rate_without_double_charging_cached() -> (
    None
):
    # prompt = $1e-6 -> 2 msats/tok
    # completion = $2e-6 -> 4 msats/tok
    # input_cache_read = $5e-7 -> 1 msat/tok
    # input_audio = $1e-5 -> 20 msats/tok
    model = _make_model(
        prompt=1e-6,
        completion=2e-6,
        input_cache_read=5e-7,
        input_audio=1e-5,
    )
    response = {
        "model": model.id,
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "prompt_tokens_details": {
                "cached_tokens": 300,
                "audio_tokens": 400,
                "cached_tokens_details": {"audio_tokens": 100},
            },
        },
    }
    cost = await calculate_cost(response, max_cost=100_000, model_obj=model)

    assert isinstance(cost, CostData)
    # Uncached input = 700 tokens:
    #   uncached audio = 400 - 100 = 300 tokens @ 20 msats/tok = 6_000 msats
    #   uncached text  = 700 - 300 = 400 tokens @  2 msats/tok =   800 msats
    # Cache read = 300 tokens @ 1 msat/tok = 300 msats
    # Output = 100 tokens @ 4 msats/tok = 400 msats
    assert cost.input_tokens == 700
    assert cost.cache_read_input_tokens == 300
    assert cost.cache_read_msats == 300
    assert cost.output_msats == 400
    assert cost.total_msats == 6_000 + 800 + 300 + 400
    assert cost.input_msats + cost.output_msats == cost.total_msats


@pytest.mark.asyncio
async def test_audio_input_rate_defaults_to_prompt_rate_when_zero() -> None:
    model = _make_model(
        prompt=1e-6,  # 2 msats/tok
        completion=2e-6,  # 4 msats/tok
        input_audio=0.0,  # default -> falls back to prompt rate
    )
    response = {
        "model": model.id,
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "prompt_tokens_details": {"audio_tokens": 600},
        },
    }
    cost = await calculate_cost(response, max_cost=100_000, model_obj=model)

    assert isinstance(cost, CostData)
    # All 1000 prompt tokens billed at 2 msats/tok + 100 completion @ 4 = 2_400 msats
    assert cost.total_msats == 2_000 + 400


@pytest.mark.asyncio
async def test_audio_input_tokens_clamped_on_inconsistent_upstream_counts() -> None:
    model = _make_model(
        prompt=1e-6,  # 2 msats/tok
        completion=2e-6,  # 4 msats/tok
        input_audio=1e-5,  # 20 msats/tok
    )
    # Upstream reports audio_tokens > prompt_tokens; must not produce negative text tokens
    response = {
        "model": model.id,
        "usage": {
            "prompt_tokens": 200,
            "completion_tokens": 10,
            "prompt_tokens_details": {"audio_tokens": 500},
        },
    }
    cost = await calculate_cost(response, max_cost=100_000, model_obj=model)

    assert isinstance(cost, CostData)
    # Clamped to 200 audio tokens @ 20 msats + 0 text + 10 output @ 4 = 4_040 msats
    assert cost.total_msats == 4_000 + 40


@pytest.mark.asyncio
async def test_audio_input_rate_scales_with_usage_multipliers() -> None:
    model = _make_model(
        prompt=1e-6,  # 2 msats/tok
        completion=2e-6,  # 4 msats/tok
        input_audio=1e-5,  # 20 msats/tok
        usage_multipliers={"speed": {"fast": 2.0}},
    )
    response = {
        "model": model.id,
        "usage": {
            "input_tokens": 500,
            "output_tokens": 100,
            "speed": "fast",
            "input_tokens_details": {"audio_tokens": 200, "cached_tokens": 0},
        },
    }
    cost = await calculate_cost(response, max_cost=100_000, model_obj=model)

    assert isinstance(cost, CostData)
    # Base: 300*2 + 200*20 + 100*4 = 600 + 4000 + 400 = 5000; 2x multiplier = 10_000
    assert cost.total_msats == 10_000
