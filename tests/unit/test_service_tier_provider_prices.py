"""Each provider's ``service_tier`` is billed at that provider's own price."""

from __future__ import annotations

import json

import litellm
import pytest

from routstr.algorithm import create_model_mappings
from routstr.core.settings import settings
from routstr.payment.cost_calculation import CostData, calculate_cost
from routstr.payment.helpers import calculate_discounted_max_cost
from routstr.payment.models import Architecture, Model, Pricing
from routstr.upstream.azure import AzureUpstreamProvider
from routstr.upstream.base import (
    BaseUpstreamProvider,
    _billing_response_with_service_tier,
)
from routstr.upstream.deepseek import DeepSeekUpstreamProvider
from routstr.upstream.fireworks import FireworksUpstreamProvider
from routstr.upstream.gemini import GeminiUpstreamProvider
from routstr.upstream.openai import OpenAIUpstreamProvider
from routstr.upstream.openrouter import OpenRouterUpstreamProvider
from routstr.upstream.xai import XAIUpstreamProvider

FIELDS = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
)
# Ratios LiteLLM listed on 2026-12-27. The bare Gemini id is Vertex's entry,
# which has no flex price for cached tokens; Google charges them in full.
LISTED: dict[str, dict[str, tuple[float | None, ...]]] = {
    "gemini-3-flash-preview": {"flex": (0.5, 0.5, None)},
    "gemini/gemini-3-flash-preview": {
        "priority": (1.8, 1.8, 1.8),
        "flex": (0.5, 0.5, 1.0),
    },
    "gemini/gemini-helium": {"priority": (1.8, 1.8, 1.8), "flex": (0.5, 0.5, 0.5)},
    # As LiteLLM lists gemini-2.5-pro: priority at the standard rate.
    "gemini/gemini-flat-priority": {"priority": (1.0, 1.0, None)},
    "azure/gpt-5.1-codex-mini-2025-11-13": {"priority": (1.8, 1.8, 1.8)},
    "gpt-5.4": {"priority": (2.0, 2.0, 2.0), "flex": (0.5, 0.5, 0.5)},
    "fireworks_ai/accounts/fireworks/models/kimi-k2p6": {"priority": (1.58, 1.5, 1.38)},
    "deepseek/deepseek-chat": {},
}
FIREWORKS_KIMI = "accounts/fireworks/models/kimi-k2p6"


@pytest.fixture(autouse=True)
def prices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(settings, "tolerance_percentage", 0)
    monkeypatch.setattr(settings, "min_request_msat", 1)
    monkeypatch.setattr(
        "routstr.payment.cost_calculation.sats_usd_price", lambda: 0.001
    )
    for key, tiers in LISTED.items():
        entry = dict.fromkeys(FIELDS, 1e-6)
        for tier, ratios in tiers.items():
            for field, ratio in zip(FIELDS, ratios):
                if ratio is not None:
                    entry[f"{field}_{tier}"] = ratio * 1e-6
        monkeypatch.setitem(litellm.model_cost, key, entry)


def azure() -> AzureUpstreamProvider:
    return AzureUpstreamProvider(
        base_url="https://example.openai.azure.com",
        api_key="k",
        api_version="2024-10-21",
    )


def routed(provider: BaseUpstreamProvider, model_id: str) -> Model:
    """The model as a request gets it: discovered, mapped and copied."""
    price = Pricing(
        prompt=0.001,
        completion=0.001,
        input_cache_read=0.001,
        max_prompt_cost=50.0,
        max_completion_cost=40.0,
        max_cost=90.0,
    )
    model = Model(
        id=model_id,
        name=model_id,
        created=0,
        description="",
        context_length=50_000,
        architecture=Architecture(
            modality="text->text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="",
            instruct_type=None,
        ),
        pricing=price,
        sats_pricing=price,
    )
    provider._models_cache = [model]
    _, provider_map, _ = create_model_mappings(
        [provider], overrides_by_key={}, disabled_model_keys=set()
    )
    return provider_map[model_id.lower()][0][0].copy(update={"enabled": True})


