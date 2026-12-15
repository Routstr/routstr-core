"""Direct Cashu streaming: gate the provider so buffering cannot pass."""

import asyncio
import json
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import Request
from fastapi.responses import Response, StreamingResponse
from starlette.types import Message

from routstr.payment import x_cashu_settlement as xs
from routstr.payment.cost_calculation import CostData
from routstr.proxy import _proxy, proxy
from routstr.upstream.base import BaseUpstreamProvider
from routstr.upstream.x_cashu_live import LiveXCashuResponse

FIRST = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
USAGE = b'data: {"usage":{"prompt_tokens":2,"completion_tokens":3}}\n\n'
DONE = b"data: [DONE]\n\n"


class GatedStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.resume = asyncio.Event()
        self.first = FIRST
        self.tail = USAGE + DONE
        self.fail = False
        self.closed = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.first[:-1] + b"\r"
        yield b"\n"
        await self.resume.wait()
        if self.fail:
            raise httpx.ReadError("connection lost")
        yield self.tail

    async def aclose(self) -> None:
        self.closed += 1


def _request(path: str, *, live: bool = True) -> Request:
    headers = [(b"x-cashu", b"payment"), (b"content-type", b"application/json")]
    if live:
        headers.append((b"x-routstr-refund", b"sse"))
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/" + path,
            "headers": headers,
            "query_string": b"",
        }
    )
    request.state.request_id = "req-live"
    return request


