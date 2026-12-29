"""``max_completion_tokens`` is enforced, and so credited, on every chat upstream."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.responses import Response

from routstr.core.exceptions import UpstreamError
from routstr.core.settings import settings
from routstr.payment.helpers import (
    calculate_discounted_max_cost,
    get_max_cost_for_model,
)
from routstr.payment.models import Architecture, Model, Pricing, TopProvider
from routstr.upstream.base import BaseUpstreamProvider
from routstr.upstream.certification_cache import probe_cache
from routstr.upstream.deepseek import DeepSeekUpstreamProvider
from routstr.upstream.generic import GenericUpstreamProvider
from routstr.upstream.groq import GroqUpstreamProvider
from routstr.upstream.ollama import OllamaUpstreamProvider
from routstr.upstream.openai import OpenAIUpstreamProvider
from routstr.upstream.together import TogetherUpstreamProvider

from .test_model_path_routing import _make_request, _run_proxy

CHAT = "v1/chat/completions"
MODEL_ID = "deepseek-v4.1-flash"
MESSAGES = [{"role": "user", "content": "hi"}]
REJECTION = (
    "Unsupported parameter: 'max_tokens' is not supported with this model. "
    "Use 'max_completion_tokens' instead."
)


def _generic() -> GenericUpstreamProvider:
    return GenericUpstreamProvider(base_url="http://test/v1", api_key="k")


TRANSLATING: list[BaseUpstreamProvider] = [
    _generic(),
    TogetherUpstreamProvider(api_key="k"),
    DeepSeekUpstreamProvider(api_key="k"),
    OllamaUpstreamProvider(),
]
READING: list[BaseUpstreamProvider] = [
    OpenAIUpstreamProvider(api_key="k"),
    GroqUpstreamProvider(api_key="k"),
]


def _model(
    model_id: str = MODEL_ID,
    *,
    context: int = 1_048_576,
    max_output: int | None = None,
    prompt: float = 0.00115,
    completion: float = 0.0046,
    web_search: float = 0.0,
) -> Model:
    """A model priced in sats per token, with the envelope the catalog derives."""
    model = Model(
        id=model_id,
        name=model_id,
        created=0,
        description="",
        context_length=context,
        architecture=Architecture(
            modality="text->text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="x",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=0.0, completion=0.0),
        top_provider=TopProvider(
            context_length=context, max_completion_tokens=max_output
        ),
    )
    max_completion = (max_output or context) * completion
    model.sats_pricing = Pricing(
        prompt=prompt,
        completion=completion,
        web_search=web_search,
        max_prompt_cost=context * prompt,
        max_completion_cost=max_completion,
        max_cost=(context - max_output) * prompt + max_completion
        if max_output
        else max_completion,
    )
    return model


def _body(**fields: Any) -> dict[str, Any]:
    return {"model": MODEL_ID, "messages": MESSAGES, **fields}


def _sent(
    provider: BaseUpstreamProvider, body: dict[str, Any], model: Model | None = None
) -> dict[str, Any]:
    out = provider.prepare_request_body(json.dumps(body).encode(), model or _model())
    assert out is not None
    return json.loads(out)


async def _hold(
    body: dict[str, Any],
    model: Model,
    upstream: BaseUpstreamProvider | None,
    *,
    path: str = CHAT,
    prompt_tokens: int = 100,
    trail: dict[str, Any] | None = None,
) -> int:
    with (
        patch.object(settings, "fixed_pricing", False),
        patch.object(settings, "tolerance_percentage", 1.0),
        patch.object(settings, "min_request_msat", 1),
        patch(
            "routstr.payment.helpers._estimate_request_prompt_and_image_tokens",
            return_value=(prompt_tokens, 0, []),
        ),
    ):
        envelope = await get_max_cost_for_model(model.id, None, model)  # type: ignore[arg-type]
        return await calculate_discounted_max_cost(
            envelope, body, model, path, upstream=upstream, pricing_trail=trail
        )


# Forwarding


@pytest.mark.parametrize("provider", TRANSLATING, ids=lambda p: p.provider_type)
def test_cap_is_forwarded_under_the_name_the_upstream_reads(
    provider: BaseUpstreamProvider,
) -> None:
    for extra in ({}, {"max_tokens": None}):
        data = _sent(provider, _body(max_completion_tokens=300, **extra))
        assert data["max_tokens"] == 300
        assert "max_completion_tokens" not in data


@pytest.mark.parametrize("provider", READING, ids=lambda p: p.provider_type)
def test_upstream_reading_the_field_gets_it_unchanged(
    provider: BaseUpstreamProvider,
) -> None:
    data = _sent(provider, _body(max_completion_tokens=300))
    assert data["max_completion_tokens"] == 300
    assert "max_tokens" not in data


@pytest.mark.parametrize(
    "fields",
    [
        {"max_completion_tokens": 300, "max_tokens": 200},
        *({"max_completion_tokens": cap} for cap in (0, -1, True, "300", 3.0, 2**63)),
        {"max_completion_tokens": None},
        {"max_tokens": 300},
        {},
    ],
)
def test_other_chat_bodies_are_forwarded_unchanged(fields: dict[str, Any]) -> None:
    body = _body(**fields)
    assert _sent(_generic(), body) == body


def test_legacy_completion_is_forwarded_unchanged() -> None:
    body = {"model": MODEL_ID, "prompt": "hi", "max_completion_tokens": 300}
    assert _sent(_generic(), body) == body


@pytest.mark.parametrize("model_id", ["gpt-5", "openai/gpt-5.6-sol", "openai/o3"])
async def test_known_reasoning_model_is_neither_translated_nor_credited(
    model_id: str,
) -> None:
    model = _model(model_id)
    body = {**_body(max_completion_tokens=300), "model": model_id}
    assert _sent(_generic(), body, model) == body
    assert await _hold(body, model, _generic()) == await _hold(body, model, None)


# Pricing


async def test_together_context_only_hold_covers_the_real_worst_case() -> None:
    """First repro: the prompt and completion discounts overlap below zero."""
    model = _model(prompt=1183.888 / 1_029_505.24, completion=4823.276 / 1_048_576)
    body = _body(max_completion_tokens=16_384)
    trail: dict[str, Any] = {"discounts": {}}
    hold = await _hold(
        body,
        model,
        TogetherUpstreamProvider(api_key="k"),
        prompt_tokens=8_585,
        trail=trail,
    )
    assert hold == pytest.approx(85_236, abs=2)
    assert trail["discounts"]["completion_cap_used"] == 16_384
    before = await _hold(body, model, None, prompt_tokens=8_585)
    assert before == pytest.approx(3_591_154, abs=2)
    assert trail["discounts"]["completion_delta_msats"] == before - hold


async def test_generic_hold_with_a_published_output_limit() -> None:
    """Second repro."""
    model = _model(max_output=393_216, prompt=0.0002436136, completion=0.0009744835)
    body = _body(max_completion_tokens=16_384)
    assert await _hold(body, model, None, prompt_tokens=1_690) == pytest.approx(
        379_758, abs=5
    )
    assert await _hold(body, model, _generic(), prompt_tokens=1_690) == pytest.approx(
        16_379, abs=5
    )


async def test_no_credit_without_an_enforced_cap() -> None:
    model = _model()
    capped = _body(max_completion_tokens=300)
    uncapped = await _hold(_body(), model, None)
    assert await _hold(capped, model, None) == uncapped
    for path in ("v1/completions", "v1/responses", "v1/messages", ""):
        assert await _hold(capped, model, _generic(), path=path) == uncapped
    without_messages = {"model": MODEL_ID, "max_completion_tokens": 300}
    assert await _hold(without_messages, model, _generic()) == uncapped
    unreadable_sibling = {**capped, "max_output_tokens": "bad"}
    assert await _hold(unreadable_sibling, model, _generic()) == uncapped


@pytest.mark.parametrize("max_output", [None, 0, 500, 32_000])
@pytest.mark.parametrize("cap", [1, 300, 40_000, 2**62])
@pytest.mark.parametrize("extra", [{}, {"n": 3}, {"best_of": 4}])
@pytest.mark.parametrize("prompt_tokens", [0, 100, 1_000_000])
@pytest.mark.asyncio
async def test_credited_hold_is_bounded_by_the_applicable_envelope(
    max_output: int | None, cap: int, extra: dict[str, Any], prompt_tokens: int
) -> None:
    model = _model(max_output=max_output)
    body = _body(max_completion_tokens=cap, **extra)
    uncredited = await _hold(body, model, None, prompt_tokens=prompt_tokens)
    credited = await _hold(body, model, _generic(), prompt_tokens=prompt_tokens)
    output = min(cap, max_output or cap)
    choices = extra.get("n") or extra.get("best_of") or 1
    worst = prompt_tokens * 1.15 + choices * output * 4.6
    ceiling = uncredited
    if not max_output:
        ceiling = await _hold(body, model, None, prompt_tokens=0)
    assert min(worst, ceiling) - 1 <= credited <= ceiling


async def test_extra_choices_multiplier_and_searches_are_added_to_the_floor() -> None:
    model = _model(web_search=10.0)
    single = await _hold(_body(max_completion_tokens=1_000), model, _generic())
    assert single == pytest.approx(100 * 1.15 + 4_600, abs=2)
    triple = await _hold(_body(max_completion_tokens=1_000, n=3), model, _generic())
    assert triple - single == pytest.approx(2 * 4_600, abs=2)
    tool = {"type": "web_search_20250305", "name": "web_search", "max_uses": 2}
    searching = _body(max_completion_tokens=1_000, tools=[tool])
    assert await _hold(searching, model, _generic()) - single == pytest.approx(
        2 * 10_000 * 0.99, abs=2
    )
    with patch("routstr.payment.helpers.usage_multiplier", return_value=2.0):
        doubled = await _hold(_body(max_completion_tokens=1_000), model, _generic())
    assert doubled == 2 * single


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,path",
    [
        ("max_tokens", CHAT),
        ("max_completion_tokens", CHAT),
        ("max_output_tokens", "v1/responses"),
    ],
)
@pytest.mark.parametrize(
    "rate,cap,expected", [(0.003, 16_000, 63_000), (0.015, 210_000, 3_165_000)]
)
async def test_prompt_discount_leaves_room_for_the_answer(
    field: str, path: str, rate: float, cap: int, expected: int
) -> None:
    model = _model(context=256_000, prompt=0.003, completion=rate)
    trail: dict[str, Any] = {"discounts": {}}
    hold = await _hold(
        _body(**{field: cap}),
        model,
        _generic(),
        path=path,
        prompt_tokens=5_000,
        trail=trail,
    )
    assert hold == expected
    discounts = trail["discounts"]
    assert hold == (
        int(256_000 * rate * 1000 * 0.99)
        - discounts["prompt_delta_msats"]
        - discounts["completion_delta_msats"]
    )


@pytest.mark.asyncio
async def test_every_credited_cap_keeps_the_worst_case() -> None:
    """A short prompt and a small cap once left a hold of 1 msat."""
    model = _model()
    translated = await _hold(_body(max_completion_tokens=300), model, _generic())
    assert translated == pytest.approx(100 * 1.15 + 300 * 4.6, abs=2)
    for body, upstream in (
        (_body(max_tokens=300), _generic()),
        (_body(max_tokens=300, max_completion_tokens=200), _generic()),
        (_body(max_completion_tokens=300), OpenAIUpstreamProvider(api_key="k")),
    ):
        assert await _hold(body, model, upstream) == translated


@pytest.mark.asyncio
async def test_the_context_bounds_the_prompt_in_the_worst_case() -> None:
    """A file inside the request counts as text, often more than the context."""
    body = _body(max_tokens=300)
    model = _model()
    for prompt_tokens in (model.context_length, 10**8):
        hold = await _hold(body, model, _generic(), prompt_tokens=prompt_tokens)
        assert hold == pytest.approx(model.context_length * 1.15 + 300 * 4.6, abs=2)


@pytest.mark.asyncio
async def test_an_output_limit_keeps_the_hold_as_it_was() -> None:
    model = _model(max_output=32_000)
    room = (model.context_length - 32_000) * 0.99
    hold = await _hold(_body(max_tokens=300), model, _generic(), prompt_tokens=10**8)
    assert hold == pytest.approx(room * 1.15 + 300 * 4.6, abs=2)


@pytest.mark.asyncio
async def test_output_limit_without_context_keeps_the_translated_hold() -> None:
    model = _model(max_output=32_000)
    assert model.top_provider and model.sats_pricing
    model.context_length = 0
    model.top_provider.context_length = None
    model.sats_pricing.max_prompt_cost = 32_000 * 0.00115
    model.sats_pricing.max_cost = 32_000 * 0.0046
    body = _body(max_completion_tokens=300)
    hold = await _hold(body, model, _generic(), prompt_tokens=40_000)
    assert hold == pytest.approx(40_000 * 1.15 + 300 * 4.6, abs=2)


# Recovery from an upstream that rejects max_tokens


def _live(provider: BaseUpstreamProvider, handler: Any) -> list[dict[str, Any]]:
    """Shape requests with ``provider`` and answer them with ``handler``."""
    sent: list[dict[str, Any]] = []

    async def forward(
        _request: Any, _path: str, _headers: dict, body: bytes, *args: Any
    ) -> Response:
        shaped = _sent(provider, json.loads(body), args[3])
        sent.append(shaped)
        return handler(shaped)

    provider.forward_request = AsyncMock(side_effect=forward)  # type: ignore[method-assign]
    return sent


def _reject(message: str) -> Response:
    return Response(json.dumps({"error": {"message": message}}), status_code=400)


async def _ask(provider: BaseUpstreamProvider, **fields: Any) -> Any:
    body = json.dumps(_body(**(fields or {"max_completion_tokens": 300}))).encode()
    request = _make_request({"authorization": "Bearer sk-mpkey"}, body)
    return await _run_proxy(request, [(_model(), provider)])


@pytest.mark.parametrize("as_5xx", [False, True])
@pytest.mark.parametrize(
    "message",
    [
        REJECTION,
        "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead.",
    ],
)
async def test_rejected_translation_is_undone_once_and_remembered(
    as_5xx: bool, message: str
) -> None:
    provider = _generic()

    def handler(body: dict[str, Any]) -> Response:
        if "max_tokens" not in body:
            return Response("{}")
        if as_5xx:
            raise UpstreamError(
                "bad",
                status_code=500,
                from_upstream_response=True,
                upstream_body=message,
            )
        return _reject(message)

    sent = _live(provider, handler)
    assert (await _ask(provider)).status_code == 200
    assert [body.get("max_tokens") for body in sent] == [300, None]
    assert sent[1]["max_completion_tokens"] == 300

    assert (await _ask(provider)).status_code == 200
    assert len(sent) == 3
    assert sent[2]["max_completion_tokens"] == 300

    # The upstream reads the field, so its cap still counts.
    body = _body(max_completion_tokens=300)
    assert await _hold(body, _model(), provider) == await _hold(
        body, _model(), _generic()
    )
    # Other models and other instances are unaffected.
    assert "max_tokens" in _sent(provider, body, _model("other"))
    assert "max_tokens" in _sent(_generic(), body)


async def test_repeated_rejection_terminates() -> None:
    provider = _generic()
    sent = _live(provider, lambda _: _reject(REJECTION))
    assert (await _ask(provider)).status_code == 400
    assert len(sent) == 2


async def test_concurrent_rejection_still_retries_after_the_model_was_learned() -> None:
    provider = _generic()

    def handler(body: dict[str, Any]) -> Response:
        if "max_tokens" in body:
            # Another request learns the model while this one is in flight.
            provider.remember_max_tokens_rejection(_model())
            return _reject(REJECTION)
        return Response("{}")

    sent = _live(provider, handler)
    assert (await _ask(provider)).status_code == 200
    assert len(sent) == 2


async def test_unrelated_cap_error_is_not_mistaken_for_a_rejection() -> None:
    provider = _generic()
    sent = _live(
        provider,
        lambda _: _reject(
            "max_tokens (or max_completion_tokens) must be at most 8192 for this model"
        ),
    )
    assert (await _ask(provider)).status_code == 400
    assert len(sent) == 1
    assert "max_tokens" in _sent(provider, _body(max_completion_tokens=300))


@pytest.mark.parametrize(
    "phrase",
    [
        "max_tokens: use max_completion_tokens",
        "max_tokens: use 'max_completion_tokens'",
        'max_tokens: use "max_completion_tokens"',
    ],
)
async def test_echoed_client_text_cannot_turn_the_translation_off(phrase: str) -> None:
    """Otherwise one caller could leave everyone's credited cap unenforced."""
    provider = _generic()
    sent = _live(provider, lambda _: _reject(f"invalid message: {phrase}"))
    messages = [{"role": "nobody", "content": phrase}]
    await _ask(provider, max_completion_tokens=300, messages=messages)
    assert len(sent) == 1
    assert "max_tokens" in _sent(provider, _body(max_completion_tokens=300))


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
async def test_client_quoting_the_rejection_still_recovers(field: str) -> None:
    provider = _generic()
    sent = _live(
        provider,
        lambda body: _reject(REJECTION) if "max_tokens" in body else Response("{}"),
    )
    messages = [{"role": "user", "content": f"What does this mean? {REJECTION}"}]
    response = await _ask(provider, messages=messages, **{field: 300})
    assert response.status_code == 200
    assert [body.get("max_completion_tokens") for body in sent] == [None, 300]


