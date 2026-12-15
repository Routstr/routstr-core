"""Image-generation endpoints are billed per image returned.

Image responses carry no usage object, so the generic non-chat path released
the reservation and served them free. These tests pin the flat per-image
settlement that replaces it, and that a response producing none costs nothing.
"""

import json
import logging
import math
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

import routstr.auth as auth_module
from routstr import proxy as proxy_module
from routstr.auth import ReservationSnapshot, get_reservation_snapshot, pay_for_request
from routstr.core.db import ApiKey, ModelRow, ReservationRelease
from routstr.payment.helpers import calculate_discounted_max_cost
from routstr.payment.image_pricing import (
    ImagePriceTier,
    ImagePricing,
    ImageRequestRefused,
    get_image_settlement_metrics,
    reset_image_settlement_metrics,
)
from routstr.payment.models import Architecture, Model, Pricing, _row_to_model
from routstr.upstream.base import (
    BaseUpstreamProvider,
    _decoded_response_headers,
    _x_cashu_path_has_settlement_handler,
)
from routstr.upstream.openrouter import OpenRouterUpstreamProvider
from routstr.upstream.venice import VeniceUpstreamProvider, _native_image_request

from .proxy_test_utils import mock_request_stream, patch_proxy_session

BALANCE = 100_000
RESERVED = 5_000
SATS_PER_IMAGE = 1.0

IMAGE_MODEL = Model(
    id="venice-sd35",
    name="Venice SD35",
    created=0,
    description="",
    context_length=0,
    architecture=Architecture(
        modality="text->image",
        input_modalities=["text"],
        output_modalities=["image"],
        tokenizer="Unknown",
        instruct_type=None,
    ),
    pricing=Pricing(prompt=0.0, completion=0.0, image_output=0.0005),
    sats_pricing=Pricing(prompt=0.0, completion=0.0, image_output=SATS_PER_IMAGE),
)
UNPRICED_MODEL = IMAGE_MODEL.copy(
    update={"sats_pricing": Pricing(prompt=0.0, completion=0.0, image_output=0.0)}
)

# Ceiling $0.40, default tier 1K/medium at $0.10, cheapest 1K/low at $0.04.
PRICE_BOOK = ImagePricing(
    max_usd=0.4,
    tiers=[
        ImagePriceTier(resolution="1K", quality="low", usd=0.04),
        ImagePriceTier(resolution="1K", quality="medium", usd=0.1),
        ImagePriceTier(resolution="2K", quality="high", usd=0.4),
    ],
    default_resolution="1K",
    default_quality="medium",
    resolutions=["1K", "2K"],
    qualities=["low", "medium", "high"],
)
TIERED_MODEL = IMAGE_MODEL.copy(update={"image_pricing": PRICE_BOOK})

BODY = {"model": IMAGE_MODEL.id, "prompt": "a cat"}


@pytest.fixture(autouse=True)
def patch_sats_usd_price() -> Any:
    with patch("routstr.payment.cost_calculation.sats_usd_price", return_value=5.0e-4):
        yield


async def _engine() -> AsyncEngine:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    return engine


def _upstream(content: bytes, content_type: str) -> httpx.Response:
    return httpx.Response(
        200,
        content=content,
        headers={"content-type": content_type},
        request=httpx.Request("POST", "http://upstream"),
    )


async def _drain(response: Any) -> bytes:
    body = b""
    if hasattr(response, "body_iterator"):
        async for chunk in response.body_iterator:
            body += chunk if isinstance(chunk, bytes) else chunk.encode()
    else:
        body = response.body
    return body


async def _forward(
    engine: AsyncEngine,
    path: str,
    upstream: httpx.Response,
    model: Model = IMAGE_MODEL,
    body: dict | None = None,
    provider: BaseUpstreamProvider | None = None,
    send: AsyncMock | None = None,
) -> tuple[bytes, ReservationSnapshot]:
    _, out, snapshot = await _forward_response(
        engine, path, upstream, model, body, provider, send
    )
    return out, snapshot


