"""Locate provider-visible inline pictures and inspect them without loading pixels."""

import base64
from collections.abc import Iterator
from io import BytesIO

from PIL import Image

_MEDIA_TYPES = ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp")
_DATA_URLS = tuple(f"data:{media_type};base64," for media_type in _MEDIA_TYPES)


def _parts(value: object) -> Iterator[dict]:
    if isinstance(value, list):
        for part in value:
            if isinstance(part, dict):
                yield part


def _url_picture(part: dict) -> Iterator[tuple[str, str]]:
    url = part.get("image_url")
    detail = part.get("detail")
    if isinstance(url, dict):
        if part["type"] == "input_image":
            detail = detail or url.get("detail")
        else:
            detail = url.get("detail")
        url = url.get("url")
    if isinstance(url, str) and url.startswith(_DATA_URLS):
        yield url, detail if isinstance(detail, str) and detail else "auto"


def _messages_picture(part: dict) -> Iterator[tuple[str, str]]:
    source = part.get("source")
    if (
        part.get("type") == "image"
        and isinstance(source, dict)
        and source.get("type") == "base64"
        and source.get("media_type") in _MEDIA_TYPES
    ):
        data = source.get("data")
        if isinstance(data, str) and data and not data.startswith("data:"):
            yield data, "auto"


def inline_pictures(body: dict) -> Iterator[tuple[str, str]]:
    """Follow only message and tool-result slots, never arbitrary content/output keys."""
    for message in _parts(body.get("messages")):
        if message.get("role", "user") != "user" or "type" in message:
            continue
        for part in _parts(message.get("content")):
            if part.get("type") in ("image_url", "input_image"):
                yield from _url_picture(part)
            elif part.get("type") == "tool_result":
                for result in _parts(part.get("content")):
                    yield from _messages_picture(result)
            else:
                yield from _messages_picture(part)

    for item in _parts(body.get("input")):
        kind = item.get("type", "message")
        if kind == "message" and item.get("role", "user") == "user":
            content = item.get("content")
        elif kind == "function_call_output":
            content = item.get("output")
        elif kind == "computer_call_output":
            output = item.get("output")
            if isinstance(output, dict) and output.get("type") == "computer_screenshot":
                yield from _url_picture(output)
            continue
        else:
            continue
        for part in _parts(content):
            if part.get("type") == "input_image":
                yield from _url_picture(part)


def picture_size(data: str) -> tuple[int, int] | None:
    """Check container integrity in work proportional to the input, not pixel count."""
    if data.startswith(_DATA_URLS):
        data = data.partition(",")[2]
    try:
        raw = base64.b64decode(data, validate=True)
        with Image.open(BytesIO(raw), formats=("PNG", "JPEG", "GIF", "WEBP")) as image:
            # verify() checks PNG chunk CRCs up to IEND, but not the complete
            # trailer. Other decoders can accept just the header on open.
            if image.format == "PNG" and not raw.endswith(b"\0\0\0\0IEND\xaeB`\x82"):
                return None
            if image.format == "JPEG" and not raw.endswith(b"\xff\xd9"):
                return None
            if image.format == "GIF" and not raw.endswith(b"\0;"):
                return None
            if image.format == "WEBP" and int.from_bytes(raw[4:8], "little") + 8 != len(
                raw
            ):
                return None
            size = image.size
            image.verify()
            return size
    except Exception:
        # Untrusted base64 and Pillow plugins can fail in several different ways.
        return None
