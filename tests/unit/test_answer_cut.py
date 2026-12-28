"""An answer the provider broke off must not look complete to the client."""

import asyncio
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
from routstr.core.settings import settings
from routstr.upstream.base import BaseUpstreamProvider
from routstr.upstream.messages_dispatch import ANSWER_CUT_EVENT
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


HI: dict[str, dict[str, Any]] = {
    "chat": {"choices": [{"index": 0, "delta": {"content": "hi"}}]},
    "responses": {"type": "response.output_text.delta", "delta": "hi"},
    "messages": {"type": "content_block_delta", "delta": {"text": "hi"}},
}
ERROR: dict[str, Any] = {"type": "error", "error": {"message": "overloaded"}}
DROP = httpx.RemoteProtocolError("incomplete chunked read")
STALL = TimeoutError()
DONE = "[DONE]"


async def _relay(
    api: str,
    events: list[Any],
    *,
    body: dict[str, Any] | None = None,
    billing: AsyncMock | None = None,
) -> tuple[bool, bytes, int, AsyncMock]:
    """Serve a provider's events the way a client gets them.

    Returns whether the answer was cut, its bytes, the breaks counted for the
    provider's cool-down, and the billing mock.
    """

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        for event in events:
            if event is STALL:
                await asyncio.Event().wait()
            if isinstance(event, Exception):
                raise event
            data = event if isinstance(event, str) else json.dumps(event)
            yield f"data: {data}\n\n".encode()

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
    shared: dict[str, Any] = {
        "key": key,
        "max_cost_for_model": 500,
        "model_obj": MagicMock(id="m", forwarded_model_id=None),
        "reservation_snapshot": ReservationSnapshot("r", "k", "k", 500),
        "request_body": json.dumps(body or {}).encode(),
    }
    handlers: dict[str, Any] = {
        "chat": provider.handle_streaming_chat_completion,
        "responses": provider.handle_streaming_responses_completion,
        "messages": provider.handle_streaming_messages_completion,
    }
    adjust = billing or AsyncMock(
        return_value={"input_tokens": 1, "output_tokens": 1, "total_msats": 1}
    )
    with (
        patch("routstr.upstream.base.create_session", return_value=session),
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.record_failure") as failed,
        patch.object(
            provider,
            "_release_failed_streaming_reservation",
            AsyncMock(return_value=True),
        ),
        patch.object(settings, "upstream_stream_idle_timeout_seconds", 0.05),
    ):
        if api == "translated":
            response = provider._stream_litellm_messages(
                aiter_bytes(), requested_model=None, **shared
            )
        else:
            response = await handlers[api](response=upstream, **shared)
        sent = await _serve(response)
    received = b"".join(m["body"] for m in sent[1:])
    return sent[-1]["more_body"], received, failed.call_count, adjust


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize("api", ["chat", "responses", "messages", "translated"])
async def test_line_that_drops_after_the_last_event_is_a_normal_end(
    api: str, finished: bool
) -> None:
    kind = "messages" if api == "translated" else api
    drop = httpx.DecodingError("bad gzip") if api == "chat" else DROP
    end = [FINISH[kind]] if finished else []

    cut, received, breaks, adjust = await _relay(api, [HI[kind], *end, drop])

    assert cut is not finished
    assert breaks == (0 if finished else 1)
    adjust.assert_awaited_once()
    last = {"chat": b"finish_reason", "responses": b"response.completed"}
    assert (last.get(api, b"message_stop") in received) is finished
    assert (b"total_msats" in received) is finished
    # Claude Code retries right after an error event.
    assert (ANSWER_CUT_EVENT in received) is (kind == "messages" and not finished)


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", [ERROR, STALL])
@pytest.mark.parametrize("api", ["chat", "responses", "messages"])
async def test_error_event_or_stall_is_not_an_end(api: str, trouble: Any) -> None:
    cut, received, breaks, adjust = await _relay(api, [HI[api], trouble])

    assert cut
    assert breaks == 1
    assert b'"error"' in received
    assert b"response.completed" not in received
    adjust.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["chat", "responses", "messages"])
async def test_provider_that_closes_without_a_last_event_ends_normally(
    api: str,
) -> None:
    cut, _, breaks, _ = await _relay(api, [HI[api]])
    assert (cut, breaks) == (False, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("n", "finish_reasons", "cut"),
    [
        (1, ["stop"], False),
        (1, ["error"], True),
        (2, ["stop"], True),
        (2, ["stop", "length"], False),
    ],
)
async def test_chat_ends_when_every_choice_finished(
    n: int, finish_reasons: list[str], cut: bool
) -> None:
    ends = [
        {"choices": [{"index": index, "delta": {}, "finish_reason": reason}]}
        for index, reason in enumerate(finish_reasons)
    ]
    was_cut, _, breaks, _ = await _relay(
        "chat", [HI["chat"], *ends, DROP], body={"n": n}
    )
    assert (was_cut, breaks) == (cut, int(cut))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api", "last"), [("chat", b"[DONE]"), ("responses", b"response.completed")]
)
async def test_failed_billing_does_not_hold_back_the_end(api: str, last: bytes) -> None:
    cut, received, breaks, _ = await _relay(
        api,
        [HI[api], FINISH[api], DONE],
        billing=AsyncMock(side_effect=RuntimeError("database is locked")),
    )
    assert (cut, breaks) == (False, 0)
    assert received.count(last) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "traceback"), [(DROP, False), (RuntimeError("node bug"), True)]
)
async def test_only_a_fault_of_the_node_logs_a_traceback(
    failure: Exception, traceback: bool
) -> None:
    async def body() -> AsyncGenerator[bytes, None]:
        yield b"the words so far"
        raise failure

    with patch("routstr.core.middleware.logger") as requests:
        await _serve(ClosingStreamingResponse(body()))
    requests.warning.assert_called_once()
    assert requests.warning.call_args.kwargs["exc_info"] is traceback