async def _forward_response(
    engine: AsyncEngine,
    path: str,
    upstream: httpx.Response,
    model: Model = IMAGE_MODEL,
    body: dict | None = None,
    provider: BaseUpstreamProvider | None = None,
    send: AsyncMock | None = None,
) -> tuple[Any, bytes, ReservationSnapshot]:
    provider = provider or BaseUpstreamProvider(
        base_url="http://upstream", api_key="k", provider_fee=1.0
    )
    request = MagicMock()
    request.method = "POST"
    request.query_params = {}
    send = send or AsyncMock(return_value=upstream)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        key = ApiKey(hashed_key="key", balance=BALANCE)
        session.add(key)
        await session.commit()
        await pay_for_request(key, RESERVED, session)
        snapshot = await get_reservation_snapshot(key, session)

        with (
            patch("httpx.AsyncClient.send", send),
            patch(
                "routstr.upstream.base.create_session",
                side_effect=lambda: AsyncSession(engine, expire_on_commit=False),
            ),
            patch(
                "routstr.upstream.base.adjust_payment_for_tokens",
                auth_module.adjust_payment_for_tokens,
            ),
        ):
            response = await provider.forward_request(
                request,
                path,
                {},
                json.dumps(body if body is not None else BODY).encode(),
                key,
                RESERVED,
                session,
                model,
                snapshot,
            )
            out = await _drain(response)
    return response, out, snapshot


async def _ledger(
    engine: AsyncEngine, snapshot: ReservationSnapshot
) -> tuple[int, int, int, str | None]:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        key = await session.get(ApiKey, snapshot.key_hash)
        record = await session.get(ReservationRelease, snapshot.release_id)
        assert key is not None
        return (
            key.balance,
            key.total_spent,
            key.reserved_balance,
            record.status if record else None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "payload", "expected_images"),
    [
        ("v1/images/generations", {"data": [{"b64_json": "a"}, {"b64_json": "b"}]}, 2),
        ("v1/image/generate", {"id": "gen-1", "images": ["a", "b", "c"]}, 3),
        ("openai/v1/images/edits", {"data": [{"url": "http://x"}]}, 1),
    ],
)
async def test_images_are_charged_per_returned_image(
    path: str, payload: dict, expected_images: int
) -> None:
    engine = await _engine()
    out, snapshot = await _forward(
        engine, path, _upstream(json.dumps(payload).encode(), "application/json")
    )

    assert json.loads(out) == payload
    balance, spent, reserved, status = await _ledger(engine, snapshot)
    expected_msats = int(expected_images * SATS_PER_IMAGE * 1000)
    assert spent == expected_msats
    assert balance == BALANCE - expected_msats
    assert reserved == 0
    assert status == "charged"


@pytest.mark.asyncio
async def test_charged_images_are_recorded_for_stats() -> None:
    engine = await _engine()
    payload = {"data": [{"b64_json": "a"}, {"b64_json": "b"}]}
    record_outcome = MagicMock()
    with patch("routstr.auth.record_terminal_outcome", record_outcome):
        await _forward(
            engine,
            "v1/images/generations",
            _upstream(json.dumps(payload).encode(), "application/json"),
        )

    record_outcome.assert_called_once()
    assert record_outcome.call_args.kwargs["revenue_msats"] == int(
        2 * SATS_PER_IMAGE * 1000
    )


class _NativeImagesProvider(BaseUpstreamProvider):
    def normalize_request_path(self, path: str, model_obj: Model | None = None) -> str:
        path = super().normalize_request_path(path, model_obj)
        return "images" if path == "images/generations" else path


@pytest.mark.asyncio
async def test_images_remapped_upstream_are_still_charged() -> None:
    engine = await _engine()
    payload = {"data": [{"b64_json": "a"}]}
    upstream = _upstream(json.dumps(payload).encode(), "application/json")
    send = AsyncMock(return_value=upstream)
    provider = _NativeImagesProvider(
        base_url="http://upstream", api_key="k", provider_fee=1.0
    )

    out, snapshot = await _forward(
        engine, "v1/images/generations", upstream, provider=provider, send=send
    )

    assert send.await_args is not None
    assert str(send.await_args.args[0].url) == "http://upstream/images"
    assert json.loads(out) == payload
    _, spent, reserved, status = await _ledger(engine, snapshot)
    assert spent == int(SATS_PER_IMAGE * 1000)
    assert reserved == 0
    assert status == "charged"


@pytest.mark.asyncio
async def test_binary_image_response_counts_as_one_image() -> None:
    engine = await _engine()
    out, snapshot = await _forward(
        engine, "v1/image/upscale", _upstream(b"\x89PNG\r\n", "image/png")
    )

    assert out == b"\x89PNG\r\n"
    _, spent, reserved, _ = await _ledger(engine, snapshot)
    assert spent == int(SATS_PER_IMAGE * 1000)
    assert reserved == 0


