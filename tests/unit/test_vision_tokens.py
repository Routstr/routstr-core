import base64
from io import BytesIO
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from routstr.core.lifecycle import RequestLifetime, request_lifetime
from routstr.payment.helpers import RequestBodyEstimateCache, estimate_prompt_tokens
from routstr.payment.vision_tokens import vision_tokens


@pytest.mark.parametrize(
    ("model", "size", "detail", "expected"),
    [
        ("openai/gpt-4o-mini-2024-07-18", (256, 256), "low", 2833),
        ("gpt-4o-mini", (256, 256), "high", 8500),
        ("gpt-4o", (2048, 768), "auto", 1445),
        ("gpt-4o", (768, 2048), "high", 1445),
        ("gpt-4o", (1, 4096), "high", 765),
        ("gpt-4.1", (4096, 4096), "low", 85),
        ("gpt-4.1-mini", (1024, 1024), "high", 1659),
        ("gpt-5.1", (512, 512), "high", 210),
        ("gpt-5.4", (2048, 2048), "auto", 3000),
        ("gpt-5.4", (2048, 2048), "low", 4916),
        ("gpt-5.5", (2048, 2048), "auto", 4916),
        ("gpt-5.5", (2048, 2048), "low", 308),
        ("gpt-5.5", (6000, 6000), "original", 12000),
        ("gpt-6-astra", (4096, 512), "high", 2458),
        ("gpt-4o-mini", None, "high", 48169),
        ("not-gpt-4o-mini", (256, 256), "low", None),
    ],
)
def test_vision_input_pricing(
    model: str, size: tuple[int, int] | None, detail: str, expected: int | None
) -> None:
    assert vision_tokens(model, size, detail) == expected


def _image(index: int) -> dict:
    buf = BytesIO()
    Image.new("RGB", (8, 8), index).save(buf, format="PNG")
    url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    return {"type": "image_url", "image_url": {"url": url, "detail": "low"}}


async def test_reservation_and_settlement_share_measurements_not_candidate_prices() -> (
    None
):
    body = {"model": "alias", "messages": [{"role": "user", "content": [_image(1)]}]}
    token = request_lifetime.set(RequestLifetime())
    try:
        cache = RequestBodyEstimateCache(body)
        with patch.object(Image, "open", wraps=Image.open) as opened:
            regular, regular_image = await cache.get("gpt-4o")
            mini, mini_image = await cache.get("openai/gpt-4o-mini")
            assert regular_image == 85
            assert mini_image == 2833
            assert mini - regular == 2833 - 85
            assert estimate_prompt_tokens(body, "gpt-4o-mini") == mini
            assert opened.call_count == 1
    finally:
        request_lifetime.reset(token)


async def test_over_budget_inline_image_counts_as_text_and_is_not_reopened() -> None:
    parts = [_image(index) for index in range(1001)]
    body = {"messages": [{"role": "user", "content": parts}]}
    token = request_lifetime.set(RequestLifetime())
    try:
        with patch.object(Image, "open", wraps=Image.open) as opened:
            total, images = await RequestBodyEstimateCache(body).get("gpt-4o")
            assert images == 1000 * 85
            assert total == estimate_prompt_tokens(body, "gpt-4o")
            assert opened.call_count == 1000
            last = parts[-1]["image_url"]["url"]
            parts[-1]["image_url"]["url"] = ""
            assert total - estimate_prompt_tokens(body, "gpt-4o") >= len(last) // 3
    finally:
        request_lifetime.reset(token)


async def test_response_transform_failure_does_not_double_count_inline_images() -> None:
    url = _image(1)["image_url"]["url"]
    part = {"type": "input_image", "image_url": url, "detail": "low"}
    body = {"input": [{"role": "user", "content": [part]}]}
    with (
        patch("routstr.payment.helpers.responses_input_to_messages", return_value=None),
        patch(
            "routstr.payment.helpers._fetch_image_from_url", new_callable=AsyncMock
        ) as fetch,
    ):
        _, images = await RequestBodyEstimateCache(body).get("gpt-4o-mini")
    assert images == 2833
    fetch.assert_not_awaited()
