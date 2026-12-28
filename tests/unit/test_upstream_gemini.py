"""Unit tests for the Gemini /v1/messages dispatch path.

The Gemini upstream needs special handling because its OpenAI-compat
surface rejects inbound ``functionCall`` parts that lack a
``thought_signature``. We bypass litellm + openai SDK at the wire layer
(see ``routstr/upstream/gemini_messages.py``) so we can inject Google's
documented dummy signature (``"skip_thought_signature_validator"``).

These tests cover the two pure helpers that drive the dispatcher:

* ``inject_thought_signatures`` — request-side injection
* ``_openai_chunks_to_anthropic_events`` — response-side translator
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import routstr.upstream.gemini_messages as gemini_messages
from routstr.core.exceptions import UpstreamError
from routstr.upstream.gemini_messages import (
    DUMMY_THOUGHT_SIGNATURE,
    _openai_chunks_to_anthropic_events,
    _ResponseOwnedIterator,
    inject_thought_signatures,
)

# ---------------------------------------------------------------------------
# inject_thought_signatures
# ---------------------------------------------------------------------------


def test_inject_thought_signatures_adds_dummy_to_each_tool_call() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "do thing"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "toolu_1",
                    "type": "function",
                    "function": {"name": "Bash", "arguments": "{}"},
                },
                {
                    "id": "toolu_2",
                    "type": "function",
                    "function": {"name": "Read", "arguments": "{}"},
                },
            ],
        },
    ]

    inject_thought_signatures(messages)

    for tc in messages[1]["tool_calls"]:
        assert (
            tc["extra_content"]["google"]["thought_signature"]
            == DUMMY_THOUGHT_SIGNATURE
        )


def test_inject_thought_signatures_preserves_existing_signature() -> None:
    """Don't clobber a real signature that came back from a prior turn."""
    messages: list[dict[str, Any]] = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "tc1",
                    "type": "function",
                    "function": {"name": "fn", "arguments": "{}"},
                    "extra_content": {
                        "google": {"thought_signature": "real-signature"}
                    },
                }
            ],
        }
    ]

    inject_thought_signatures(messages)

    assert (
        messages[0]["tool_calls"][0]["extra_content"]["google"]["thought_signature"]
        == "real-signature"
    )


def test_inject_thought_signatures_skips_messages_without_tool_calls() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]

    inject_thought_signatures(messages)

    for m in messages:
        assert "extra_content" not in m


def test_inject_thought_signatures_handles_malformed_extra_content() -> None:
    """If a caller already set ``extra_content`` to a non-dict (defensive),
    we replace it instead of crashing."""
    messages: list[dict[str, Any]] = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "tc",
                    "type": "function",
                    "function": {"name": "fn", "arguments": "{}"},
                    "extra_content": "garbage",
                }
            ],
        }
    ]

    inject_thought_signatures(messages)

    extra = messages[0]["tool_calls"][0]["extra_content"]
    assert isinstance(extra, dict)
    assert extra["google"]["thought_signature"] == DUMMY_THOUGHT_SIGNATURE


# ---------------------------------------------------------------------------
# _openai_chunks_to_anthropic_events
# ---------------------------------------------------------------------------


async def _lines(*chunks: dict | str) -> AsyncGenerator[str, None]:
    """Helper to wrap chunk dicts as SSE-style ``data:`` lines."""
    for c in chunks:
        if isinstance(c, dict):
            yield f"data: {json.dumps(c)}"
        else:
            yield c


class _TrackingStream(httpx.AsyncByteStream):
    def __init__(
        self,
        *chunks: bytes,
        error: Exception | None = None,
        started: asyncio.Event | None = None,
    ) -> None:
        self._chunks = chunks
        self._error = error
        self._started = started
        self.close_count = 0

    async def __aiter__(self) -> AsyncGenerator[bytes, None]:
        if self._started is not None:
            self._started.set()
            await asyncio.Event().wait()
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error

    async def aclose(self) -> None:
        self.close_count += 1


def _owned_events(
    response: httpx.Response,
) -> _ResponseOwnedIterator:
    async def line_iter() -> AsyncGenerator[str, None]:
        try:
            async for line in response.aiter_lines():
                yield line
        finally:
            await response.aclose()

    return _ResponseOwnedIterator(
        _openai_chunks_to_anthropic_events(line_iter(), "gemini-test"), response
    )


def _parse_anthropic_sse(blocks: list[bytes]) -> list[dict]:
    """Flatten a list of Anthropic SSE byte chunks into event dicts."""
    events: list[dict] = []
    for blob in blocks:
        text = blob.decode()
        for entry in text.split("\n\n"):
            for line in entry.splitlines():
                if line.startswith("data:"):
                    events.append(json.loads(line[5:].lstrip()))
    return events