@pytest.mark.asyncio
async def test_binary_image_response_names_provider_and_count() -> None:
    engine = await _engine()
    provider = VeniceUpstreamProvider(api_key="k")
    response, _, _ = await _forward_response(
        engine,
        "v1/image/edit",
        _upstream(b"\x89PNG\r\n", "image/png"),
        provider=provider,
    )

    assert response.headers["x-routstr-provider"] == "venice"
    assert response.headers["x-routstr-provider-url"] == "https://api.venice.ai/api/v1"
    assert response.headers["x-routstr-image-count"] == "1"
    assert response.headers["x-routstr-cost-msats"] == str(int(SATS_PER_IMAGE * 1000))


@pytest.mark.asyncio
async def test_json_image_response_keeps_the_upstream_reported_provider() -> None:
    engine = await _engine()
    payload = {"provider": "Fireworks", "data": [{"b64_json": "a"}]}
    response, out, _ = await _forward_response(
        engine,
        "v1/images/generations",
        _upstream(json.dumps(payload).encode(), "application/json"),
    )

    assert json.loads(out) == payload
    assert response.headers["x-routstr-provider"] == "base:Fireworks"
    assert response.headers["x-routstr-image-count"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("火", "base"),
        ("Fire火works", "base:Fireworks"),
        ("Fireworks\r\nSet-Cookie: x=1", "base:FireworksSet-Cookie: x=1"),
        ("F" * 500, "base:" + "F" * 123),
    ],
    ids=["non-latin-1", "mixed", "crlf", "overlong"],
)
async def test_unsafe_reported_provider_still_returns_the_billed_images(
    reported: str, expected: str
) -> None:
    engine = await _engine()
    payload = {"provider": reported, "data": [{"b64_json": "a"}]}
    response, out, snapshot = await _forward_response(
        engine,
        "v1/images/generations",
        _upstream(json.dumps(payload).encode(), "application/json"),
    )

    assert json.loads(out) == payload
    assert response.status_code == 200
    assert response.headers["x-routstr-provider"] == expected
    _, spent, reserved, status = await _ledger(engine, snapshot)
    assert spent == int(SATS_PER_IMAGE * 1000)
    assert reserved == 0
    assert status == "charged"


@pytest.mark.asyncio
async def test_upstream_cannot_spoof_routstr_headers() -> None:
    engine = await _engine()
    payload = {"data": [{"b64_json": "a"}]}
    upstream = httpx.Response(
        200,
        content=json.dumps(payload).encode(),
        headers={
            "content-type": "application/json",
            "x-request-id": "u1",
            "x-routstr-provider": "spoofed",
            "X-Routstr-Provider-Url": "http://spoofed",
            "x-routstr-image-count": "99",
            "x-routstr-cost-msats": "0",
        },
        request=httpx.Request("POST", "http://upstream"),
    )
    response, _, _ = await _forward_response(engine, "v1/images/generations", upstream)

    raw: dict[bytes, list[bytes]] = {}
    for name, value in response.raw_headers:
        raw.setdefault(name, []).append(value)
    assert raw[b"x-routstr-provider"] == [b"base"]
    assert raw[b"x-routstr-provider-url"] == [b"http://upstream"]
    assert raw[b"x-routstr-image-count"] == [b"1"]
    assert raw[b"x-routstr-cost-msats"] == [str(int(SATS_PER_IMAGE * 1000)).encode()]
    assert raw[b"x-request-id"] == [b"u1"]


def test_decoded_response_headers_drop_upstream_routstr_headers() -> None:
    headers = httpx.Headers(
        {
            "content-type": "application/json",
            "content-length": "10",
            "x-request-id": "u1",
            "X-Routstr-Provider": "spoofed",
            "x-routstr-cost-msats": "0",
        }
    )

    assert _decoded_response_headers(headers) == {
        "content-type": "application/json",
        "x-request-id": "u1",
    }


@pytest.mark.asyncio
async def test_openrouter_image_response_names_the_serving_provider() -> None:
    engine = await _engine()
    payload = {"provider": "GMICloud", "data": [{"b64_json": "a"}]}
    response, _, _ = await _forward_response(
        engine,
        "v1/images/generations",
        _upstream(json.dumps(payload).encode(), "application/json"),
        provider=OpenRouterUpstreamProvider(api_key="k"),
    )

    assert response.headers["x-routstr-provider"] == "openrouter:GMICloud"
    assert response.headers["x-routstr-provider-url"] == "https://openrouter.ai/api/v1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url", ["http://10.0.0.5/v1", "https://upstream:8443/v1"], ids=["ip", "port"]
)
async def test_image_response_masks_a_private_provider_url(base_url: str) -> None:
    engine = await _engine()
    response, _, _ = await _forward_response(
        engine,
        "v1/image/upscale",
        _upstream(b"\x89PNG\r\n", "image/png"),
        provider=BaseUpstreamProvider(base_url=base_url, api_key="k", provider_fee=1.0),
    )

    assert response.headers["x-routstr-provider-url"] == "http://localhost"


