"""xAI reports reasoning tokens beside the output count; the key must pay for them."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
import pytest
from fastapi import Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from routstr.auth import pay_for_request
from routstr.core.db import ApiKey
from routstr.payment.models import Architecture, Model, Pricing
from routstr.upstream.xai import XAIUpstreamProvider

BALANCE = 1_000_000
RESERVED = 50_000
# 32 input at 2 msat + (9 visible + 110 reasoning) output at 6 msat.
EXPECTED_CHARGE = 32 * 2 + (9 + 110) * 6

CHAT_USAGE = {
    "prompt_tokens": 32,
    "completion_tokens": 9,
    "total_tokens": 151,
    "completion_tokens_details": {"reasoning_tokens": 110},
}
RESPONSES_USAGE = {
    "input_tokens": 32,
    "output_tokens": 9,
    "total_tokens": 151,
    "input_tokens_details": {"cached_tokens": 0},
    "output_tokens_details": {"reasoning_tokens": 110},
}


def _model() -> Model:
    return Model(
        id="x-ai/grok-test",
        name="Grok",
        created=0,
        description="",
        context_length=256_000,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=2e-6, completion=6e-6),
        sats_pricing=Pricing(prompt=0.002, completion=0.006),
    )


def _sse(*events: dict) -> bytes:
    return b"".join(f"data: {json.dumps(event)}\n\n".encode() for event in events)


def _upstream_reply(endpoint: str, stream: bool, output_count: int) -> httpx.Response:
    body: dict[str, object]
    if endpoint == "responses":
        body = {
            "id": "resp_1",
            "object": "response",
            "model": "grok-test",
            "status": "completed",
            "output": [],
            "usage": {**RESPONSES_USAGE, "output_tokens": output_count},
        }
        events = _sse({"type": "response.completed", "response": body})
    else:
        chat_usage = {**CHAT_USAGE, "completion_tokens": output_count}
        body = {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "model": "grok-test",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "hi"},
                    "finish_reason": "stop",
                }
            ],
            "usage": chat_usage,
        }
        chunk: dict[str, object] = {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "model": "grok-test",
        }
        delta = {"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}
        events = _sse(
            {**chunk, "choices": [delta]},
            {**chunk, "choices": [], "usage": chat_usage},
        )
    request = httpx.Request("POST", f"https://api.x.ai/v1/{endpoint}")
    if not stream:
        return httpx.Response(200, json=body, request=request)
    return httpx.Response(
        200,
        content=events + b"data: [DONE]\n\n",
        headers={"content-type": "text/event-stream"},
        request=request,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("endpoint", ["chat/completions", "responses"])
@pytest.mark.parametrize("output_count", [9, 119], ids=["separate", "included"])
async def test_xai_reasoning_tokens_are_charged(
    endpoint: str, stream: bool, output_count: int
) -> None:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)

    @asynccontextmanager
    async def session_factory() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(engine, expire_on_commit=False) as new_session:
            yield new_session

    provider = XAIUpstreamProvider("test-key")
    with (
        patch("routstr.auth.create_session", session_factory),
        patch("routstr.upstream.base.create_session", session_factory),
        patch("routstr.payment.cost_calculation.sats_usd_price", return_value=0.001),
    ):
        async with session_factory() as session:
            key = ApiKey(hashed_key="key", balance=BALANCE)
            session.add(key)
            await session.commit()
            snapshot = await pay_for_request(key, RESERVED, session)
            upstream = _upstream_reply(endpoint, stream, output_count)
            response: Response | StreamingResponse
            if stream:
                streaming = (
                    provider.handle_streaming_responses_completion
                    if endpoint == "responses"
                    else provider.handle_streaming_chat_completion
                )
                response = await streaming(
                    upstream,
                    key,
                    RESERVED,
                    model_obj=_model(),
                    reservation_snapshot=snapshot,
                )
                assert isinstance(response, StreamingResponse)
                async for _ in response.body_iterator:
                    pass
            else:
                buffered = (
                    provider.handle_non_streaming_responses_completion
                    if endpoint == "responses"
                    else provider.handle_non_streaming_chat_completion
                )
                await buffered(
                    upstream,
                    key,
                    session,
                    RESERVED,
                    model_obj=_model(),
                    reservation_snapshot=snapshot,
                )

        async with session_factory() as session:
            settled = await session.get(ApiKey, "key")
            assert settled is not None
            assert BALANCE - settled.balance == EXPECTED_CHARGE
            assert settled.reserved_balance == 0
    await engine.dispose()