@pytest.mark.asyncio
async def test_response_owner_closes_once_after_normal_completion() -> None:
    stream = _TrackingStream(
        b'data: {"model":"gemini-test","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    )
    response = httpx.Response(
        200,
        request=httpx.Request("POST", "https://gemini.example/chat/completions"),
        stream=stream,
    )

    assert [event async for event in _owned_events(response)]
    assert response.is_closed
    assert stream.close_count == 1


@pytest.mark.asyncio
async def test_response_owner_closes_once_after_body_failure() -> None:
    stream = _TrackingStream(error=RuntimeError("upstream body failed"))
    response = httpx.Response(
        200,
        request=httpx.Request("POST", "https://gemini.example/chat/completions"),
        stream=stream,
    )

    with pytest.raises(RuntimeError, match="upstream body failed"):
        await _owned_events(response).__anext__()

    assert response.is_closed
    assert stream.close_count == 1


@pytest.mark.asyncio
async def test_response_owner_closes_once_after_cancellation() -> None:
    started = asyncio.Event()
    stream = _TrackingStream(started=started)
    response = httpx.Response(
        200,
        request=httpx.Request("POST", "https://gemini.example/chat/completions"),
        stream=stream,
    )
    task = asyncio.create_task(_owned_events(response).__anext__())
    await started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert response.is_closed
    assert stream.close_count == 1


@pytest.mark.asyncio
async def test_translator_emits_text_only_response() -> None:
    """Plain text response: message_start → content_block_* (text) →
    message_delta(end_turn) → message_stop."""
    chunks: list[dict] = [
        {
            "id": "chatcmpl-1",
            "model": "gemini-2.5-flash",
            "choices": [{"index": 0, "delta": {"role": "assistant"}}],
        },
        {"choices": [{"delta": {"content": "Hello"}}]},
        {"choices": [{"delta": {"content": ", world"}}]},
        {
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 7},
        },
    ]

    out = []
    async for event_bytes in _openai_chunks_to_anthropic_events(
        _lines(*chunks), requested_model="gemini-2.5-flash"
    ):
        out.append(event_bytes)

    events = _parse_anthropic_sse(out)
    types = [e["type"] for e in events]
    assert types == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    # Text deltas concatenate to "Hello, world".
    text_deltas = [
        e["delta"]["text"] for e in events if e["type"] == "content_block_delta"
    ]
    assert "".join(text_deltas) == "Hello, world"
    # Stop reason was mapped from openai's "stop".
    msg_delta = next(e for e in events if e["type"] == "message_delta")
    assert msg_delta["delta"]["stop_reason"] == "end_turn"
    assert msg_delta["usage"]["input_tokens"] == 5
    assert msg_delta["usage"]["output_tokens"] == 7


@pytest.mark.asyncio
async def test_translator_emits_tool_use_block() -> None:
    """tool_calls split across deltas → tool_use content block with
    accumulated input_json_delta and stop_reason='tool_use'."""
    chunks: list[dict] = [
        {
            "id": "chatcmpl-2",
            "model": "gemini-2.5-flash",
            "choices": [{"delta": {"role": "assistant"}}],
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-abc",
                                "type": "function",
                                "function": {
                                    "name": "Bash",
                                    "arguments": '{"cmd":',
                                },
                            }
                        ]
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": ' "ls"}'},
                            }
                        ]
                    }
                }
            ]
        },
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]

    out = []
    async for event_bytes in _openai_chunks_to_anthropic_events(
        _lines(*chunks), requested_model="gemini-2.5-flash"
    ):
        out.append(event_bytes)

    events = _parse_anthropic_sse(out)
    types = [e["type"] for e in events]
    assert types == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    # Tool use block was opened with the right name.
    cb_start = next(e for e in events if e["type"] == "content_block_start")
    assert cb_start["content_block"]["type"] == "tool_use"
    assert cb_start["content_block"]["name"] == "Bash"
    assert cb_start["content_block"]["id"] == "call-abc"
    # Argument deltas were forwarded as input_json_delta partials.
    deltas = [e for e in events if e["type"] == "content_block_delta"]
    assert all(d["delta"]["type"] == "input_json_delta" for d in deltas)
    assert "".join(d["delta"]["partial_json"] for d in deltas) == ('{"cmd": "ls"}')
    # tool_calls finish_reason → tool_use stop_reason.
    msg_delta = next(e for e in events if e["type"] == "message_delta")
    assert msg_delta["delta"]["stop_reason"] == "tool_use"