@pytest.mark.asyncio
async def test_json_image_response_without_content_type_names_provider() -> None:
    engine = await _engine()
    payload = {"provider": "Fireworks", "data": [{"b64_json": "a"}]}
    upstream = httpx.Response(
        200,
        content=json.dumps(payload).encode(),
        request=httpx.Request("POST", "http://upstream"),
    )
    response, out, _ = await _forward_response(
        engine, "v1/images/generations", upstream
    )

    assert json.loads(out) == payload
    assert response.headers["x-routstr-provider"] == "base:Fireworks"
    assert response.headers["x-routstr-image-count"] == "1"


@pytest.mark.asyncio
async def test_empty_image_response_is_not_charged() -> None:
    engine = await _engine()
    _, snapshot = await _forward(
        engine,
        "v1/images/generations",
        _upstream(json.dumps({"data": []}).encode(), "application/json"),
    )

    balance, spent, reserved, _ = await _ledger(engine, snapshot)
    assert spent == 0
    assert balance == BALANCE
    assert reserved == 0


@pytest.mark.asyncio
async def test_model_without_a_per_image_rate_is_not_charged() -> None:
    engine = await _engine()
    _, snapshot = await _forward(
        engine,
        "v1/images/generations",
        _upstream(
            json.dumps({"data": [{"b64_json": "a"}]}).encode(), "application/json"
        ),
        model=UNPRICED_MODEL,
    )

    balance, spent, reserved, _ = await _ledger(engine, snapshot)
    assert spent == 0
    assert balance == BALANCE
    assert reserved == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected_usd"),
    [
        # No tier named: the model's own default, not its ceiling.
        ({"model": IMAGE_MODEL.id, "prompt": "a cat"}, 0.1),
        ({"model": IMAGE_MODEL.id, "resolution": "1K", "quality": "low"}, 0.04),
        ({"model": IMAGE_MODEL.id, "resolution": "2K", "quality": "high"}, 0.4),
        # A tier the model never declared is billed at the ceiling.
        ({"model": IMAGE_MODEL.id, "resolution": "4K"}, 0.4),
    ],
)
async def test_charge_uses_the_tier_the_request_asked_for(
    body: dict, expected_usd: float
) -> None:
    engine = await _engine()
    _, snapshot = await _forward(
        engine,
        "v1/images/generations",
        _upstream(
            json.dumps({"data": [{"b64_json": "a"}]}).encode(), "application/json"
        ),
        model=TIERED_MODEL,
        body=body,
    )

    # sats_pricing.image_output is the ceiling in sats; a tier scales against max_usd.
    expected_msats = math.ceil(
        SATS_PER_IMAGE * (expected_usd / PRICE_BOOK.max_usd) * 1000
    )
    _, spent, reserved, _ = await _ledger(engine, snapshot)
    assert spent == expected_msats
    assert reserved == 0


@pytest.mark.asyncio
async def test_reservation_holds_the_requested_tier_not_the_ceiling() -> None:
    ceiling = await calculate_discounted_max_cost(
        999_999,
        {"model": TIERED_MODEL.id, "resolution": "2K", "quality": "high"},
        model_obj=TIERED_MODEL,
    )
    cheapest = await calculate_discounted_max_cost(
        999_999,
        {"model": TIERED_MODEL.id, "resolution": "1K", "quality": "low"},
        model_obj=TIERED_MODEL,
    )

    assert ceiling == math.ceil(SATS_PER_IMAGE * 1000)
    assert cheapest == math.ceil(SATS_PER_IMAGE * (0.04 / 0.4) * 1000)


def test_price_book_survives_a_database_round_trip() -> None:
    row = ModelRow(
        id=TIERED_MODEL.id,
        upstream_provider_id=1,
        name=TIERED_MODEL.name,
        created=0,
        description="",
        context_length=0,
        architecture=TIERED_MODEL.architecture.json(),
        pricing=TIERED_MODEL.pricing.json(),
        image_pricing=PRICE_BOOK.json(),
    )

    restored = _row_to_model(row).image_pricing

    assert restored is not None
    assert restored.max_usd == pytest.approx(0.4)
    assert restored.default_resolution == "1K"
    assert restored.default_quality == "medium"
    assert [(t.resolution, t.quality, t.usd) for t in restored.tiers] == [
        ("1K", "low", 0.04),
        ("1K", "medium", 0.1),
        ("2K", "high", 0.4),
    ]


