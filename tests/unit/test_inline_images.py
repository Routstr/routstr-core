import base64
from io import BytesIO
from unittest.mock import patch

import pytest
from PIL import Image, PngImagePlugin

from routstr.payment.inline_images import inline_pictures, picture_size

_RAW = "YWJj"
_URL = f"data:image/png;base64,{_RAW}"
_CHAT = {"type": "image_url", "image_url": {"url": _URL, "detail": "low"}}
_INPUT = {"type": "input_image", "image_url": _URL, "detail": "original"}
_SOURCE = {"type": "base64", "media_type": "image/png", "data": _RAW}
_IMAGE = {"type": "image", "source": _SOURCE}
_SCREENSHOT = {"type": "computer_screenshot", "image_url": _URL}


def test_inline_pictures_chat_and_messages() -> None:
    body = {
        "messages": [
            {"role": "user", "content": [_CHAT, _IMAGE]},
            {"content": [_INPUT, {"type": "image_url", "image_url": _URL}]},
            {
                "role": "user",
                "content": [{"type": "tool_result", "content": [_IMAGE]}],
            },
        ]
    }
    assert list(inline_pictures(body)) == [
        (_URL, "low"),
        (_RAW, "auto"),
        (_URL, "original"),
        (_URL, "auto"),
        (_RAW, "auto"),
    ]


def test_inline_pictures_responses_messages_and_call_outputs() -> None:
    nested = {"type": "input_image", "image_url": {"url": _URL, "detail": "low"}}
    body = {
        "input": [
            {"role": "user", "content": [_INPUT]},
            {"type": "message", "role": "user", "content": [nested]},
            {"content": [{**nested, "detail": "high"}]},
            {"type": "function_call_output", "output": [{**_INPUT, "detail": None}]},
            {"type": "computer_call_output", "output": _SCREENSHOT},
        ]
    }
    assert list(inline_pictures(body)) == [
        (_URL, "original"),
        (_URL, "low"),
        (_URL, "high"),
        (_URL, "auto"),
        (_URL, "auto"),
    ]


def test_inline_pictures_does_not_read_function_call_output_field() -> None:
    call = {"type": "function_call", "name": "f", "output": [_INPUT]}
    assert list(inline_pictures({"input": [call]})) == []


def test_inline_pictures_does_not_walk_arbitrary_content_or_output() -> None:
    result = {"type": "tool_result", "content": [_IMAGE]}
    body = {
        "tools": [_IMAGE],
        "system": [_IMAGE],
        "messages": [
            {"role": "assistant", "content": [_CHAT]},
            {"role": "user", "content": _CHAT},
            {"type": "tool_use", "content": [_IMAGE]},
            {
                "role": "user",
                "content": [
                    {"type": "text", "content": [_CHAT]},
                    {"type": "tool_use", "output": [_CHAT]},
                    {"type": "tool_result", "content": [result, _CHAT]},
                    _SCREENSHOT,
                ],
            },
        ],
        "input": [
            _INPUT,
            {"type": "function_call", "role": "user", "content": [_INPUT]},
            {"role": "user", "content": [_CHAT, _SCREENSHOT], "output": [_INPUT]},
            {"type": "function_call_output", "content": [_INPUT], "output": _INPUT},
            {"type": "computer_call_output", "output": [_SCREENSHOT]},
        ],
    }
    assert list(inline_pictures(body)) == []


def test_inline_pictures_requires_declared_inline_image_sources() -> None:
    content = [
        {**_IMAGE, "source": {**_SOURCE, "type": "url"}},
        {**_IMAGE, "source": {**_SOURCE, "media_type": "text/plain"}},
        {**_IMAGE, "type": "document"},
        {**_CHAT, "image_url": {"url": "https://example.org/i.png"}},
        {**_INPUT, "image_url": _URL.replace("image/png", "text/plain")},
        {**_INPUT, "image_url": _URL.replace(";base64", "")},
        {"type": "input_image", "file_id": "file-1"},
        {"type": "input_image", "source": _SOURCE},
        {"type": "image", "image_url": _URL},
        None,
    ]
    assert list(inline_pictures({"messages": [{"content": content}]})) == []


def _encoded_picture(fmt: str) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (192, 96), "teal").save(buffer, format=fmt)
    return buffer.getvalue()


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "WEBP"])
def test_picture_size_accepts_complete_but_not_truncated_images(fmt: str) -> None:
    image = _encoded_picture(fmt)
    raw = base64.b64encode(image).decode()
    assert picture_size(raw) == (192, 96)
    assert picture_size(f"data:image/{fmt.lower()};base64,{raw}") == (192, 96)
    for truncated in (image[: len(image) // 2], image[:-1]):
        assert picture_size(base64.b64encode(truncated).decode()) is None


def test_picture_size_verifies_png_without_loading_pixels() -> None:
    png = _encoded_picture("PNG")
    with (
        patch.object(Image, "open", wraps=Image.open) as opened,
        patch.object(PngImagePlugin.PngImageFile, "load") as load,
    ):
        assert picture_size(base64.b64encode(png).decode()) == (192, 96)
        opened.assert_called_once()
        load.assert_not_called()

    damaged = bytearray(png)
    damaged[png.index(b"IDAT") + 4] ^= 1
    assert picture_size(base64.b64encode(damaged).decode()) is None


def test_picture_size_rejects_malformed_or_unsupported_images() -> None:
    raw = base64.b64encode(_encoded_picture("PNG")).decode()
    assert picture_size("data:text/plain;base64," + raw) is None
    assert picture_size("!" + raw) is None
    assert picture_size(base64.b64encode(_encoded_picture("BMP")).decode()) is None
