"""Unit tests for ``service_tier`` request sanitization, reservation, and settlement."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest

from routstr.core.db import ApiKey
from routstr.core.settings import settings
from routstr.payment.cost_calculation import CostData, calculate_cost
from routstr.payment.helpers import calculate_discounted_max_cost
from routstr.payment.models import Architecture, Model, Pricing
from routstr.payment.usage import normalize_usage
from routstr.payment.usage_multipliers import (
    BASELINE_VALUES,
    PUBLISHED_MULTIPLIERS,
    is_billable_service_tier,
    pricing_dimensions,
    response_pricing_dimensions,
    sanitize_request_service_tier,
    usage_multiplier,
)
from routstr.upstream.azure import AzureUpstreamProvider
from routstr.upstream.base import (
    BaseUpstreamProvider,
    _billing_response_with_service_tier,
)
from routstr.upstream.fireworks import FireworksUpstreamProvider
from routstr.upstream.gemini import GeminiUpstreamProvider
from routstr.upstream.openai import OpenAIUpstreamProvider


def _make_model(
    model_id: str = "openai/gpt-5.5",
    *,
    prompt: float = 0.001,
    completion: float = 0.002,
    cache_read: float = 0.0001,
    cache_write: float = 0.00125,
    web_search: float = 0.0,
    max_prompt_cost: float = 50.0,
    max_completion_cost: float = 40.0,
    usage_multipliers: dict[str, dict[str, float]] | None = None,
) -> Model:
    pricing = Pricing(
        prompt=prompt,
        completion=completion,
        input_cache_read=cache_read,
        input_cache_write=cache_write,
        web_search=web_search,
        max_prompt_cost=max_prompt_cost,
        max_completion_cost=max_completion_cost,
        max_cost=max_prompt_cost + max_completion_cost,
    )
    return Model(
        id=model_id,
        name=model_id,
        created=1_700_000_000,
        description="test model",
        context_length=50_000,
        architecture=Architecture(
            modality="text->text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="o200k_base",
            instruct_type=None,
        ),
        pricing=pricing,
        sats_pricing=pricing,
        usage_multipliers=usage_multipliers,
    )


@pytest.fixture
def patched_pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(settings, "tolerance_percentage", 0)
    monkeypatch.setattr(settings, "min_request_msat", 1)
    monkeypatch.setattr(
        "routstr.payment.cost_calculation.sats_usd_price", lambda: 0.001
    )


# ---------------------------------------------------------------------------
# Usage multiplier primitives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tier", sorted(BASELINE_VALUES["service_tier"]))
def test_baseline_service_tiers_have_unit_multiplier(tier: str) -> None:
    assert is_billable_service_tier(tier) is True
    assert usage_multiplier(None, {"service_tier": tier}) == 1.0


def test_priority_service_tier_uses_published_floor_and_allows_higher_override() -> (
    None
):
    floor = PUBLISHED_MULTIPLIERS["service_tier"]["priority"]
    assert floor == 2.5
    assert usage_multiplier(None, {"service_tier": "priority"}) == 2.5
    assert usage_multiplier(None, {"service_tier": "  PRIORITY  "}) == 2.5
    # Model data cannot lower the published floor.
    assert (
        usage_multiplier(
            {"service_tier": {"priority": 1.8}}, {"service_tier": "priority"}
        )
        == 2.5
    )
    # Model data above the floor raises it.
    assert (
        usage_multiplier(
            {"service_tier": {"priority": 3.0}}, {"service_tier": "priority"}
        )
        == 3.0
    )


def test_service_tier_composes_with_other_pricing_dimensions() -> None:
    assert usage_multiplier(
        None,
        {"service_tier": "priority", "speed": "fast", "inference_geo": "us"},
    ) == pytest.approx(2.5 * 2.0 * 1.1)


@pytest.mark.parametrize("bad_rate", [0.0, -2.0, float("nan"), float("inf"), True])
def test_invalid_model_multiplier_values_are_ignored(bad_rate: float) -> None:
    multipliers = {"service_tier": {"custom": bad_rate}}
    model = _make_model()
    model.usage_multipliers = multipliers  # assigned, so pydantic does not coerce
    assert is_billable_service_tier("custom", model) is False
    assert usage_multiplier(multipliers, {"service_tier": "custom"}, warn=False) == 1.0


def test_response_pricing_dimensions_extracts_envelope_and_usage() -> None:
    # OpenAI top-level service_tier.
    assert response_pricing_dimensions(
        {
            "model": "gpt-5.4",
            "service_tier": "priority",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
    ) == {"service_tier": "priority"}

    # OpenAI streaming Responses API nested under ``response``.
    assert response_pricing_dimensions(
        {
            "type": "response.completed",
            "response": {
                "model": "gpt-5.4",
                "service_tier": "PRIORITY",
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        }
    ) == {"service_tier": "priority"}

    # ``usage`` takes precedence over outer envelope; top-level ``speed`` is ignored.
    assert response_pricing_dimensions(
        {
            "service_tier": "priority",
            "speed": "fast",
            "usage": {"service_tier": "standard", "inference_geo": "us"},
        }
    ) == {"service_tier": "standard", "inference_geo": "us"}


def test_normalize_usage_captures_service_tier() -> None:
    normalized = normalize_usage(
        {"input_tokens": 100, "output_tokens": 50, "service_tier": "Priority"}
    )
    assert normalized is not None
    assert normalized.pricing_dimensions == {"service_tier": "priority"}


def test_pricing_dimensions_trims_and_lowercases() -> None:
    assert pricing_dimensions({"service_tier": " Priority "}) == {
        "service_tier": "priority"
    }
    assert pricing_dimensions({"service_tier": "   "}) == {}


# ---------------------------------------------------------------------------
# Request sanitization across providers and endpoints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tier",
    ["auto", "default", "standard", "standard_only", "scale", "flex", "priority"],
)
def test_prepare_request_body_keeps_known_service_tiers(tier: str) -> None:
    provider = BaseUpstreamProvider(base_url="https://x.example", api_key="k")
    model = _make_model("openai/gpt-5.4")
    raw = json.dumps(
        {
            "model": "openai/gpt-5.4",
            "messages": [{"role": "user", "content": "hi"}],
            "service_tier": tier,
        }
    ).encode()

    prepared = provider.prepare_request_body(raw, model)
    assert prepared is not None
    data = json.loads(prepared)
    assert data["service_tier"] == tier


def test_prepare_request_body_normalizes_mixed_case_priority() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com",
        api_key="test-key",
        api_version="2024-10-21",
    )
    model = _make_model("azure/gpt-5.4")
    raw = json.dumps(
        {
            "model": "azure/gpt-5.4",
            "messages": [{"role": "user", "content": "hi"}],
            "service_tier": " PRIORITY ",
        }
    ).encode()

    prepared = provider.prepare_request_body(raw, model)
    assert prepared is not None
    assert json.loads(prepared)["service_tier"] == "priority"


@pytest.mark.parametrize(
    "unknown_tier",
    ["turbo", "dedicated", "ultrafast", "", "   ", None, 123, {"id": "p"}],
)
@pytest.mark.parametrize(
    "provider",
    [
        BaseUpstreamProvider(base_url="https://x.example", api_key="k"),
        AzureUpstreamProvider(
            base_url="https://example.openai.azure.com",
            api_key="k",
            api_version="2024-10-21",
        ),
        FireworksUpstreamProvider(api_key="k"),
        GeminiUpstreamProvider(api_key="k"),
    ],
)
def test_prepare_request_body_strips_unpriced_service_tier(
    provider: BaseUpstreamProvider, unknown_tier: object
) -> None:
    model = _make_model("gpt-5.4")
    raw = json.dumps(
        {
            "model": "gpt-5.4",
            "messages": [{"role": "user", "content": "hi"}],
            "service_tier": unknown_tier,
        }
    ).encode()

    prepared = provider.prepare_request_body(raw, model)
    assert prepared is not None
    data = json.loads(prepared)
    assert "service_tier" not in data


@pytest.mark.parametrize("unknown_tier", ["turbo", "ultrafast", "", None, 42])
def test_prepare_responses_request_body_strips_unpriced_service_tier(
    unknown_tier: object,
) -> None:
    provider = BaseUpstreamProvider(base_url="https://x.example", api_key="k")
    model = _make_model("openai/gpt-5.4")
    raw = json.dumps(
        {
            "model": "openai/gpt-5.4",
            "input": "hello",
            "service_tier": unknown_tier,
        }
    ).encode()

    prepared = provider.prepare_responses_request_body(raw, model)
    assert prepared is not None
    data = json.loads(prepared)
    assert "service_tier" not in data


def test_prepare_responses_request_body_keeps_priority_and_custom_priced_tier() -> None:
    provider = OpenAIUpstreamProvider(api_key="k")
    model = _make_model(
        "openai/gpt-5.4", usage_multipliers={"service_tier": {"dedicated": 3.0}}
    )
    for tier in ("priority", "dedicated"):
        raw = json.dumps(
            {"model": "openai/gpt-5.4", "input": "hello", "service_tier": tier}
        ).encode()
        prepared = provider.prepare_responses_request_body(raw, model)
        assert prepared is not None
        assert json.loads(prepared)["service_tier"] == tier


def test_sanitize_request_service_tier_is_noop_when_absent() -> None:
    body: dict[str, object] = {"model": "gpt-5.4"}
    assert sanitize_request_service_tier(body) is False
    assert body == {"model": "gpt-5.4"}


# ---------------------------------------------------------------------------
# Reservation scaling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["auto", "default", "standard", "scale", "turbo"])
async def test_reservation_baseline_and_stripped_tiers_stay_at_base(
    patched_pricing: None, tier: str
) -> None:
    model = _make_model()
    base_body = {
        "model": model.id,
        "prompt": list(range(1_000)),
        "max_tokens": 2_000,
    }
    # Use a same-length dummy key/value so prompt-token estimates match identically.
    control_body = {**base_body, "control_tier": "x" * len(tier)}
    base_hold = await calculate_discounted_max_cost(
        90_000, control_body, model, path="v1/completions"
    )
    tier_hold = await calculate_discounted_max_cost(
        90_000, {**base_body, "service_tier": tier}, model, path="v1/completions"
    )
    assert tier_hold == base_hold
    assert tier_hold > 1_000


@pytest.mark.asyncio
async def test_reservation_priority_scales_tokens_by_floor_and_excludes_web_search(
    patched_pricing: None,
) -> None:
    model = _make_model(web_search=0.05)  # 50 msats per search
    base_body = {
        "model": model.id,
        "prompt": list(range(1_000)),
        "max_tokens": 2_000,
        "tools": [{"type": "web_search", "max_uses": 2}],
    }
    # "standard" and "priority" have equal length so prompt-token estimates match exactly.
    standard_with_search = await calculate_discounted_max_cost(
        90_000,
        {**base_body, "service_tier": "standard"},
        model,
        path="v1/completions",
    )
    priority_with_search = await calculate_discounted_max_cost(
        90_000,
        {**base_body, "service_tier": "priority"},
        model,
        path="v1/completions",
    )
    # 2 web searches = 100 msats (unscaled); token portion scales by 2.5x.
    standard_tokens = standard_with_search - 100
    assert standard_tokens > 1_000
    assert priority_with_search == int(-(-standard_tokens * 2.5 // 1)) + 100


@pytest.mark.asyncio
async def test_reservation_priority_scales_without_sats_pricing(
    patched_pricing: None,
) -> None:
    model = _make_model()
    model.sats_pricing = None

    base = await calculate_discounted_max_cost(10_000, {"model": model.id}, model)
    priority = await calculate_discounted_max_cost(
        10_000, {"model": model.id, "service_tier": "priority"}, model
    )
    assert base == 10_000
    assert priority == 25_000


# ---------------------------------------------------------------------------
# Settlement via calculate_cost
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response_patch", "usage_patch", "expected_msats"),
    [
        ({}, {}, 500),
        ({"service_tier": "auto"}, {}, 500),
        ({"service_tier": "default"}, {}, 500),
        ({"service_tier": "standard"}, {}, 500),
        ({"service_tier": "scale"}, {}, 500),
        # OpenAI / Azure put service_tier at top level of response JSON.
        ({"service_tier": "priority"}, {}, 1250),
        ({"service_tier": "PRIORITY"}, {}, 1250),
        # Anthropic puts service_tier inside usage.
        ({}, {"service_tier": "priority"}, 1250),
        # usage.service_tier overrides top-level when both are present.
        ({"service_tier": "priority"}, {"service_tier": "standard"}, 500),
        ({"service_tier": "default"}, {"service_tier": "priority"}, 1250),
    ],
)
async def test_calculate_cost_prices_service_tier(
    patched_pricing: None,
    response_patch: dict,
    usage_patch: dict,
    expected_msats: int,
) -> None:
    model = _make_model()
    # Base cost: 300 * 1 + 100 * 2 = 500 msats.
    response = {
        "model": model.id,
        **response_patch,
        "usage": {
            "prompt_tokens": 300,
            "completion_tokens": 100,
            **usage_patch,
        },
    }

    result = await calculate_cost(response, max_cost=100_000, model_obj=model)
    assert isinstance(result, CostData)
    assert result.total_msats == expected_msats


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_id", "tier", "expected_msats"),
    [
        # Priority costs a different multiple per model (LiteLLM cost map).
        ("openai/gpt-5.5", "priority", 1250),
        ("openai/gpt-5.4", "priority", 1000),
        ("openai/gpt-4.1", "priority", 875),
        # OpenAI renamed priority to fast; both spellings cost the same.
        ("openai/gpt-5.4", "fast", 1000),
        # An implausible cost-map entry falls back to the published multiplier.
        ("openai/gpt-5-nano", "priority", 1250),
        ("openai/unlisted-model", "priority", 1250),
        ("openai/gpt-5.4", "flex", 250),
        ("openai/unlisted-model", "flex", 500),
        # Anthropic's Priority Tier is prepaid capacity, not a surcharge.
        ("anthropic/claude-sonnet-4.5", "priority", 500),
    ],
)
async def test_calculate_cost_uses_the_served_models_tier_price(
    patched_pricing: None, model_id: str, tier: str, expected_msats: int
) -> None:
    model = _make_model(model_id)
    result = await calculate_cost(
        {
            "model": model_id,
            "service_tier": tier,
            "usage": {"prompt_tokens": 300, "completion_tokens": 100},
        },
        max_cost=100_000,
        model_obj=model,
    )
    assert isinstance(result, CostData)
    assert result.total_msats == expected_msats


@pytest.mark.asyncio
async def test_calculate_cost_model_multiplier_beats_the_default(
    patched_pricing: None,
) -> None:
    model = _make_model(usage_multipliers={"service_tier": {"priority": 1.5}})
    result = await calculate_cost(
        {
            "model": model.id,
            "service_tier": "priority",
            "usage": {"prompt_tokens": 300, "completion_tokens": 100},
        },
        max_cost=100_000,
        model_obj=model,
    )
    assert isinstance(result, CostData)
    assert result.total_msats == 750


@pytest.mark.asyncio
async def test_reservation_covers_fast_and_never_discounts_flex(
    patched_pricing: None,
) -> None:
    model = _make_model(usage_multipliers={"service_tier": {"flex": 0.5}})
    holds = {
        tier: await calculate_discounted_max_cost(
            90_000,
            {
                "model": model.id,
                "prompt": list(range(1_000)),
                "max_tokens": 2_000,
                "service_tier": tier,
                "pad": "x" * (10 - len(tier)),
            },
            model,
            path="v1/completions",
        )
        for tier in ("default", "flex", "fast", "priority")
    }
    assert holds["flex"] == holds["default"]
    assert holds["fast"] == holds["priority"] == holds["default"] * 2.5


def test_unreported_flex_is_not_discounted_but_unreported_priority_is_charged() -> None:
    def tier_billed(requested: str, model_id: str) -> object:
        return _billing_response_with_service_tier(
            {"usage": {}},
            upstream=BaseUpstreamProvider(
                base_url="https://api.openai.com/v1", api_key="k"
            ),
            request_body=json.dumps({"service_tier": requested}).encode(),
            model_obj=_make_model(model_id),
        ).get("service_tier")

    assert tier_billed("flex", "openai/gpt-5.4") is None
    assert tier_billed("priority", "openai/gpt-5.4") == "priority"
    # Stripped before forwarding, so the request ran at the standard rate.
    assert tier_billed("priority", "openai/unlisted-model") is None


def test_fast_is_forwarded_as_priority() -> None:
    body: dict[str, object] = {"service_tier": "fast"}
    assert sanitize_request_service_tier(body, _make_model("openai/gpt-5.4")) is True
    assert body == {"service_tier": "priority"}
    # Anthropic's ``speed`` is a different dimension and keeps its spelling.
    assert pricing_dimensions({"speed": "fast"}) == {"speed": "fast"}


@pytest.mark.asyncio
async def test_calculate_cost_priority_scales_cache_rates_not_web_search(
    patched_pricing: None,
) -> None:
    model = _make_model(web_search=0.01)  # 10 msats per search
    response = {
        "model": model.id,
        "service_tier": "priority",
        "usage": {
            "input_tokens": 300,
            "output_tokens": 100,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 400,
            "server_tool_use": {"web_search_requests": 1},
        },
    }

    result = await calculate_cost(response, max_cost=100_000, model_obj=model)
    assert isinstance(result, CostData)
    # Base tokens: 300 + 200 + 100 + 500 = 1100 msats; x2.5 = 2750 msats + 10 search.
    assert result.total_msats == 2760


@pytest.mark.asyncio
async def test_calculate_cost_does_not_double_multiply_upstream_reported_usd(
    patched_pricing: None,
) -> None:
    model = _make_model()
    base = {
        "model": model.id,
        "service_tier": "default",
        "usage": {"prompt_tokens": 300, "completion_tokens": 100, "cost": 0.0025},
    }
    priority = {**base, "service_tier": "priority"}

    base_cost = await calculate_cost(
        base, max_cost=10**7, model_obj=model, provider_fee=1.0
    )
    priority_cost = await calculate_cost(
        priority, max_cost=10**7, model_obj=model, provider_fee=1.0
    )
    assert isinstance(base_cost, CostData) and isinstance(priority_cost, CostData)
    assert priority_cost.total_msats == base_cost.total_msats > 0


# ---------------------------------------------------------------------------
# Upstream response handlers (streaming, non-streaming, headers, X-Cashu)
# ---------------------------------------------------------------------------


def _mock_session_context(key: ApiKey) -> MagicMock:
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.refresh = AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=None)
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunk_tiers", "req_tier", "expected_tier"),
    [
        # Top-level service_tier only on an earlier chunk, omitted on final usage chunk.
        (("priority", None), "priority", "priority"),
        # Top-level service_tier on final usage chunk.
        ((None, "priority"), "priority", "priority"),
        # OpenAI downgraded priority -> default: served tier wins.
        (("default", "default"), "priority", "default"),
        # Fireworks never echoes service_tier: falls back to forwarded request tier.
        ((None, None), "priority", "priority"),
        # Unknown request tier was stripped before forwarding: no fallback.
        ((None, None), "turbo", None),
    ],
)
async def test_streaming_chat_completion_propagates_service_tier(
    chunk_tiers: tuple[str | None, str | None],
    req_tier: str | None,
    expected_tier: str | None,
) -> None:
    provider = OpenAIUpstreamProvider(api_key="test-key")
    model = _make_model()
    t0, t1 = chunk_tiers

    chunk0: dict[str, object] = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "model": "gpt-5.4",
        "choices": [{"index": 0, "delta": {"content": "hello"}}],
    }
    if t0 is not None:
        chunk0["service_tier"] = t0

    chunk1: dict[str, object] = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "model": "gpt-5.4",
        "choices": [],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }
    if t1 is not None:
        chunk1["service_tier"] = t1

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield f"data: {json.dumps(chunk0)}\n\n".encode()
        yield f"data: {json.dumps(chunk1)}\n\n".encode()
        yield b"data: [DONE]\n\n"

    upstream_response = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
    )
    upstream_response.aiter_bytes = aiter_bytes

    key = MagicMock(spec=ApiKey)
    key.hashed_key = "stream-chat-tier"
    key.balance = 50_000
    captured: dict[str, object] = {}

    async def fake_adjust(
        fresh_key: object, data: dict, *args: object, **kwargs: object
    ) -> dict:
        captured.update(data)
        return {"total_msats": 0, "total_usd": 0.0}

    req_body = json.dumps(
        {
            "model": model.id,
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            **({"service_tier": req_tier} if req_tier is not None else {}),
        }
    ).encode()

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", fake_adjust),
        patch(
            "routstr.upstream.base.create_session",
            return_value=_mock_session_context(key),
        ),
    ):
        resp = await provider.handle_streaming_chat_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=5_000,
            model_obj=model,
            reservation_snapshot=MagicMock(),
            request_body=req_body,
        )
        async for _ in resp.body_iterator:
            pass

    assert captured.get("service_tier") == expected_tier


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header_tier", "req_tier", "expected_tier"),
    [
        ("priority", "priority", "priority"),
        # Gemini downgraded priority -> standard via response header: header wins.
        ("standard", "priority", "standard"),
        # Fireworks omits body and header: falls back to request priority.
        (None, "priority", "priority"),
    ],
)
async def test_non_streaming_chat_respects_header_and_request_fallback_without_mutating_client_json(
    header_tier: str | None,
    req_tier: str,
    expected_tier: str,
) -> None:
    provider = GeminiUpstreamProvider(api_key="test-key")
    model = _make_model("gemini/gemini-3-pro-preview")
    body_payload = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "gemini-3-pro-preview",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }
    headers = {"content-type": "application/json"}
    if header_tier is not None:
        headers["x-gemini-service-tier"] = header_tier

    upstream_response = httpx.Response(
        200,
        headers=headers,
        content=json.dumps(body_payload).encode(),
    )

    key = MagicMock(spec=ApiKey)
    key.hashed_key = "nonstream-chat-tier"
    key.balance = 50_000
    session = MagicMock()
    session.refresh = AsyncMock()
    captured: dict[str, object] = {}

    async def fake_adjust(
        fresh_key: object, data: dict, *args: object, **kwargs: object
    ) -> dict:
        captured.update(data)
        return {
            "total_msats": 500,
            "input_msats": 250,
            "output_msats": 250,
            "total_usd": 0.0005,
        }

    req_body = json.dumps(
        {
            "model": model.id,
            "messages": [{"role": "user", "content": "hi"}],
            "service_tier": req_tier,
        }
    ).encode()

    with patch("routstr.upstream.base.adjust_payment_for_tokens", fake_adjust):
        resp = await provider.handle_non_streaming_chat_completion(
            response=upstream_response,
            key=key,
            session=session,
            deducted_max_cost=5_000,
            model_obj=model,
            request_body=req_body,
        )

    assert captured.get("service_tier") == expected_tier
    # Client-visible JSON must not have a synthetic service_tier injected.
    client_json = json.loads(resp.body)
    assert "service_tier" not in client_json


@pytest.mark.asyncio
async def test_streaming_responses_api_propagates_nested_service_tier() -> None:
    provider = OpenAIUpstreamProvider(api_key="test-key")
    model = _make_model()

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            b'event: response.completed\ndata: {"type":"response.completed",'
            b'"response":{"id":"resp_1","model":"gpt-5.4","service_tier":"priority",'
            b'"usage":{"input_tokens":300,"output_tokens":100}}}\n\n'
        )
        yield b"data: [DONE]\n\n"

    upstream_response = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
    )
    upstream_response.aiter_bytes = aiter_bytes

    key = MagicMock(spec=ApiKey)
    key.hashed_key = "stream-responses-tier"
    key.balance = 50_000
    captured: dict[str, object] = {}

    async def fake_adjust(
        fresh_key: object, data: dict, *args: object, **kwargs: object
    ) -> dict:
        captured.update(data)
        return {"total_msats": 1250, "total_usd": 0.00125}

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", fake_adjust),
        patch(
            "routstr.upstream.base.create_session",
            return_value=_mock_session_context(key),
        ),
    ):
        resp = await provider.handle_streaming_responses_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=5_000,
            model_obj=model,
            request_body=b'{"service_tier":"priority"}',
        )
        async for _ in resp.body_iterator:
            pass

    assert captured.get("service_tier") == "priority"


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["message_start", "message_delta"])
async def test_streaming_messages_keeps_service_tier_from_either_event(
    event: str,
) -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    start_tier = ',"service_tier":"priority"' if event == "message_start" else ""
    delta_tier = ',"service_tier":"priority"' if event == "message_delta" else ""

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            'event: message_start\ndata: {"type":"message_start","message":'
            '{"model":"claude-opus-4-6","usage":{"input_tokens":4,"output_tokens":1'
            f"{start_tier}}}}}}}\n\n"
        ).encode()
        yield (
            'event: message_delta\ndata: {"type":"message_delta","delta":{},'
            f'"usage":{{"output_tokens":9{delta_tier}}}}}\n\n'
        ).encode()
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    upstream_response = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
    )
    upstream_response.aiter_bytes = aiter_bytes
    key = MagicMock(spec=ApiKey)
    key.hashed_key = f"messages-tier-{event}"
    key.balance = 10_000
    captured: dict[str, object] = {}

    async def fake_adjust(
        fresh_key: object, data: dict, *args: object, **kwargs: object
    ) -> dict:
        captured.update(data)
        return {"total_msats": 0, "total_usd": 0.0}

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", fake_adjust),
        patch(
            "routstr.upstream.base.create_session",
            return_value=_mock_session_context(key),
        ),
    ):
        resp = await provider.handle_streaming_messages_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
        )
        async for _ in resp.body_iterator:
            pass

    assert captured.get("service_tier") == "priority"


@pytest.mark.asyncio
async def test_x_cashu_streaming_chat_and_responses_bill_priority_service_tier(
    patched_pricing: None,
) -> None:
    provider = OpenAIUpstreamProvider(api_key="test-key")
    model = _make_model()

    # 1. X-Cashu streaming chat completion: 300 prompt + 100 completion = 500 msats base -> 1250 priority.
    chat_sse = (
        'data: {"id":"chatcmpl-1","model":"gpt-5.4","service_tier":"priority",'
        '"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'
        'data: {"id":"chatcmpl-1","model":"gpt-5.4","choices":[],'
        '"usage":{"prompt_tokens":300,"completion_tokens":100}}\n\n'
        "data: [DONE]\n\n"
    )
    refund_mock = Mock()
    refund_mock.send = AsyncMock(return_value="cashuB_refund")

    chat_resp = await provider.handle_x_cashu_streaming_response(
        content_str=chat_sse,
        response=httpx.Response(200, headers={"content-type": "text/event-stream"}),
        amount=5_000,
        unit="msat",
        max_cost_for_model=5_000,
        model_obj=model,
        request_body=b'{"service_tier":"priority"}',
        _refund=refund_mock,
    )
    assert chat_resp.headers["X-Routstr-Cost-Msats"] == "1250"
    refund_mock.send.assert_awaited_once_with(3_750, "msat", None, request_id=None)

    # 2. X-Cashu streaming Responses API: nested response.service_tier = "priority".
    responses_sse = (
        'event: response.completed\ndata: {"type":"response.completed",'
        '"response":{"id":"resp_1","model":"gpt-5.4","service_tier":"priority",'
        '"usage":{"input_tokens":300,"output_tokens":100}}}\n\n'
        "data: [DONE]\n\n"
    )
    refund_mock_2 = Mock()
    refund_mock_2.send = AsyncMock(return_value="cashuB_refund_2")

    responses_resp = await provider.handle_x_cashu_streaming_responses_response(
        content_str=responses_sse,
        response=httpx.Response(200, headers={"content-type": "text/event-stream"}),
        amount=5_000,
        unit="msat",
        max_cost_for_model=5_000,
        model_obj=model,
        request_body=b'{"service_tier":"priority"}',
        _refund=refund_mock_2,
    )
    assert responses_resp.headers["X-Routstr-Cost-Msats"] == "1250"
    refund_mock_2.send.assert_awaited_once_with(3_750, "msat", None, request_id=None)


@pytest.mark.parametrize("key", ["service_tier", "service\\u005ftier"])
def test_repeated_service_tier_forwards_only_the_priced_one(key: str) -> None:
    provider = BaseUpstreamProvider(base_url="https://x.example", api_key="k")
    body = (
        f'{{"model":"openai/gpt-5.4","{key}":"priority","messages":[],'
        f'"{key}":"default"}}'
    ).encode()

    sent = provider.prepare_request_body(body, _make_model("openai/gpt-5.4"))

    assert sent is not None
    assert b"priority" not in sent
    assert json.loads(sent)["service_tier"] == "default"


@pytest.mark.parametrize(
    "header",
    [
        "x-amzn-bedrock-service-tier",
        "x-vertex-ai-llm-request-type",
        "x-vertex-ai-llm-shared-request-type",
    ],
)
def test_headers_that_select_a_tier_are_not_forwarded(header: str) -> None:
    provider = BaseUpstreamProvider(base_url="https://x.example", api_key="k")
    sent = provider.prepare_headers({header: "priority", "x-other": "1"})
    assert header not in sent
    assert sent["x-other"] == "1"


@pytest.mark.parametrize(
    ("requested", "sent"),
    [
        (None, "default"),
        ("auto", "default"),
        ("ultrafast", "default"),
        ("default", "default"),
        ("priority", "priority"),
        ("flex", "flex"),
    ],
)
def test_openai_runs_standard_unless_the_client_chose_a_tier(
    requested: str | None, sent: str
) -> None:
    provider = OpenAIUpstreamProvider(api_key="k")
    model = _make_model("openai/gpt-5.4")
    tier = {"service_tier": requested} if requested else {}

    chat = provider.prepare_request_body(
        json.dumps({"model": model.id, "messages": [], **tier}).encode(), model
    )
    responses = provider.prepare_responses_request_body(
        json.dumps({"model": model.id, "input": "hi", **tier}).encode(), model
    )

    assert chat is not None and responses is not None
    assert json.loads(chat)["service_tier"] == sent
    assert json.loads(responses)["service_tier"] == sent


def test_only_openai_chat_and_responses_get_an_explicit_tier() -> None:
    model = _make_model("openai/text-embedding-3-small")
    embeddings = json.dumps({"model": model.id, "input": "hi"}).encode()
    chat = json.dumps({"model": model.id, "messages": []}).encode()
    other = BaseUpstreamProvider(base_url="https://x.example", api_key="k")

    for provider, body in (
        (OpenAIUpstreamProvider(api_key="k"), embeddings),
        (other, chat),
    ):
        sent = provider.prepare_request_body(body, model)
        assert sent is not None
        assert "service_tier" not in json.loads(sent)


@pytest.mark.asyncio
async def test_openai_translated_messages_run_standard() -> None:
    model = _make_model("openai/gpt-5.4")
    body = {
        "model": model.id,
        "max_tokens": 5,
        "messages": [{"role": "user", "content": "hi"}],
        "service_tier": "priority",
    }
    with patch(
        "litellm.anthropic.messages.acreate", AsyncMock(return_value={})
    ) as acreate:
        await OpenAIUpstreamProvider(api_key="k")._dispatch_anthropic_messages(
            json.dumps(body).encode(), model
        )
    assert acreate.await_args is not None
    assert acreate.await_args.kwargs["service_tier"] == "default"