@pytest.mark.asyncio
async def test_translator_handles_done_sentinel_and_blank_lines() -> None:
    """Spec edge cases from openai SSE: ``data: [DONE]``, blank lines,
    invalid JSON. Translator should skip them gracefully."""
    chunks: list[dict | str] = [
        {
            "id": "x",
            "model": "m",
            "choices": [{"delta": {"role": "assistant"}}],
        },
        {"choices": [{"delta": {"content": "ok"}}]},
        "",
        ": comment",
        "data: not-json",
        "data: [DONE]",
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]

    out = []
    async for event_bytes in _openai_chunks_to_anthropic_events(
        _lines(*chunks), requested_model=None
    ):
        out.append(event_bytes)

    events = _parse_anthropic_sse(out)
    assert events[0]["type"] == "message_start"
    assert events[-1]["type"] == "message_stop"
    text = "".join(
        e["delta"]["text"] for e in events if e["type"] == "content_block_delta"
    )
    assert text == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last_lines", "error"),
    [
        (['data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'], None),
        ([], httpx.RemoteProtocolError),
        (['data: {"error":{"message":"overloaded"}}'], UpstreamError),
        (['data: {"choices":[{"delta":{},"finish_reason":"error"}]}'], UpstreamError),
    ],
)
async def test_only_a_finished_answer_survives_a_dropped_line(
    last_lines: list[str], error: type[Exception] | None
) -> None:
    async def lines() -> AsyncGenerator[str, None]:
        yield 'data: {"choices":[{"delta":{"content":"hi"}}]}'
        for line in last_lines:
            yield line
        raise httpx.RemoteProtocolError("incomplete chunked read")

    response = MagicMock(aiter_lines=lines, aclose=AsyncMock())
    received = b""
    with patch.object(
        gemini_messages, "_post_and_stream", AsyncMock(return_value=response)
    ):
        _, events, _ = await gemini_messages.dispatch_gemini_messages(
            request_body=b'{"stream":true,"messages":[{"role":"user","content":"hi"}]}',
            model_obj=MagicMock(id="m", forwarded_model_id=None),
            base_url="https://gemini.example",
            api_key="k",
            transform_model_name=lambda name: name,
        )
        with pytest.raises(error) if error else contextlib.nullcontext():
            async for event in events:
                received += event

    assert (b"message_stop" in received) is (error is None)


@pytest.mark.asyncio
async def test_post_and_stream_maps_pool_timeout_to_503() -> None:
    client = MagicMock()
    client.timeout = httpx.Timeout(10.0)
    client.build_request = MagicMock(return_value=MagicMock())
    client.send = AsyncMock(side_effect=httpx.PoolTimeout("pool busy"))
    with patch(
        "routstr.upstream.gemini_messages.acquire_upstream_http_client",
        return_value=client,
    ):
        with pytest.raises(UpstreamError) as exc_info:
            await gemini_messages._post_and_stream(
                "https://gemini.example", "key", {"model": "m"}, None
            )
    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_post_and_stream_surfaces_shutdown_as_503() -> None:
    with patch(
        "routstr.upstream.gemini_messages.acquire_upstream_http_client",
        side_effect=UpstreamError("shutting down", status_code=503),
    ):
        with pytest.raises(UpstreamError) as exc_info:
            await gemini_messages._post_and_stream(
                "https://gemini.example", "key", {"model": "m"}, None
            )
    assert exc_info.value.status_code == 503


def _gemini_provider_and_model() -> tuple[Any, Any]:
    from routstr.upstream.gemini import GeminiUpstreamProvider

    provider = GeminiUpstreamProvider(api_key="k")
    model = MagicMock()
    model.id = "gemini/gemini-3-flash"
    model.forwarded_model_id = None
    model.canonical_slug = None
    return provider, model


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("store", False),
        ("store", True),
        ("metadata", {"session": "s1"}),
        ("safety_identifier", "user-hash"),
        ("prompt_cache_key", "conversation-1"),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
def test_prepare_request_body_drops_openai_bookkeeping_fields(
    field: str, value: Any, stream: bool
) -> None:
    provider, model = _gemini_provider_and_model()
    body = json.dumps(
        {"model": "gemini-3-flash", field: value, "stream": stream, "messages": []}
    ).encode()
    with patch.object(provider, "_apply_reasoning_effort", return_value=False):
        out = provider.prepare_request_body(body, model, include_stream_usage=True)
    assert out is not None
    data = json.loads(out)
    assert field not in data
    assert data["model"] == "gemini-3-flash"
    assert data["stream"] is stream


def test_prepare_request_body_without_store_is_untouched() -> None:
    provider, model = _gemini_provider_and_model()
    body = json.dumps({"model": "gemini-3-flash", "messages": []}).encode()
    with patch.object(provider, "_apply_reasoning_effort", return_value=False):
        assert provider.prepare_request_body(body, model) == body


