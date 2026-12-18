"""The up-front reservation covers every prompt of a batched request.

``max_prompt_cost`` bounds one prompt by the context window. Legacy
/completions ``prompt`` arrays and /embeddings ``input`` arrays send each item
as its own prompt, so the batch can be billed far above that ceiling. A hold
capped at one prompt lets a small X-Cashu token or low-balance key run the
batch and have the overrun written off.
"""

import os
from typing import Any
from unittest.mock import Mock, patch

import pytest

os.environ.setdefault("UPSTREAM_BASE_URL", "http://test")
os.environ.setdefault("UPSTREAM_API_KEY", "test")

from routstr.core.settings import settings  # noqa: E402
from routstr.payment.helpers import (  # noqa: E402
    batched_prompt_count,
    calculate_discounted_max_cost,
    estimate_prompt_tokens,
)
from routstr.payment.models import Pricing  # noqa: E402

PROMPT_SATS = 0.001
MAX_PROMPT_SATS = 200.0
MAX_COST_MSATS = 500_000
# ~500k estimated tokens each: above the 200k-token single-prompt ceiling.
BIG_PROMPT = "word " * 300_000


def _model() -> Mock:
    model_obj = Mock()
    model_obj.sats_pricing = Pricing(
        prompt=PROMPT_SATS,
        completion=0.002,
        max_prompt_cost=MAX_PROMPT_SATS,
        max_completion_cost=300.0,
        max_cost=MAX_COST_MSATS / 1000,
    )
    model_obj.top_provider = None
    model_obj.context_length = None
    model_obj.usage_multipliers = None
    return model_obj


async def _reservation(body: dict[str, Any], path: str) -> int:
    with (
        patch.object(settings, "fixed_pricing", False),
        patch.object(settings, "tolerance_percentage", 0),
        patch.object(settings, "min_request_msat", 1),
    ):
        return await calculate_discounted_max_cost(
            MAX_COST_MSATS, body, _model(), path=path
        )


def _estimated_prompt_msats(body: dict[str, Any]) -> float:
    return estimate_prompt_tokens(body) * PROMPT_SATS * 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["completions", "/v1/completions"])
async def test_legacy_completion_batch_reserves_every_prompt(path: str) -> None:
    body = {"model": "m", "prompt": [BIG_PROMPT] * 10, "max_tokens": 10}
    assert await _reservation(body, path) >= _estimated_prompt_msats(body)


@pytest.mark.asyncio
async def test_embeddings_batch_reserves_every_input() -> None:
    body = {"model": "m", "input": [BIG_PROMPT] * 10}
    assert await _reservation(body, "embeddings") >= _estimated_prompt_msats(body)


@pytest.mark.asyncio
async def test_token_id_batch_reserves_every_prompt() -> None:
    body = {"model": "m", "input": [list(range(300_000))] * 3}
    assert await _reservation(body, "embeddings") >= _estimated_prompt_msats(body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "path"),
    [
        # A single prompt over the context is rejected upstream, not billed.
        ({"model": "m", "prompt": BIG_PROMPT, "max_tokens": 10}, "completions"),
        ({"model": "m", "input": BIG_PROMPT}, "embeddings"),
        (
            {"model": "m", "messages": [{"role": "user", "content": BIG_PROMPT}]},
            "chat/completions",
        ),
    ],
)
async def test_single_prompt_hold_stays_at_the_ceiling(
    body: dict[str, Any], path: str
) -> None:
    assert await _reservation(body, path) <= MAX_COST_MSATS


@pytest.mark.asyncio
async def test_small_batch_still_gets_the_prompt_discount() -> None:
    body = {"model": "m", "input": ["hello", "world"]}
    assert await _reservation(body, "embeddings") < MAX_COST_MSATS


@pytest.mark.parametrize(
    ("body", "path", "expected"),
    [
        ({"prompt": ["a", "b", "c"]}, "completions", 3),
        ({"prompt": [1, 2, 3]}, "completions", 1),
        ({"prompt": [[1, 2], [3]]}, "v1/completions", 2),
        ({"input": ["a", "b"]}, "embeddings", 2),
        ({"input": "a"}, "embeddings", 1),
        ({"input": ["a", "b"]}, "responses", 1),
        ({"messages": [{"role": "user", "content": "a"}] * 3}, "chat/completions", 1),
    ],
)
def test_batched_prompt_count(body: dict[str, Any], path: str, expected: int) -> None:
    assert batched_prompt_count(body, path) == expected