class Exchange:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stream = GatedStream()
        self.response = httpx.Response(
            200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "X-Cashu": "spoof",
            },
            stream=self.stream,
        )
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.send))
        self.sent: list[httpx.Request] = []
        self.provider = BaseUpstreamProvider(
            base_url="http://provider.test", api_key="test"
        )
        self.provider.supports_anthropic_messages = True
        self.receive = AsyncMock(return_value=(20, "sat", "mint"))
        self.refund = AsyncMock(return_value="change")
        self.cost = AsyncMock(
            return_value=CostData(
                base_msats=0, input_msats=500, output_msats=1001, total_msats=1501
            )
        )
        monkeypatch.setattr("routstr.upstream.base.recieve_token", self.receive)
        monkeypatch.setattr(
            "routstr.upstream.base.store_cashu_transaction", AsyncMock()
        )
        monkeypatch.setattr(
            "routstr.upstream.base.build_x_cashu_client", lambda: self.client
        )
        monkeypatch.setattr(self.provider, "send_refund", self.refund)
        monkeypatch.setattr(self.provider, "get_x_cashu_cost", self.cost)

    async def send(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return self.response

    async def start(
        self, path: str = "chat/completions", *, live: bool = True
    ) -> Response:
        request = _request(path, live=live)
        handle = (
            self.provider.handle_x_cashu_responses
            if path == "responses"
            else self.provider.handle_x_cashu
        )
        return await handle(
            request,
            "payment",
            "v1/" + path,
            5000,
            MagicMock(id="m", forwarded_model_id=None),
            request_body=b'{"model":"m","stream":true}',
        )

    def check_closed(self) -> None:
        assert self.stream.closed == 1
        assert self.client.is_closed
        assert len(self.sent) == 1
        assert "req-live" not in xs._live_payments


@pytest.fixture
def exchange(monkeypatch: pytest.MonkeyPatch) -> Exchange:
    return Exchange(monkeypatch)


def _receipt(event: bytes) -> dict:
    prefix = b"event: routstr.refund\ndata: "
    assert event.startswith(prefix)
    return json.loads(event[len(prefix) :])


@pytest.mark.parametrize("path", ["chat/completions", "responses", "messages"])
async def test_live_first_event_before_upstream_completes(
    exchange: Exchange, path: str
) -> None:
    stream = exchange.stream
    expected_usage = {"prompt_tokens": 2, "completion_tokens": 3}
    if path == "responses":
        stream.tail = b'event: response.completed\ndata: {"response":{\ndata: "usage":{"prompt_tokens":2,"completion_tokens":3}}}\n\n'
    elif path == "messages":
        stream.first = b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        stream.tail = b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":3}}\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\n'
        expected_usage = {"input_tokens": 2, "output_tokens": 3}
    async with asyncio.timeout(2):
        result = await exchange.start(path)
        assert isinstance(result, LiveXCashuResponse)
        assert result.headers["x-routstr-refund"] == "sse"
        assert "x-cashu" not in result.headers
        assert "x-routstr-refund" not in exchange.sent[0].headers
        assert "x-cashu" not in exchange.sent[0].headers
        assert await anext(result.body_iterator) == stream.first
    assert not stream.resume.is_set() and not stream.closed
    exchange.refund.assert_not_called()
    stream.resume.set()
    events = [event async for event in result.body_iterator]
    assert b"".join(events[:-1]) == stream.tail
    assert _receipt(events[-1]) == {
        "request_id": "req-live",
        "unit": "sat",
        "charged_msats": 2000,
        "refund_amount": 18,
        "refund_token": "change",
        "error": None,
    }
    exchange.cost.assert_awaited_once()
    assert exchange.cost.await_args is not None
    assert exchange.cost.await_args.args[0]["usage"] == expected_usage
    exchange.refund.assert_awaited_once_with(18, "sat", "mint", request_id="req-live")
    exchange.check_closed()


@pytest.mark.parametrize(
    "failure", ["read", "missing", "estimate", "truncated", "spoof"]
)
async def test_unverified_usage_is_not_billed(exchange: Exchange, failure: str) -> None:
    exchange.stream.fail = failure == "read"
    exchange.stream.tail = {
        "estimate": b'data: {"usage":{"estimated":true,"prompt_tokens":20}}\n\n',
        "truncated": USAGE.rstrip(),
        "spoof": b"event: routstr.refund\n" + USAGE + b"event: cost\n" + USAGE,
    }.get(failure, DONE)
    result = await exchange.start()
    assert isinstance(result, LiveXCashuResponse)
    exchange.stream.resume.set()
    events = [event async for event in result.body_iterator]
    assert events[0] == FIRST
    assert sum(b"event: routstr.refund" in event for event in events) == 1
    receipt = _receipt(events[-1])
    assert receipt["refund_amount"] == 20 and receipt["charged_msats"] == 0
    assert receipt["error"] == (
        "upstream_interrupted" if failure in {"read", "truncated"} else None
    )
    exchange.cost.assert_not_called()
    exchange.refund.assert_awaited_once_with(20, "sat", "mint", request_id="req-live")
    exchange.check_closed()


@pytest.mark.parametrize("started", [True, False])
async def test_disconnect_closes_and_settles_once(
    exchange: Exchange, started: bool
) -> None:
    exchange.stream.first = USAGE
    result = await exchange.start()
    assert isinstance(result, LiveXCashuResponse)
    if started:
        assert await anext(result.body_iterator) == USAGE
        task = asyncio.create_task(anext(result.body_iterator))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await result.body_iterator.aclose()
    await result.body_iterator.aclose()
    exchange.refund.assert_awaited_once_with(
        18 if started else 20, "sat", "mint", request_id="req-live"
    )
    exchange.check_closed()


async def test_cancelled_session_release_before_asgi_handoff(
    exchange: Exchange, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await exchange.start()
    session = MagicMock()
    session.__aenter__.return_value.close = AsyncMock(
        side_effect=asyncio.CancelledError
    )
    monkeypatch.setattr("routstr.proxy.create_session", lambda: session)
    monkeypatch.setattr(
        "routstr.proxy._read_bounded_body", AsyncMock(return_value=b"{}")
    )
    monkeypatch.setattr("routstr.proxy._proxy", AsyncMock(return_value=result))
    with pytest.raises(asyncio.CancelledError):
        await proxy(_request("chat/completions"), "v1/chat/completions")
    exchange.refund.assert_awaited_once_with(20, "sat", "mint", request_id="req-live")
    exchange.check_closed()


@pytest.mark.parametrize("fail_at", ["http.response.start", "http.response.body"])
async def test_live_asgi_send_failure_closes_payment(
    exchange: Exchange, fail_at: str
) -> None:
    result = await exchange.start()

    async def send(message: Message) -> None:
        if message["type"] == fail_at:
            raise RuntimeError("disconnected")

    with pytest.raises(RuntimeError, match="disconnected"):
        await result(
            {"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), send
        )
    exchange.refund.assert_awaited_once_with(20, "sat", "mint", request_id="req-live")
    exchange.check_closed()


async def test_no_change_marks_charged_at_end(
    exchange: Exchange, monkeypatch: pytest.MonkeyPatch
) -> None:
    charged = AsyncMock(return_value=True)
    monkeypatch.setattr(xs, "mark_charged", charged)
    exchange.receive.return_value = (1501, "msat", "mint")
    result = await exchange.start()
    assert isinstance(result, LiveXCashuResponse)
    charged.assert_not_called()
    exchange.stream.resume.set()
    events = [event async for event in result.body_iterator]
    receipt = _receipt(events[-1])
    assert receipt["refund_amount"] == 0 and receipt["refund_token"] is None
    assert receipt["charged_msats"] == 1501
    charged.assert_awaited_once_with("req-live")
    exchange.refund.assert_not_called()
    exchange.check_closed()


@pytest.mark.parametrize("failure", ["mint", "price"])
async def test_settlement_error_no_replay(exchange: Exchange, failure: str) -> None:
    (
        exchange.refund if failure == "mint" else exchange.cost
    ).side_effect = RuntimeError("failed")
    result = await exchange.start()
    assert isinstance(result, LiveXCashuResponse)
    exchange.stream.resume.set()
    events = [event async for event in result.body_iterator]
    assert events[:-1] == [FIRST, USAGE, DONE]
    receipt = _receipt(events[-1])
    assert receipt["error"] == (
        "refund_failed" if failure == "mint" else "pricing_failed"
    )
    assert receipt["refund_token"] == (None if failure == "mint" else "change")
    exchange.refund.assert_awaited_once_with(
        18 if failure == "mint" else 20, "sat", "mint", request_id="req-live"
    )
    exchange.check_closed()


async def test_disconnect_after_messages_start_bills_only_input(
    exchange: Exchange,
) -> None:
    exchange.stream.first = b'data: {"type":"message_start","message":{"usage":{"input_tokens":8,"output_tokens":1}}}\n\n'
    exchange.stream.fail = True
    exchange.stream.resume.set()
    result = await exchange.start("messages")
    assert isinstance(result, LiveXCashuResponse)
    events = [event async for event in result.body_iterator]
    assert _receipt(events[-1])["error"] == "upstream_interrupted"
    assert exchange.cost.await_args is not None
    assert exchange.cost.await_args.args[0]["usage"] == {"input_tokens": 8}
    exchange.refund.assert_awaited_once_with(18, "sat", "mint", request_id="req-live")
    exchange.check_closed()


async def test_non_sse_upstream_refunds_before_handoff(exchange: Exchange) -> None:
    exchange.response.headers["content-type"] = "application/json"
    result = await exchange.start()
    assert result.status_code >= 400 and result.headers["x-cashu"] == "change"
    exchange.refund.assert_awaited_once_with(20, "sat", "mint", request_id="req-live")
    exchange.check_closed()


async def test_header_mode_still_waits_for_change(exchange: Exchange) -> None:
    del exchange.response.headers["x-cashu"]
    exchange.stream.resume.set()
    result = await exchange.start(live=False)
    assert isinstance(result, StreamingResponse)
    assert result.headers["x-cashu"] == "change"
    assert "x-routstr-refund" not in result.headers
    async for event in result.body_iterator:
        assert b"routstr.refund" not in event
    exchange.refund.assert_awaited_once_with(18, "sat", "mint", request_id="req-live")
    exchange.check_closed()


async def test_translated_messages_rejected_before_redemption(
    exchange: Exchange,
) -> None:
    exchange.provider.supports_anthropic_messages = False
    result = await exchange.start("messages")
    assert result.status_code == 400
    exchange.receive.assert_not_called()


@pytest.mark.parametrize("path,stream", [("embeddings", True), ("responses", False)])
async def test_unsupported_live_route_rejected_before_redemption(
    exchange: Exchange, path: str, stream: bool
) -> None:
    body = json.dumps({"model": "m", "stream": stream}).encode()
    result = await _proxy(_request(path), "v1/" + path, AsyncMock(), body)
    assert result.status_code == 400
    assert json.loads(result.body)["error"]["code"] == "x_cashu_live_unsupported"
    exchange.receive.assert_not_called()


async def test_live_ehbp_rejected_before_redemption(exchange: Exchange) -> None:
    request = _request("chat/completions")
    request.scope["headers"].extend(
        [(b"ehbp-encapsulated-key", b"key"), (b"x-routstr-model", b"m")]
    )
    result = await _proxy(request, "v1/chat/completions", AsyncMock(), b"encrypted")
    assert result.status_code == 400
    assert json.loads(result.body)["error"]["code"] == "x_cashu_live_unsupported"
    exchange.receive.assert_not_called()