async def msats(model: Model, tier: str, usage: dict[str, object]) -> int:
    cost = await calculate_cost(
        {"model": model.id, "service_tier": tier, "usage": usage}, 10**9, model
    )
    assert isinstance(cost, CostData)
    return cost.total_msats


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "model_id", "tier", "ratios"),
    [
        (
            GeminiUpstreamProvider("k"),
            "google/gemini-3-flash-preview",
            "flex",
            (0.5, 0.5, 1.0),
        ),
        (
            GeminiUpstreamProvider("k"),
            "google/gemini-helium",
            "priority",
            (1.8, 1.8, 1.8),
        ),
        (
            azure(),
            "gpt-5.1-codex-mini-2025-11-13",
            "priority",
            (1.8, 1.8, 1.8),
        ),
        (
            FireworksUpstreamProvider("k"),
            FIREWORKS_KIMI,
            "priority",
            (1.58, 1.5, 1.38),
        ),
        (OpenAIUpstreamProvider("k"), "openai/gpt-5.4", "priority", (2.0, 2.0, 2.0)),
        (XAIUpstreamProvider("k"), "x-ai/grok-4.7", "priority", (2.0, 2.0, 2.0)),
    ],
)
async def test_each_rate_is_billed_at_the_providers_own_price(
    provider: BaseUpstreamProvider,
    model_id: str,
    tier: str,
    ratios: tuple[float, float, float],
) -> None:
    model = routed(provider, model_id)
    charged = (
        await msats(model, tier, {"prompt_tokens": 1000, "completion_tokens": 0}),
        await msats(model, tier, {"prompt_tokens": 0, "completion_tokens": 1000}),
        await msats(
            model,
            tier,
            {
                "prompt_tokens": 1000,
                "completion_tokens": 0,
                "prompt_tokens_details": {"cached_tokens": 1000},
            },
        ),
    )
    assert charged == tuple(round(1000 * ratio) for ratio in ratios)


def _sent_tier(provider: BaseUpstreamProvider, model: Model, api: str) -> object:
    if api == "chat":
        body = {"model": model.id, "messages": [], "service_tier": "priority"}
        sent = provider.prepare_request_body(json.dumps(body).encode(), model)
    else:
        body = {"model": model.id, "input": "hi", "service_tier": "priority"}
        sent = provider.prepare_responses_request_body(json.dumps(body).encode(), model)
    assert sent is not None
    return json.loads(sent).get("service_tier")


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize(
    ("provider", "model_id", "sent"),
    [
        (GeminiUpstreamProvider("k"), "google/gemini-helium", "priority"),
        (GeminiUpstreamProvider("k"), "google/gemini-flat-priority", None),
        (XAIUpstreamProvider("k"), "x-ai/grok-4.7", "priority"),
        (FireworksUpstreamProvider("k"), FIREWORKS_KIMI, "priority"),
        (FireworksUpstreamProvider("k"), "accounts/fireworks/models/unlisted", None),
        (DeepSeekUpstreamProvider("k"), "deepseek/deepseek-chat", None),
        # OpenAI runs a request without a tier at the project's default.
        (OpenAIUpstreamProvider("k"), "openai/unlisted-model", "default"),
        # Bills its own USD cost, so no price is needed here.
        (OpenRouterUpstreamProvider("k"), "vendor/unlisted-model", "priority"),
    ],
)
def test_priority_is_forwarded_only_when_it_can_be_billed(
    provider: BaseUpstreamProvider, model_id: str, sent: str | None, api: str
) -> None:
    assert _sent_tier(provider, routed(provider, model_id), api) == sent


@pytest.mark.asyncio
async def test_stripped_priority_is_held_and_billed_as_standard() -> None:
    provider = DeepSeekUpstreamProvider("k")
    model = routed(provider, "deepseek/deepseek-chat")

    async def hold(tier: str) -> int:
        body = {"model": model.id, "messages": [], "service_tier": tier}
        return await calculate_discounted_max_cost(
            90_000, body, model, "v1/chat/completions", upstream=provider
        )

    # The two names have the same length, so the prompt estimates match.
    assert await hold("priority") == await hold("standard")
    # Chat settlement is given the client's original body.
    billed = _billing_response_with_service_tier(
        {"usage": {}},
        upstream=provider,
        request_body=json.dumps({"service_tier": "priority"}).encode(),
        model_obj=model,
    )
    assert "service_tier" not in billed


def test_cost_key_survives_copies_but_is_not_published() -> None:
    model = routed(GeminiUpstreamProvider("k"), "google/gemini-helium")
    assert model.litellm_cost_key == "gemini/gemini-helium"
    assert "litellm_cost_key" not in model.dict()