@pytest.mark.asyncio
async def test_reservation_is_sized_from_the_requested_batch() -> None:
    single = await calculate_discounted_max_cost(
        999_999, {"model": IMAGE_MODEL.id}, model_obj=IMAGE_MODEL
    )
    batch = await calculate_discounted_max_cost(
        999_999, {"model": IMAGE_MODEL.id, "n": 3}, model_obj=IMAGE_MODEL
    )

    assert single == int(SATS_PER_IMAGE * 1000)
    assert batch == int(3 * SATS_PER_IMAGE * 1000)


# A chat model the upstream can also serve on the images API (OpenRouter's
# google/gemini-2.5-flash-image): its ``image_output`` is a per-token rate.
CHAT_IMAGE_MODEL = IMAGE_MODEL.copy(
    update={
        "architecture": IMAGE_MODEL.architecture.copy(
            update={"output_modalities": ["image", "text"]}
        ),
        "sats_pricing": Pricing(prompt=0.0003, completion=0.0025, image_output=0.03),
    }
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "extra"),
    [
        (UNPRICED_MODEL, {}),
        (CHAT_IMAGE_MODEL, {}),
        (IMAGE_MODEL, {"stream": True}),
    ],
)
async def test_image_route_refuses_what_it_cannot_bill(
    model: Model, extra: dict
) -> None:
    upstream = MagicMock(forward_request=AsyncMock(), base_url="https://api.example")
    request = MagicMock(method="POST", headers={"authorization": "Bearer sk-x"})
    request.state.request_id = "req-image"
    mock_request_stream(request, json.dumps({**BODY, **extra}).encode())

    with (
        patch.object(proxy_module, "get_candidates", return_value=[(model, upstream)]),
        patch_proxy_session(MagicMock()),
    ):
        response = await proxy_module.proxy(request, "v1/images/generations")

    assert response.status_code == 400
    upstream.forward_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [{"enhance_prompt": True}, {"enable_web_search": True}],
)
async def test_venice_refuses_options_it_charges_extra_credits_for(
    extra: dict,
) -> None:
    upstream = VeniceUpstreamProvider(api_key="k")
    request = MagicMock(method="POST", headers={"authorization": "Bearer sk-x"})
    request.state.request_id = "req-image"
    mock_request_stream(request, json.dumps({**BODY, **extra}).encode())

    with (
        patch.object(
            proxy_module, "get_candidates", return_value=[(IMAGE_MODEL, upstream)]
        ),
        patch.object(upstream, "forward_request", AsyncMock()) as forward,
        patch_proxy_session(MagicMock()),
    ):
        response = await proxy_module.proxy(request, "v1/image/generate")

    assert response.status_code == 400
    assert next(iter(extra)) in bytes(response.body).decode()
    forward.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("image_count", [1, 2])
async def test_venice_auto_quality_matches_omission(image_count: int) -> None:
    engine = await _engine()
    upstream = VeniceUpstreamProvider(api_key="k", provider_fee=1.0)
    body = {**BODY, "n": image_count}
    payload: dict[str, object]
    if image_count == 1:
        expected_path = "/api/v1/images/generations"
        expected_body = body
        payload = {"data": [{"b64_json": "a"}]}
    else:
        expected_path = "/api/v1/image/generate"
        expected_body = {**BODY, "variants": image_count, "format": "png"}
        payload = {"images": ["a", "b"]}

    send = AsyncMock(
        side_effect=lambda *args, **kwargs: _upstream(
            json.dumps(payload).encode(), "application/json"
        )
    )
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            session.add(ApiKey(hashed_key="key", balance=BALANCE))
            await session.commit()

        with (
            patch.object(
                proxy_module, "get_candidates", return_value=[(TIERED_MODEL, upstream)]
            ),
            patch.object(proxy_module.settings, "fixed_pricing", False),
            patch.object(proxy_module.settings, "image_max_request_usd", 0.0003),
            patch.object(proxy_module, "sats_usd_price", return_value=0.0005),
            patch.object(
                proxy_module, "pay_for_request", wraps=pay_for_request
            ) as hold,
            patch.object(
                proxy_module,
                "create_session",
                side_effect=lambda: AsyncSession(engine, expire_on_commit=False),
            ),
            patch("httpx.AsyncClient.send", send),
        ):
            for request_body in (body, {**body, "quality": "auto"}):
                request = MagicMock(
                    method="POST",
                    headers={"authorization": "Bearer sk-key"},
                    query_params={},
                )
                request.state.request_id = None
                mock_request_stream(request, json.dumps(request_body).encode())
                response = await proxy_module.proxy(request, "v1/images/generations")

                assert response.status_code == 200, await _drain(response)
                assert len(json.loads(await _drain(response))["data"]) == image_count

        expected_charge = 250 * image_count
        assert [call.args[1] for call in hold.await_args_list] == [expected_charge] * 2
        assert [
            (call.args[0].url.path, json.loads(call.args[0].content))
            for call in send.await_args_list
        ] == [(expected_path, expected_body)] * 2

        async with AsyncSession(engine) as session:
            key = await session.get(ApiKey, "key")
            assert key is not None
            assert key.total_spent == 2 * expected_charge
            assert key.reserved_balance == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "quality"),
    [("v1/images/generations", "hd"), ("v1/image/generate", "auto")],
)
async def test_venice_refuses_a_quality_the_model_does_not_price(
    path: str, quality: str
) -> None:
    upstream = VeniceUpstreamProvider(api_key="k")
    request = MagicMock(method="POST", headers={"authorization": "Bearer sk-x"})
    request.state.request_id = "req-image"
    body = {"model": TIERED_MODEL.id, "prompt": "a cat", "quality": quality}
    mock_request_stream(request, json.dumps(body).encode())

    with (
        patch.object(
            proxy_module, "get_candidates", return_value=[(TIERED_MODEL, upstream)]
        ),
        patch.object(proxy_module, "pay_for_request", AsyncMock()) as hold,
        patch.object(upstream, "forward_request", AsyncMock()) as forward,
        patch_proxy_session(MagicMock()),
    ):
        response = await proxy_module.proxy(request, path)

    assert response.status_code == 400
    assert "quality must be one of" in bytes(response.body).decode()
    hold.assert_not_awaited()
    forward.assert_not_awaited()