async def test_client_max_tokens_still_takes_the_plain_rename() -> None:
    provider = _generic()
    sent = _live(
        provider,
        lambda body: _reject(REJECTION) if "max_tokens" in body else Response("{}"),
    )
    assert (await _ask(provider, max_tokens=300)).status_code == 200
    # The renamed body must not be translated back.
    assert [body.get("max_completion_tokens") for body in sent] == [None, 300]


async def test_x_cashu_rejection_is_refunded_and_remembered() -> None:
    """X-Cashu has no correction retry; the next request must still succeed."""
    provider = _generic()
    request = MagicMock()
    request.method = "POST"
    request.query_params = {}
    request.state.request_id = "req-1"
    raw = json.dumps(_body(max_completion_tokens=300)).encode()
    upstream = httpx.Response(
        400,
        json={"error": {"message": REJECTION}},
        request=httpx.Request("POST", "http://upstream"),
    )
    refund = MagicMock(send=AsyncMock(return_value="cashuArefund"))
    send = AsyncMock(return_value=upstream)
    with patch("httpx.AsyncClient.send", send):
        response = await provider.forward_x_cashu_request(
            request,
            CHAT,
            {},
            10,
            "sat",
            1000,
            _model(),
            request_body=raw,
            _refund=refund,
        )
    assert response.headers["X-Cashu"] == "cashuArefund"
    refund.send.assert_awaited_once()
    assert json.loads(send.call_args.args[0].content)["max_tokens"] == 300
    assert "max_tokens" not in _sent(provider, _body(max_completion_tokens=300))


async def test_certification_probe_adapts_when_the_translation_is_rejected() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if "max_tokens" in json.loads(request.content):
            return httpx.Response(400, json={"error": {"message": REJECTION}})
        return httpx.Response(200, json={"usage": {"prompt_tokens": 1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await probe_cache(
            "http://test/v1",
            "k",
            MODEL_ID,
            client=client,
            upstream=_generic(),
            model=_model(),
            token_limit_field="max_completion_tokens",
        )
    assert [a["status_code"] for a in result.attempts] == [400, 200, 400, 200]
    assert result.token_limit_field == "max_completion_tokens"
