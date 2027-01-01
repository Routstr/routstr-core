"""What each response handler charges for a ``service_tier``, in msats.

Only the upstream transport, the database session and the refund mint are
faked; the charge comes from the real ``calculate_cost``. The standard price of
the measured usage below (1,000 input, 500 output tokens) is 2,000 msats.
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncGenerator, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import pytest

from routstr.core.settings import settings
from routstr.payment.cost_calculation import CostData, calculate_cost
from routstr.payment.helpers import calculate_discounted_max_cost
from routstr.payment.models import Architecture, Model, Pricing
from routstr.upstream import base
from routstr.upstream.azure import AzureUpstreamProvider
from routstr.upstream.base import BaseUpstreamProvider
from routstr.upstream.fireworks import FireworksUpstreamProvider
from routstr.upstream.generic import GenericUpstreamProvider
from routstr.upstream.openai import OpenAIUpstreamProvider
from routstr.upstream.openrouter import OpenRouterUpstreamProvider

GPT = "openai/gpt-5.4"
STANDARD = 2000


@pytest.fixture(autouse=True)
def pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(settings, "tolerance_percentage", 0)
    monkeypatch.setattr(settings, "min_request_msat", 1)
    monkeypatch.setattr(
        "routstr.payment.cost_calculation.sats_usd_price", lambda: 0.001
    )
    standard = {
        "input_cost_per_token": 2e-6,
        "output_cost_per_token": 8e-6,
        "cache_read_input_token_cost": 2e-7,
    }
    listed: dict[str, dict[str, tuple[float, ...]]] = {
        "gpt-5.4": {"priority": (2, 2, 2), "flex": (0.5, 0.5, 0.52)},
        "gpt-5.5": {"priority": (2.5, 2.5, 2.5)},
        "gpt-4o": {"priority": (1.7, 1.7, 1.7)},
        "gemini-2.5-pro": {"flex": (0.5, 0.5, 1)},
    }
    for name, tiers in listed.items():
        entry = dict(standard)
        for tier, ratios in tiers.items():
            for (field, rate), ratio in zip(standard.items(), ratios):
                entry[f"{field}_{tier}"] = rate * ratio
        monkeypatch.setitem(litellm.model_cost, name, entry)


def make_model(model_id: str = GPT, alias: str | None = None) -> Model:
    price = Pricing(
        prompt=0.001,
        completion=0.002,
        input_cache_read=0.0001,
        max_prompt_cost=50.0,
        max_completion_cost=40.0,
        max_cost=90.0,
    )
    return Model(
        id=model_id,
        name=model_id,
        created=1_700_000_000,
        description="",
        context_length=50_000,
        architecture=Architecture(
            modality="text->text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="o200k_base",
            instruct_type=None,
        ),
        pricing=price,
        sats_pricing=price,
        forwarded_model_id=alias,
    )


def sse(*events: dict[str, Any]) -> list[bytes]:
    return [f"data: {json.dumps(event)}\n\n".encode() for event in events]


def chat_events(usage: dict | None, tiers: tuple, **last: Any) -> list[dict]:
    first, final = tiers
    return [
        {
            "model": GPT,
            "service_tier": first,
            "choices": [{"index": 0, "delta": {"content": "word " * 50}}],
        },
        {
            "model": GPT,
            "service_tier": final,
            "choices": [],
            **({"usage": usage} if usage else {}),
            **last,
        },
    ]


def responses_events(usage: dict | None, tiers: tuple, **last: Any) -> list[dict]:
    first, final = tiers
    return [
        {
            "type": "response.created",
            "response": {"model": GPT, "service_tier": first},
        },
        {"type": "response.output_text.delta", "delta": "word " * 50},
        {
            "type": "response.completed",
            "response": {
                "model": GPT,
                "service_tier": final,
                **({"usage": usage} if usage else {}),
                **last,
            },
        },
    ]


def messages_events(usage: dict | None, tiers: tuple, **last: Any) -> list[dict]:
    first, final = tiers
    start = {"input_tokens": 1000, "output_tokens": 1, "service_tier": first}
    delta = {"output_tokens": 500, "service_tier": final}
    return [
        {
            "type": "message_start",
            "message": {
                "model": GPT,
                **({"usage": start} if usage else {"service_tier": first}),
            },
        },
        {
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "word " * 50},
        },
        {
            "type": "message_delta",
            "delta": {},
            **({"usage": delta} if usage else {"service_tier": final}),
            **last,
        },
    ]


CHAT_USAGE = {"prompt_tokens": 1000, "completion_tokens": 500}
TOKEN_USAGE = {"input_tokens": 1000, "output_tokens": 500}
Events = Callable[..., list[dict]]
APIS: dict[str, tuple[Events, dict, str, str]] = {
    "chat": (chat_events, CHAT_USAGE, "chat_completion", "response"),
    "responses": (
        responses_events,
        TOKEN_USAGE,
        "responses_completion",
        "responses_response",
    ),
    "messages": (messages_events, TOKEN_USAGE, "messages_completion", "response"),
}


async def charge(
    api: str,
    payment: str,
    *,
    stream: bool,
    requested: str | None = None,
    served: tuple[str | None, str | None] = (None, None),
    measured: bool = True,
    disconnect: bool = False,
    model: Model | None = None,
    provider: BaseUpstreamProvider | None = None,
    **last: Any,
) -> int:
    """Run one handler over a faked upstream response and return its charge."""
    provider = provider or BaseUpstreamProvider(
        base_url="https://api.openai.com/v1", api_key="k", provider_fee=1.0
    )
    model = model or make_model()
    make_events, usage, bearer_name, x_cashu_name = APIS[api]
    kind = "streaming" if stream else "non_streaming"
    request = {
        "model": model.id,
        **({"input": "hi"} if api == "responses" else {}),
        "messages": [{"role": "user", "content": "hello " * 200}],
        **({"service_tier": requested} if requested else {}),
    }
    if stream:
        chunks = sse(*make_events(usage if measured else None, served, **last))
        content_type = "text/event-stream"
    else:
        body = {
            "model": GPT,
            "service_tier": served[1],
            "choices": [{"message": {"content": "word " * 50}}],
            **({"usage": usage} if measured else {}),
            **last,
        }
        chunks = [json.dumps(body).encode()]
        content_type = "application/json"
    kwargs: dict[str, Any] = {
        "model_obj": model,
        "request_body": json.dumps(request).encode(),
    }

    if payment == "x-cashu":
        refund = MagicMock(send=AsyncMock(return_value="cashuB_refund"))
        handler = getattr(provider, f"handle_x_cashu_{kind}_{x_cashu_name}")
        await handler(
            content_str=b"".join(chunks).decode(),
            response=httpx.Response(200, headers={"content-type": content_type}),
            amount=10**6,
            unit="msat",
            max_cost_for_model=10**6,
            _refund=refund,
            **kwargs,
        )
        return 10**6 - refund.send.await_args.args[0]

    charges: list[int] = []

    async def settle(
        key: object, data: dict, session: object, held: int, *args: Any, **_: Any
    ) -> dict:
        cost = await calculate_cost(data, held, args[0], args[1])
        assert isinstance(cost, CostData)
        charges.append(cost.total_msats)
        return cost.dict()

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        for chunk in chunks:
            yield chunk

    key = MagicMock(hashed_key="hashed-key", balance=10**6)
    session = MagicMock(get=AsyncMock(return_value=key), refresh=AsyncMock())
    session_context = MagicMock(
        __aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock()
    )
    response = MagicMock(
        status_code=200,
        headers={"content-type": content_type},
        aread=AsyncMock(return_value=chunks[0]),
        aclose=AsyncMock(),
    )
    response.aiter_bytes = aiter_bytes
    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", settle),
        patch("routstr.upstream.base.create_session", return_value=session_context),
    ):
        handler = getattr(provider, f"handle_{kind}_{bearer_name}")
        if stream:
            result = await handler(
                response, key, 10**6, reservation_snapshot=MagicMock(), **kwargs
            )
            async for sent in result.body_iterator:
                if disconnect and b"word" in sent:
                    break
            await result.body_iterator.aclose()
        else:
            await handler(response, key, session, 10**6, **kwargs)
    assert len(charges) == 1
    return charges[0]


HANDLERS = [
    pytest.param(api, payment, stream, id=f"{api}-{payment}-{stream and 'sse'}")
    for api in APIS
    for payment in ("bearer", "x-cashu")
    for stream in (True, False)
]
STREAMS = [
    pytest.param(api, payment, id=f"{api}-{payment}")
    for api in APIS
    for payment in ("bearer", "x-cashu")
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("api", "payment", "stream"), HANDLERS)
async def test_every_handler_charges_the_served_tier(
    api: str, payment: str, stream: bool
) -> None:
    async def msats(requested: str | None, served: str | None) -> int:
        return await charge(
            api, payment, stream=stream, requested=requested, served=(None, served)
        )

    assert await msats(None, None) == STANDARD
    # Fireworks honours priority without reporting it.
    assert await msats("priority", None) == 2 * STANDARD
    assert await msats("fast", None) == 2 * STANDARD
    assert await msats("priority", "priority") == 2 * STANDARD
    assert await msats("priority", "default") == STANDARD
    assert await msats("flex", "flex") == STANDARD / 2
    assert await msats("flex", None) == STANDARD
    assert await msats("ultrafast", None) == STANDARD


def azure() -> AzureUpstreamProvider:
    return AzureUpstreamProvider(
        base_url="https://azure.example", api_key="k", api_version="2024-02-15-preview"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("api", "payment", "stream"), HANDLERS)
async def test_premium_tier_set_on_the_azure_deployment_is_charged_as_standard(
    api: str, payment: str, stream: bool
) -> None:
    async def msats(
        requested: str | None, *served: str | None, model_id: str = GPT
    ) -> int:
        return await charge(
            api,
            payment,
            stream=stream,
            requested=requested,
            served=(served[0], served[1]),
            model=make_model(model_id),
            provider=azure(),
        )

    for requested in (None, "auto", "default", "flex"):
        assert await msats(requested, None, "priority") == STANDARD
        assert await msats(requested, "priority", "priority") == STANDARD
        assert await msats(requested, None, "fast") == STANDARD
    # Not forwarded, because this model has no known priority price.
    assert await msats("priority", None, "priority", model_id="x/none") == STANDARD
    assert await msats(None, None, "flex") == STANDARD / 2
    # A forwarded priority request pays what was served.
    assert await msats("priority", None, "priority") == 2 * STANDARD
    assert await msats("fast", None, "priority") == 2 * STANDARD
    assert await msats("priority", "priority", "default") == STANDARD


@pytest.mark.asyncio
@pytest.mark.parametrize(("api", "payment"), STREAMS)
async def test_tier_reported_only_on_the_first_chunk_is_charged_as_standard(
    api: str, payment: str
) -> None:
    assert (
        await charge(
            api, payment, stream=True, served=("priority", None), provider=azure()
        )
        == STANDARD
    )


@pytest.mark.asyncio
async def test_unrequested_premium_warns_once_per_provider_and_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(base, "_unrequested_premium_warned", set())
    warning = MagicMock()
    monkeypatch.setattr(base.logger, "warning", warning)

    async def serve(model_id: str, **last: Any) -> None:
        await charge(
            "chat",
            "bearer",
            stream=False,
            served=(None, "priority"),
            model=make_model(model_id),
            provider=azure(),
            **last,
        )

    # A reported USD cost is billed as is, so there is nothing to absorb.
    await serve(GPT, cost=0.003)
    warning.assert_not_called()
    for model_id in (GPT, GPT, "openai/gpt-5.5"):
        await serve(model_id)
    assert [call.kwargs["extra"] for call in warning.call_args_list] == [
        {"provider": "azure", "model": model_id, "service_tier": "priority"}
        for model_id in (GPT, "openai/gpt-5.5")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("api", "payment", "stream"), HANDLERS)
async def test_missing_usage_is_charged_at_the_served_tier(
    api: str, payment: str, stream: bool
) -> None:
    async def msats(requested: str | None, served: str | None) -> int:
        return await charge(
            api,
            payment,
            stream=stream,
            requested=requested,
            served=(None, served),
            measured=False,
        )

    standard = await msats(None, None)
    assert standard > 0
    assert await msats("priority", None) == 2 * standard
    assert await msats("flex", None) == standard
    assert await msats("priority", "default") == standard


@pytest.mark.asyncio
@pytest.mark.parametrize("api", APIS)
async def test_disconnect_is_charged_at_the_served_tier(api: str) -> None:
    async def msats(requested: str | None, served: str | None) -> int:
        return await charge(
            api,
            "bearer",
            stream=True,
            requested=requested,
            served=(served, served),
            disconnect=True,
        )

    standard = await msats(None, None)
    assert 0 < standard
    assert await msats("priority", None) == 2 * standard
    assert await msats("priority", "default") == standard
    # OpenAI echoes the request's "auto" until a tier has been assigned.
    assert await msats("priority", "auto") == 2 * standard
    assert await msats("flex", None) == standard


UNPRICED_HANDLERS = [
    *(pytest.param(*handler.values, False, id=str(handler.id)) for handler in HANDLERS),
    *(pytest.param(api, "bearer", True, True, id=f"{api}-disconnect") for api in APIS),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("api", "payment", "stream", "disconnect"), UNPRICED_HANDLERS)
async def test_priority_forwarded_without_a_known_price_is_charged_as_held(
    api: str, payment: str, stream: bool, disconnect: bool
) -> None:
    """The upstream reports USD costs, but this response has no cost or tier."""
    model = make_model("vendor/unlisted-model")
    reports_cost = OpenRouterUpstreamProvider("k")
    no_cost = BaseUpstreamProvider(base_url="https://upstream.example", api_key="k")

    async def msats(
        requested: str | None,
        served: str | None = None,
        provider: BaseUpstreamProvider = reports_cost,
    ) -> int:
        return await charge(
            api,
            payment,
            stream=stream,
            requested=requested,
            served=(served, served),
            measured=not disconnect,
            disconnect=disconnect,
            model=model,
            provider=provider,
        )

    async def hold(tier: str) -> int:
        body = {
            "model": model.id,
            "messages": [{"role": "user", "content": "hello " * 1000}],
            "max_tokens": 500,
            "service_tier": tier,
        }
        return await calculate_discounted_max_cost(
            90_000, body, model, "v1/chat/completions", upstream=reports_cost
        )

    standard = await msats(None)
    assert standard > 0
    # Names of equal length, so the prompt estimates match.
    for tier, baseline in (("priority", "standard"), ("fast", "auto")):
        assert await hold(tier) == math.ceil(await hold(baseline) * 2.5)
        assert await msats(tier) == math.ceil(standard * 2.5) <= await hold(tier)
    assert await msats("priority", "default") == standard
    # Not forwarded without a known price or a reported cost.
    assert await msats("priority", provider=no_cost) == standard


@pytest.mark.asyncio
@pytest.mark.parametrize(("api", "payment", "stream", "disconnect"), UNPRICED_HANDLERS)
@pytest.mark.parametrize(
    ("provider", "factor"),
    [
        (GenericUpstreamProvider("https://proxy.example/v1", "k"), 1),
        (GenericUpstreamProvider("https://api.fireworks.ai/inference/v1", "k"), 2),
        (FireworksUpstreamProvider("k"), 2),
        (OpenAIUpstreamProvider("k"), 2),
    ],
    ids=["unknown-host", "generic-fireworks", "fireworks", "openai"],
)
async def test_unreported_priority_is_charged_only_where_the_tier_is_offered(
    provider: BaseUpstreamProvider,
    factor: int,
    api: str,
    payment: str,
    stream: bool,
    disconnect: bool,
) -> None:
    async def msats(requested: str | None, served: str | None = None) -> int:
        return await charge(
            api,
            payment,
            stream=stream,
            requested=requested,
            served=(served, served),
            measured=not disconnect,
            disconnect=disconnect,
            provider=provider,
        )

    standard = await msats(None)
    assert standard > 0
    assert await msats("priority") == factor * standard
    assert await msats("priority", "priority") == 2 * standard


@pytest.mark.asyncio
@pytest.mark.parametrize(("api", "payment"), STREAMS)
async def test_last_reported_tier_wins_on_a_stream(api: str, payment: str) -> None:
    async def msats(*served: str | None) -> int:
        return await charge(
            api,
            payment,
            stream=True,
            requested="priority",
            served=(served[0], served[1]),
        )

    assert await msats("priority", "default") == STANDARD
    assert await msats("default", "priority") == 2 * STANDARD
    assert await msats("default", None) == STANDARD
    assert await msats("default", "auto") == STANDARD
    assert await msats("auto", None) == 2 * STANDARD


@pytest.mark.asyncio
@pytest.mark.parametrize(("api", "payment", "stream"), HANDLERS)
async def test_cost_beside_usage_is_charged_without_a_multiplier(
    api: str, payment: str, stream: bool
) -> None:
    # $0.003 at $0.001 per sat is 3 sats.
    assert (
        await charge(
            api,
            payment,
            stream=stream,
            requested="priority",
            served=("priority", "priority"),
            cost=0.003,
        )
        == 3000
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_id", "alias", "tier", "expected"),
    [
        ("openai/gpt-5.5", "gpt-4o", "priority", 5000),
        ("openai/gpt-5.4", "my-gpt", "priority", 4000),
        ("openai/gpt-5.4", "my-gpt", "flex", 1000),
        ("anthropic/claude-sonnet-4.5", "sonnet", "priority", 2000),
    ],
)
async def test_tier_price_ignores_the_public_alias(
    model_id: str, alias: str, tier: str, expected: int
) -> None:
    assert (
        await charge(
            "chat",
            "bearer",
            stream=False,
            requested=tier,
            served=(None, tier),
            model=make_model(model_id, alias),
        )
        == expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_id", "cached_msats"),
    # 1,000 cached tokens cost 100 msats at the standard rate.
    [("openai/gpt-5.4", 52), ("google/gemini-2.5-pro", 100)],
)
async def test_flex_discounts_each_rate_by_its_own_ratio(
    model_id: str, cached_msats: int
) -> None:
    async def msats(cached: int) -> int:
        cost = await calculate_cost(
            {
                "model": model_id,
                "service_tier": "flex",
                "usage": {
                    "prompt_tokens": 1000 + cached,
                    "completion_tokens": 500,
                    "prompt_tokens_details": {"cached_tokens": cached},
                },
            },
            10**6,
            make_model(model_id),
        )
        assert isinstance(cost, CostData)
        return cost.total_msats

    assert await msats(0) == 1000
    assert await msats(1000) == 1000 + cached_msats


@pytest.mark.asyncio
async def test_on_demand_is_charged_as_standard_without_a_warning() -> None:
    with patch("routstr.payment.usage_multipliers.logger.warning") as warning:
        assert (
            await charge("chat", "bearer", stream=False, served=(None, "on_demand"))
            == STANDARD
        )
    warning.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "native", "multiplier"),
    [
        ("v1/messages", False, 1),
        ("v1/messages", True, 2.5),
        ("v1/chat/completions", False, 2.5),
    ],
)
async def test_only_a_forwarded_priority_tier_scales_the_hold(
    path: str, native: bool, multiplier: float
) -> None:
    provider = BaseUpstreamProvider(base_url="https://upstream.example", api_key="k")
    provider.supports_anthropic_messages = native

    async def hold(tier: str) -> int:
        body = {"model": GPT, "messages": [], "max_tokens": 500, "service_tier": tier}
        return await calculate_discounted_max_cost(
            90_000, body, make_model(), path, upstream=provider
        )

    # The two names have the same length, so the prompt estimates match.
    assert await hold("priority") == math.ceil(await hold("standard") * multiplier)


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize(
    ("tier", "forwarded"),
    [("priority", None), ("fast", None), ("flex", "flex"), ("default", "default")],
)
def test_fixed_pricing_forwards_no_tier_it_cannot_bill(
    monkeypatch: pytest.MonkeyPatch, api: str, tier: str, forwarded: str | None
) -> None:
    provider = BaseUpstreamProvider(base_url="https://upstream.example", api_key="k")
    prepare = (
        provider.prepare_request_body
        if api == "chat"
        else provider.prepare_responses_request_body
    )
    body = json.dumps({"model": GPT, "service_tier": tier}).encode()
    monkeypatch.setattr(settings, "fixed_pricing", True)
    assert json.loads(prepare(body, make_model()) or b"").get("service_tier") == (
        forwarded
    )