def test_venice_forwards_those_options_when_disabled() -> None:
    upstream = VeniceUpstreamProvider(api_key="k")
    upstream.check_image_request(
        {"enhance_prompt": False, "enable_web_search": False}, IMAGE_MODEL
    )
    upstream.check_image_request({"prompt": "a cat"}, IMAGE_MODEL)


@pytest.mark.asyncio
async def test_venice_sends_a_tier_or_batch_to_its_native_route() -> None:
    """Venice's OpenAI route makes one picture at the model's default tier."""
    engine = await _engine()
    native = {"id": "gen-1", "images": ["a", "b"]}
    send = AsyncMock(
        return_value=_upstream(json.dumps(native).encode(), "application/json")
    )
    body = {
        "model": TIERED_MODEL.id,
        "prompt": "a cat",
        "quality": "low",
        "n": 2,
        "size": "1792x1024",
        "response_format": "url",
    }

    out, snapshot = await _forward(
        engine,
        "v1/images/generations",
        send.return_value,
        model=TIERED_MODEL,
        body=body,
        provider=VeniceUpstreamProvider(api_key="k", provider_fee=1.0),
        send=send,
    )

    assert send.await_args is not None
    sent = send.await_args.args[0]
    assert str(sent.url) == "https://api.venice.ai/api/v1/image/generate"
    assert json.loads(sent.content) == {
        "model": TIERED_MODEL.id,
        "prompt": "a cat",
        "quality": "low",
        "variants": 2,
        "width": 1792,
        "height": 1024,
        # The tier billed, so a long edge past 1536 is not made at 2K.
        "resolution": "1K",
        "format": "png",
    }
    answer = json.loads(out)
    # As the OpenAI route answers a url: the picture inline.
    assert answer["data"] == [
        {"url": "data:image/png;base64,a"},
        {"url": "data:image/png;base64,b"},
    ]
    _, spent, _, _ = await _ledger(engine, snapshot)
    assert spent == math.ceil(2 * SATS_PER_IMAGE * (0.04 / 0.4) * 1000)


@pytest.mark.asyncio
async def test_venice_keeps_a_plain_request_on_its_openai_route() -> None:
    engine = await _engine()
    payload = {"created": 1, "data": [{"url": "http://x"}]}
    send = AsyncMock(
        return_value=_upstream(json.dumps(payload).encode(), "application/json")
    )
    body = {"model": IMAGE_MODEL.id, "prompt": "a cat", "response_format": "url"}

    out, _ = await _forward(
        engine,
        "v1/images/generations",
        send.return_value,
        body=body,
        provider=VeniceUpstreamProvider(api_key="k", provider_fee=1.0),
        send=send,
    )

    assert send.await_args is not None
    sent = send.await_args.args[0]
    assert str(sent.url) == "https://api.venice.ai/api/v1/images/generations"
    assert json.loads(sent.content) == body
    assert json.loads(out) == payload


