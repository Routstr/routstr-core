"""An answer the provider broke off must not look complete to the client."""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from routstr.auth import ReservationSnapshot
from routstr.core.db import ApiKey
from routstr.core.lifecycle import RequestLifecycleMiddleware
from routstr.core.logging import AnswerCutFilter
from routstr.core.middleware import LoggingMiddleware
from routstr.upstream.base import BaseUpstreamProvider
from routstr.upstream.stream_ownership import ClosingStreamingResponse

SCOPE: Scope = {
    "type": "http",
    "asgi": {"spec_version": "2.4"},
    "method": "POST",
    "path": "/v1/chat/completions",
    "query_string": b"",
    "headers": [],
}


async def _serve(app: ASGIApp, *, leaves: asyncio.Event | None = None) -> list[Message]:
    sent: list[Message] = []

    async def receive() -> Message:
        await (leaves or asyncio.Event()).wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    stack = RequestLifecycleMiddleware(LoggingMiddleware(app))
    await stack({**SCOPE, "state": {}}, receive, send)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "ended"),
    [
        (httpx.ReadError("line dropped"), False),
        (RuntimeError("database is locked"), False),
        (RuntimeError("database is locked"), True),
    ],
)
async def test_only_an_answer_the_provider_ended_looks_complete(
    failure: Exception, ended: bool
) -> None:
    cut = not ended

    async def body() -> AsyncGenerator[bytes, None]:
        yield b"the words so far"
        raise failure

    with (
        patch("routstr.core.middleware.logger") as requests,
        patch("routstr.upstream.stream_ownership.logger") as relay,
    ):
        sent = await _serve(
            ClosingStreamingResponse(body(), ended=lambda: ended, cut_event=b"why")
        )
    # What uvicorn logs when an app returns without ending its response.
    record = logging.makeLogRecord(
        {"msg": "ASGI callable returned without completing response."}
    )

    assert [m["body"] for m in sent[1:] if m["body"]] == [
        b"the words so far",
        *([b"why"] if cut else []),
    ]
    assert sent[-1]["more_body"] is cut
    assert AnswerCutFilter().filter(record) is not cut
    assert requests.warning.called is cut
    assert relay.exception.called is not cut
    requests.error.assert_not_called()


@pytest.mark.asyncio
async def test_body_begins_for_a_client_that_left_before_the_first_word() -> None:
    """message_start reports the prompt the client owes."""
    leaves, begun = asyncio.Event(), []

    async def body() -> AsyncGenerator[bytes, None]:
        begun.append(True)
        yield b"message_start"

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        leaves.set()
        await asyncio.sleep(0.01)
        await ClosingStreamingResponse(body())(scope, receive, send)

    with patch("routstr.core.middleware.logger") as requests:
        assert await _serve(app, leaves=leaves) == []
    assert begun
    requests.error.assert_not_called()


FINISH: dict[str, dict[str, Any]] = {
    "chat": {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    "responses": {"type": "response.completed", "response": {"model": "m"}},
    "messages": {"type": "message_stop"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize("api", ["chat", "responses", "messages"])
async def test_line_that_drops_after_the_last_event_is_a_normal_end(
    api: str, finished: bool
) -> None:
    drop = httpx.DecodingError if api == "chat" else httpx.RemoteProtocolError

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield b'data: {"type":"delta","choices":[{"delta":{"content":"hi"}}]}\n\n'
        if finished:
            yield b"data: " + json.dumps(FINISH[api]).encode() + b"\n\n"
        raise drop("incomplete chunked read")

    upstream = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
        aiter_bytes=aiter_bytes,
        aclose=AsyncMock(),
    )
    key = MagicMock(spec=ApiKey, hashed_key="k", balance=10_000)
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    session.get = AsyncMock(return_value=key)
    provider = BaseUpstreamProvider(base_url="https://api.example.com", api_key="x")
    handlers: dict[str, Any] = {
        "chat": provider.handle_streaming_chat_completion,
        "responses": provider.handle_streaming_responses_completion,
        "messages": provider.handle_streaming_messages_completion,
    }
    cost = {"input_tokens": 1, "output_tokens": 1, "total_msats": 1}
    received = b""
    with (
        patch("routstr.upstream.base.create_session", return_value=session),
        patch(
            "routstr.upstream.base.adjust_payment_for_tokens",
            AsyncMock(return_value=cost),
        ) as adjust,
        patch("routstr.upstream.base.record_failure") as failed,
    ):
        response = await handlers[api](
            response=upstream,
            key=key,
            max_cost_for_model=500,
            model_obj=MagicMock(id="m", forwarded_model_id=None),
            reservation_snapshot=ReservationSnapshot("r", "k", "k", 500),
        )
        with contextlib.nullcontext() if finished else pytest.raises(drop):
            async for chunk in response.body_iterator:
                received += bytes(chunk)  # type: ignore[arg-type]

    adjust.assert_awaited_once()
    assert failed.called is not finished
    last = {"chat": b"finish_reason", "responses": b"response.completed"}
    assert (last.get(api, b"message_stop") in received) is finished
    assert (b"total_msats" in received) is finished
