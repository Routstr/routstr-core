"""OpenAI image input estimates, not image generation or provider-reported usage."""

import math
import re

# https://developers.openai.com/api/docs/guides/images-vision/#calculating-costs
_TILE_PRICES = {
    "gpt-4o": (85, 170),
    "gpt-4o-mini": (2833, 5667),
    "gpt-4.1": (85, 170),
    "gpt-5": (70, 140),
    "gpt-5.1": (70, 140),
    "o1": (75, 150),
    "o1-pro": (75, 150),
    "o3": (75, 150),
}


def tile_tokens(width: int, height: int, detail: str, base: int, tile: int) -> int:
    if detail == "low":
        return base
    # Do not enlarge small inputs. Only the *short* side is limited to 768.
    short, long = sorted((width, height))
    scale = min(1.0, 2048 / long, 768 / short)
    tiles = max(1, math.ceil(int(short * scale) / 512)) * math.ceil(
        int(long * scale) / 512
    )
    return base + tile * tiles


def _patch_count(width: int, height: int, limit: int, budget: int) -> int:
    scale = min(1.0, limit / max(width, height))
    w, h = max(1, round(width * scale)), max(1, round(height * scale))
    patches = math.ceil(w / 32) * math.ceil(h / 32)
    if patches <= budget:
        return patches
    # Fit whole patches on the limiting axis. The other dimension is
    # rounded down to integer pixels *before* counting partial patches.
    cols = math.isqrt(budget * w // h)
    rows = math.isqrt(budget * h // w)
    if not cols or not rows:
        return budget
    if cols * h <= rows * w:
        rows = math.ceil((32 * cols * h // w) / 32)
    else:
        cols = math.ceil((32 * rows * w // h) / 32)
    return min(budget, rows * cols)


def vision_tokens(model: str, size: tuple[int, int] | None, detail: str) -> int | None:
    """Return None for models without a known rule; never guess by substring."""
    name = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model.rsplit("/", 1)[-1])
    if name in _TILE_PRICES:
        base, tile = _TILE_PRICES[name]
        if size is None:
            return base if detail == "low" else base + 8 * tile
        return tile_tokens(*size, detail, base, tile)

    multiplier = 120
    if name in ("gpt-4.1-mini", "gpt-5.2"):
        limit, budget = 2048, 6144
        if name == "gpt-4.1-mini":
            multiplier = 162
    elif name in ("gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano"):
        if detail == "original":
            limit, budget = 6000, 10000
        else:
            limit, budget = 2048, 6144 if detail == "low" else 2500
    elif name in (
        "gpt-5.5",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gpt-6-astra",
    ):
        if detail == "low":
            limit, budget = 512, 256
        elif detail == "high":
            limit, budget = (65535 if name == "gpt-6-astra" else 2048), 2500
        else:
            limit, budget = (6000, 10000) if name == "gpt-5.5" else (65535, 30000)
    else:
        return None
    patches = (
        _patch_count(*size, limit, budget)
        if size
        else min(budget, math.ceil(limit / 32) ** 2)
    )
    return (patches * multiplier + 99) // 100