@pytest.mark.parametrize(
    ("book", "body", "native"),
    [
        # A pixel size the model does not price: made as billed.
        (PRICE_BOOK, {"size": "1024x1024"}, None),
        (None, {"quality": "high"}, None),
        (
            PRICE_BOOK,
            {"resolution": "2K", "moderation": "low"},
            {"resolution": "2K", "safe_mode": False, "format": "png"},
        ),
        (None, {"n": 2, "quality": "high"}, {"variants": 2, "format": "png"}),
    ],
)
def test_venice_sends_only_what_its_openai_route_cannot_make_natively(
    book: ImagePricing | None, body: dict, native: dict | None
) -> None:
    assert _native_image_request(body, book) == native


def test_venice_refuses_more_pictures_than_it_makes() -> None:
    upstream = VeniceUpstreamProvider(api_key="k")
    for body in ({"n": 5}, {"n": "5"}, {"variants": 5}):
        with pytest.raises(ImageRequestRefused):
            upstream.check_image_request(body, IMAGE_MODEL)
    upstream.check_image_request({"n": 4}, IMAGE_MODEL)


@pytest.mark.asyncio
async def test_unpriced_model_release_records_warning_metrics_and_pricing_source(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reset_image_settlement_metrics()
    engine = await _engine()
    record_outcome = MagicMock()
    with (
        caplog.at_level(logging.WARNING, logger="routstr.upstream.base"),
        patch("routstr.auth.record_terminal_outcome", record_outcome),
    ):
        _, snapshot = await _forward(
            engine,
            "v1/images/generations",
            _upstream(
                json.dumps({"data": [{"b64_json": "a"}]}).encode(),
                "application/json",
            ),
            model=UNPRICED_MODEL,
        )

    balance, spent, reserved, _ = await _ledger(engine, snapshot)
    assert spent == 0
    assert balance == BALANCE
    assert reserved == 0

    warnings = [
        r
        for r in caplog.records
        if r.name == "routstr.upstream.base" and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert warnings[0].event == "image_unbilled_release"  # type: ignore[attr-defined]
    assert warnings[0].settlement_reason == "unpriced_model"  # type: ignore[attr-defined]
    assert warnings[0].released_msats == RESERVED  # type: ignore[attr-defined]

    metrics = get_image_settlement_metrics()
    assert metrics["by_reason"] == {"unpriced_model": 1}
    assert metrics["unbilled_releases_total"] == 1
    assert metrics["unbilled_images_total"] == 1
    assert metrics["unbilled_released_msats_total"] == RESERVED

    record_outcome.assert_called_once()
    assert record_outcome.call_args.args[0].pricing_source == "image_unpriced"
    assert record_outcome.call_args.kwargs["revenue_msats"] == 0


@pytest.mark.asyncio
async def test_empty_image_response_records_no_unbilled_warning_or_counter(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reset_image_settlement_metrics()
    engine = await _engine()
    record_outcome = MagicMock()
    with (
        caplog.at_level(logging.WARNING, logger="routstr.upstream.base"),
        patch("routstr.auth.record_terminal_outcome", record_outcome),
    ):
        _, snapshot = await _forward(
            engine,
            "v1/images/generations",
            _upstream(json.dumps({"data": []}).encode(), "application/json"),
        )

    balance, spent, reserved, _ = await _ledger(engine, snapshot)
    assert spent == 0
    assert balance == BALANCE
    assert reserved == 0
    assert [
        r
        for r in caplog.records
        if r.name == "routstr.upstream.base" and r.levelno == logging.WARNING
    ] == []

    metrics = get_image_settlement_metrics()
    assert metrics["by_reason"] == {"no_images": 1}
    assert metrics["unbilled_releases_total"] == 0
    assert metrics["fallbacks_total"] == 0

    record_outcome.assert_called_once()
    assert record_outcome.call_args.args[0].pricing_source == "image_no_images"
    assert record_outcome.call_args.kwargs["revenue_msats"] == 0


def _x_cashu_image_models() -> list[tuple[str, Model]]:
    trusted = IMAGE_MODEL.copy(
        update={
            "id": "img-trusted",
            "image_pricing": ImagePricing(
                max_usd=1.0,
                tiers=[ImagePriceTier(usd=0.04)],
                unit="image",
                trust_upstream_cost=True,
            ),
        }
    )
    token = IMAGE_MODEL.copy(
        update={
            "id": "img-token",
            "image_pricing": ImagePricing(
                max_usd=1.0,
                tiers=[ImagePriceTier(resolution="1K", quality="low", usd=0.01)],
                default_resolution="1K",
                default_quality="low",
                resolutions=["1K"],
                qualities=["low"],
                unit="token",
                output_token_usd=0.00003,
            ),
        }
    )
    pinned = IMAGE_MODEL.copy(
        update={
            "id": "img-pinned",
            "image_pricing": ImagePricing(
                max_usd=0.09,
                tiers=[ImagePriceTier(usd=0.09)],
                unit="image",
                trust_upstream_cost=True,
                endpoint_tag="seed",
                unreported_cost_usd=0.045,
            ),
        }
    )
    return [
        ("flat", IMAGE_MODEL),
        ("missing_cost_trusted", trusted),
        ("missing_tokens_unit", token),
        ("pinned_unreported_fallback", pinned),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "v1/images/generations",
        "v1/images/edits",
        "v1/images/variations",
        "v1/image/generate",
        "v1/image/edit",
        "v1/image/inpaint",
        "v1/image/upscale",
    ],
)
async def test_x_cashu_refuses_every_image_path_before_token_redemption(
    path: str, caplog: pytest.LogCaptureFixture
) -> None:
    """X-Cashu image endpoints have no image settlement handler and must fail
    closed before redeeming the caller's token."""
    reset_image_settlement_metrics()
    assert _x_cashu_path_has_settlement_handler(path) is False

    provider = BaseUpstreamProvider(
        base_url="http://upstream", api_key="k", provider_fee=1.0
    )
    request = MagicMock()
    request.method = "POST"
    request.headers = {"x-cashu": "cashuA-unredeemed-token"}
    request.state.request_id = "req-xcashu-img"

    redeem = AsyncMock()
    send = AsyncMock()
    with (
        caplog.at_level(logging.WARNING, logger="routstr.upstream.base"),
        patch("routstr.upstream.base.recieve_token", redeem),
        patch("httpx.AsyncClient.send", send),
    ):
        response = await provider.handle_x_cashu(
            request,
            "cashuA-unredeemed-token",
            path,
            RESERVED,
            IMAGE_MODEL,
            request_body=json.dumps(BODY).encode(),
        )

    assert response.status_code == 400
    payload = json.loads(bytes(response.body))
    assert payload["error"]["code"] == "x_cashu_unsupported_endpoint"
    redeem.assert_not_awaited()
    send.assert_not_awaited()

    warnings = [
        r
        for r in caplog.records
        if r.name == "routstr.upstream.base" and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert warnings[0].is_image_generation is True  # type: ignore[attr-defined]
    assert warnings[0].path == path  # type: ignore[attr-defined]
    assert warnings[0].model == IMAGE_MODEL.id  # type: ignore[attr-defined]

    metrics = get_image_settlement_metrics()
    assert metrics["unbilled_releases_total"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "model"),
    _x_cashu_image_models(),
    ids=[label for label, _ in _x_cashu_image_models()],
)
async def test_proxy_x_cashu_rejects_image_billing_modes_without_redemption(
    label: str, model: Model
) -> None:
    """Through proxy._proxy, X-Cashu requests for flat, trusted-cost,
    token-unit, and pinned-endpoint image models are rejected before token
    redemption so no unbilled image release can occur on X-Cashu."""
    reset_image_settlement_metrics()
    upstream = BaseUpstreamProvider(
        base_url="http://upstream", api_key="k", provider_fee=1.0
    )
    request = MagicMock()
    request.method = "POST"
    request.headers = {"x-cashu": "cashuA-token"}
    request.state.request_id = f"req-xcashu-{label}"
    body = {"model": model.id, "prompt": "a cat"}
    raw_body = json.dumps(body).encode()

    redeem = AsyncMock()
    send = AsyncMock()
    with (
        patch.object(proxy_module, "get_candidates", return_value=[(model, upstream)]),
        patch.object(
            proxy_module, "get_max_cost_for_model", AsyncMock(return_value=RESERVED)
        ),
        patch.object(
            proxy_module,
            "calculate_discounted_max_cost",
            AsyncMock(return_value=RESERVED),
        ),
        patch.object(
            proxy_module, "check_token_balance", MagicMock(return_value=RESERVED)
        ),
        patch.object(proxy_module, "sats_usd_price", MagicMock(return_value=5.0e-4)),
        patch("routstr.upstream.base.recieve_token", redeem),
        patch("httpx.AsyncClient.send", send),
    ):
        response = await proxy_module._proxy(
            request, "v1/images/generations", MagicMock(), raw_body
        )

    assert response.status_code == 400
    payload = json.loads(bytes(response.body))
    assert payload["error"]["code"] == "x_cashu_unsupported_endpoint"
    redeem.assert_not_awaited()
    send.assert_not_awaited()
    assert get_image_settlement_metrics()["unbilled_releases_total"] == 0