def test_prepare_request_body_forwards_the_modern_completion_cap() -> None:
    """``max_completion_tokens`` reaches the upstream that the reservation credits.

    ``reads_max_completion_tokens`` discounts the hold against this field, so
    dropping it on the way out would reserve against a cap the upstream never
    received.
    """
    provider, model = _gemini_provider_and_model()
    assert provider.reads_max_completion_tokens is True
    body = json.dumps(
        {"model": "gemini-3-flash", "max_completion_tokens": 32000, "messages": []}
    ).encode()
    with patch.object(provider, "_apply_reasoning_effort", return_value=False):
        out = provider.prepare_request_body(body, model)
    assert out is not None
    assert json.loads(out)["max_completion_tokens"] == 32000


@pytest.mark.parametrize("body", [None, b"", b"not json", b"[1, 2]"])
def test_prepare_request_body_passes_through_non_object(body: bytes | None) -> None:
    provider, model = _gemini_provider_and_model()
    with patch.object(provider, "_apply_reasoning_effort", return_value=False):
        assert provider.prepare_request_body(body, model) == body


def _replayed_tool_call_body(tool_call: dict[str, Any] | None = None) -> bytes:
    """A second-turn chat body replaying an assistant tool call."""
    if tool_call is None:
        tool_call = {
            "id": "call_9420914712999283340",
            "type": "function",
            "function": {
                "name": "bash",
                "arguments": '{"command":"git status"}',
            },
        }
    return json.dumps(
        {
            "model": "gemini-3-flash",
            "messages": [
                {"role": "user", "content": "check the repo"},
                {"role": "assistant", "content": None, "tool_calls": [tool_call]},
                {
                    "role": "tool",
                    "tool_call_id": "call_9420914712999283340",
                    "content": "clean",
                },
            ],
            "tools": [{"type": "function", "function": {"name": "bash"}}],
        }
    ).encode()


def test_prepare_request_body_injects_dummy_signature_on_replayed_tool_call() -> None:
    """A client that drops ``extra_content`` must not trip Gemini's 400.

    OpenAI-shaped clients keep only ``id``/``type``/``function`` from a tool
    call, so the thought signature the compat surface returned is gone by the
    next turn. Google's documented escape hatch is the dummy signature.
    """
    provider, model = _gemini_provider_and_model()
    with patch.object(provider, "_apply_reasoning_effort", return_value=False):
        out = provider.prepare_request_body(_replayed_tool_call_body(), model)

    assert out is not None
    data = json.loads(out)
    tool_call = data["messages"][1]["tool_calls"][0]
    assert (
        tool_call["extra_content"]["google"]["thought_signature"]
        == DUMMY_THOUGHT_SIGNATURE
    )
    # The parts of the tool call a client did keep survive verbatim.
    assert tool_call["id"] == "call_9420914712999283340"
    assert tool_call["function"] == {
        "name": "bash",
        "arguments": '{"command":"git status"}',
    }
    assert data["messages"][0] == {"role": "user", "content": "check the repo"}
    assert data["messages"][2]["tool_call_id"] == "call_9420914712999283340"


def test_prepare_request_body_keeps_the_real_thought_signature() -> None:
    """A client that round-trips ``extra_content`` keeps its real signature."""
    provider, model = _gemini_provider_and_model()
    tool_call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "bash", "arguments": "{}"},
        "extra_content": {
            "google": {"thought_signature": "real-signature"},
            "vendor": {"kept": True},
        },
    }
    with patch.object(provider, "_apply_reasoning_effort", return_value=False):
        out = provider.prepare_request_body(_replayed_tool_call_body(tool_call), model)

    assert out is not None
    data = json.loads(out)
    extra = data["messages"][1]["tool_calls"][0]["extra_content"]
    assert extra["google"]["thought_signature"] == "real-signature"
    assert extra["vendor"] == {"kept": True}


def test_prepare_request_body_signature_injection_is_idempotent() -> None:
    provider, model = _gemini_provider_and_model()
    with patch.object(provider, "_apply_reasoning_effort", return_value=False):
        first = provider.prepare_request_body(_replayed_tool_call_body(), model)
        assert first is not None
        second = provider.prepare_request_body(first, model)

    # Nothing left to change, so the body is returned untouched.
    assert second == first


def test_prepare_request_body_drops_store_and_injects_signature_together() -> None:
    """Both corrections land in one pass over the same body."""
    provider, model = _gemini_provider_and_model()
    body = json.loads(_replayed_tool_call_body())
    body["store"] = False
    with patch.object(provider, "_apply_reasoning_effort", return_value=False):
        out = provider.prepare_request_body(json.dumps(body).encode(), model)

    assert out is not None
    data = json.loads(out)
    assert "store" not in data
    assert (
        data["messages"][1]["tool_calls"][0]["extra_content"]["google"][
            "thought_signature"
        ]
        == DUMMY_THOUGHT_SIGNATURE
    )
