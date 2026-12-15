"""Unit tests for ``DeepSeekUpstreamProvider``.

DeepSeek is priced from the provider's own peak-rate table, never from litellm
or OpenRouter: litellm's ``deepseek-v4-flash`` entry is stale and OpenRouter
resells below DeepSeek's peak rate, so either would bill under cost. These
tests pin the table prices (including the cache-hit rate), that a model the
table misses imports disabled without consulting the fallback chain, and that
``reasoning_content`` in history reaches DeepSeek untouched — thinking mode
with ``tools`` answers 400 when it is stripped.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import litellm
import pytest

from routstr.core.db import ApiKey
from routstr.upstream import upstream_provider_classes
from routstr.upstream.deepseek import DeepSeekUpstreamProvider


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeAsyncClient:
    def __init__(self, payload: dict[str, Any], calls: list[dict[str, Any]]) -> None:
        self._payload = payload
        self._calls = calls

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def get(
        self, url: str, headers: dict[str, str] | None = None
    ) -> _FakeResponse:
        self._calls.append({"url": url, "headers": headers})
        return _FakeResponse(self._payload)


# Shape of DeepSeek's ``GET /models``: bare ids, no pricing.
CATALOG: dict[str, Any] = {
    "object": "list",
    "data": [
        {"id": "deepseek-flash", "object": "model", "owned_by": "deepseek"},
        {"id": "deepseek-v4-pro", "object": "model", "owned_by": "deepseek"},
        {"id": "deepseek-v4-flash", "object": "model", "owned_by": "deepseek"},
        {"id": "deepseek-chat", "object": "model", "owned_by": "deepseek"},
    ],
}


async def _fetch(
    catalog: dict[str, Any] = CATALOG,
) -> tuple[dict[str, Any], list[dict[str, Any]], AsyncMock]:
    calls: list[dict[str, Any]] = []
    fallback = AsyncMock(return_value=None)
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    with (
        patch(
            "routstr.upstream.generic.httpx.AsyncClient",
            lambda *args, **kwargs: _FakeAsyncClient(catalog, calls),
        ),
        patch("routstr.upstream.generic.FallbackPricingResolver.resolve", fallback),
    ):
        models = await provider.fetch_models()
    return {m.id: m for m in models}, calls, fallback


def test_metadata_and_registration() -> None:
    assert DeepSeekUpstreamProvider in upstream_provider_classes
    assert DeepSeekUpstreamProvider.get_provider_metadata() == {
        "id": "deepseek",
        "name": "DeepSeek",
        "default_base_url": "https://api.deepseek.com",
        "fixed_base_url": True,
        "platform_url": "https://platform.deepseek.com/api_keys",
    }


def test_build_from_row_ignores_row_base_url() -> None:
    row = Mock(
        api_key="sk-row", provider_fee=1.05, base_url="https://elsewhere.example"
    )
    provider = DeepSeekUpstreamProvider._build_from_row(row)
    assert provider.api_key == "sk-row"
    assert provider.provider_fee == 1.05
    assert provider.base_url == "https://api.deepseek.com"


def test_litellm_prefix_is_deepseek() -> None:
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    assert provider.get_litellm_provider_prefix() == "deepseek/"


@pytest.mark.parametrize(
    "model_id,expected",
    [
        ("deepseek/deepseek-v4-flash", "deepseek-v4-flash"),
        ("deepseek-v4-flash", "deepseek-v4-flash"),
        ("deepseek/deepseek-flash", "deepseek-flash"),
    ],
)
def test_transform_model_name(model_id: str, expected: str) -> None:
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    assert provider.transform_model_name(model_id) == expected


def test_provider_field_names_deepseek_not_host() -> None:
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    payload: dict[str, Any] = {"id": "chatcmpl-1"}
    provider._apply_provider_field(payload)
    assert payload["provider"] == "deepseek"


@pytest.mark.asyncio
async def test_fetch_models_calls_deepseek_models_endpoint_with_key() -> None:
    _, calls, _ = await _fetch()
    assert calls == [
        {
            "url": "https://api.deepseek.com/models",
            "headers": {"Authorization": "Bearer sk-test"},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_id,prompt,completion,cache_read",
    [
        ("deepseek-flash", 0.30, 1.20, 0.006),
        # Retired alias DeepSeek serves and bills as deepseek-flash.
        ("deepseek-v4-flash", 0.30, 1.20, 0.006),
        ("deepseek-v4-pro", 1.32, 3.96, 0.044),
    ],
)
async def test_table_models_priced_at_peak_rate(
    model_id: str, prompt: float, completion: float, cache_read: float
) -> None:
    models, _, _ = await _fetch()
    model = models[model_id]
    assert model.enabled is True
    assert model.pricing.prompt == pytest.approx(prompt / 1_000_000)
    assert model.pricing.completion == pytest.approx(completion / 1_000_000)
    assert model.pricing.input_cache_read == pytest.approx(cache_read / 1_000_000)
    assert model.context_length == 1_000_000


@pytest.mark.asyncio
async def test_vision_follows_the_model() -> None:
    models, _, _ = await _fetch()
    assert "image" in models["deepseek-flash"].architecture.input_modalities
    assert models["deepseek-v4-pro"].architecture.input_modalities == ["text"]


@pytest.mark.asyncio
async def test_unlisted_model_imports_disabled_without_fallback() -> None:
    """litellm prices ``deepseek-chat``; the provider must not take that price."""
    models, _, fallback = await _fetch()
    model = models["deepseek-chat"]
    assert model.enabled is False
    assert model.pricing.prompt == 0.0
    assert model.pricing.completion == 0.0
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_cache_rate_survives_fee_and_is_not_replaced_by_litellm() -> None:
    """litellm's stale ``deepseek-v4-flash`` cache rate (1.4e-08 in the bundled
    map) must not replace the table's; backfill only fills an absent rate. The
    fee applies to the cache rate like every other component.

    The litellm entry is pinned here because the remote cost map already
    carries the table's rate, which would let an overwrite go unnoticed."""
    models, _, _ = await _fetch()
    provider = DeepSeekUpstreamProvider(api_key="sk-test", provider_fee=1.05)
    stale = {"cache_read_input_token_cost": 1.4e-08}
    with patch("routstr.payment.models.litellm_cost_entry", return_value=stale):
        priced = provider._apply_provider_fee_to_model(models["deepseek-v4-flash"])
    assert priced.pricing.input_cache_read == pytest.approx(0.006e-6 * 1.05)
    assert priced.pricing.prompt == pytest.approx(0.30e-6 * 1.05)
    # A cache hit costs 2% of a miss, not the full input rate.
    assert priced.pricing.input_cache_read / priced.pricing.prompt == pytest.approx(
        0.02
    )


@pytest.mark.asyncio
async def test_reasoning_content_in_history_reaches_upstream() -> None:
    models, _, _ = await _fetch()
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    messages = [
        {"role": "user", "content": "weather in Paris?"},
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "Need the weather tool.",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "18C"},
    ]
    body = json.dumps(
        {
            "model": "deepseek/deepseek-flash",
            "messages": messages,
            "tools": [{"type": "function", "function": {"name": "get_weather"}}],
        }
    ).encode()
    out = provider.prepare_request_body(body, models["deepseek-flash"])

    assert out is not None
    sent = json.loads(out)
    assert sent["model"] == "deepseek-flash"
    assert sent["messages"] == messages


_ANTHROPIC_SSE = (
    b"event: message_start\n"
    b'data: {"type":"message_start","message":{"id":"msg_1","type":"message",'
    b'"role":"assistant","model":"deepseek-flash","content":[],'
    b'"stop_reason":null,"usage":{"input_tokens":3,"output_tokens":0}}}\n\n'
    b"event: message_stop\n"
    b'data: {"type":"message_stop"}\n\n'
)


@pytest.fixture
def anthropic_stub() -> Iterator[tuple[str, list[tuple[str, dict[str, Any]]]]]:
    """Loopback stand-in for DeepSeek's Anthropic-format endpoint."""
    seen: list[tuple[str, dict[str, Any]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            seen.append((self.path, json.loads(self.rfile.read(length))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(_ANTHROPIC_SSE)))
            self.end_headers()
            self.wfile.write(_ANTHROPIC_SSE)

        def log_message(self, *args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_messages_stream_reaches_deepseek_anthropic_endpoint(
    anthropic_stub: tuple[str, list[tuple[str, dict[str, Any]]]],
) -> None:
    # litellm sends deepseek/ Messages calls to DeepSeek's /anthropic endpoint;
    # its stream iterator imports litellm.proxy, which needs ``backoff``.
    api_base, seen = anthropic_stub
    stream = await litellm.anthropic.messages.acreate(
        model=DeepSeekUpstreamProvider.litellm_provider_prefix + "deepseek-flash",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=8,
        stream=True,
        api_key="sk-test",
        api_base=api_base,
    )
    chunks = [chunk async for chunk in stream]  # type: ignore[union-attr]

    assert b"message_stop" in b"".join(chunks)
    assert len(seen) == 1
    assert seen[0][0] == "/anthropic/v1/messages"
    assert seen[0][1]["model"] == "deepseek-flash"


@pytest.mark.asyncio
async def test_developer_role_rewritten_to_system() -> None:
    models, _, _ = await _fetch()
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    body = json.dumps(
        {
            "model": "deepseek/deepseek-flash",
            "messages": [
                {"role": "developer", "content": "Be concise.", "name": "policy"},
                {
                    "role": "developer",
                    "content": [{"type": "text", "text": "Use metric units."}],
                },
                {"role": "user", "content": "How tall is Everest?"},
                {
                    "role": "assistant",
                    "content": "8,849 m",
                    "reasoning_content": "Recall height in meters.",
                },
            ],
        }
    ).encode()

    out = provider.prepare_request_body(body, models["deepseek-flash"])
    assert out is not None
    sent = json.loads(out)
    assert sent["model"] == "deepseek-flash"
    assert sent["messages"] == [
        {"role": "system", "content": "Be concise.", "name": "policy"},
        {
            "role": "system",
            "content": [{"type": "text", "text": "Use metric units."}],
        },
        {"role": "user", "content": "How tall is Everest?"},
        {
            "role": "assistant",
            "content": "8,849 m",
            "reasoning_content": "Recall height in meters.",
        },
    ]


@pytest.mark.asyncio
async def test_prepare_request_body_handles_noop_and_malformed_inputs() -> None:
    models, _, _ = await _fetch()
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    model = models["deepseek-flash"]

    assert provider.prepare_request_body(None, model) is None
    assert provider.prepare_request_body(b"", model) == b""
    assert provider.prepare_request_body(b"not-json", model) == b"not-json"
    assert provider.prepare_request_body(b"[1, 2, 3]", model) == b"[1, 2, 3]"

    unchanged = json.dumps(
        {
            "model": "deepseek-flash",
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode()
    assert provider.prepare_request_body(unchanged, model) == unchanged

    non_list_messages = json.dumps(
        {"model": "deepseek-flash", "messages": "unexpected"}
    ).encode()
    assert provider.prepare_request_body(non_list_messages, model) == non_list_messages


@pytest.mark.asyncio
async def test_custom_tool_type_stripped_for_anthropic_messages() -> None:
    models, _, _ = await _fetch()
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    body = json.dumps(
        {
            "model": "deepseek/deepseek-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 64,
            "tools": [
                {
                    "type": "custom",
                    "name": "get_weather",
                    "description": "Fetch weather",
                    "input_schema": {"type": "object", "properties": {}},
                },
                {
                    "type": "function",
                    "function": {"name": "openai_tool", "parameters": {}},
                },
                {
                    "type": "web_search_20250305",
                    "name": "web_search",
                },
            ],
        }
    ).encode()

    out = provider.prepare_request_body(body, models["deepseek-flash"])
    assert out is not None
    sent = json.loads(out)
    assert sent["tools"] == [
        {
            "name": "get_weather",
            "description": "Fetch weather",
            "input_schema": {"type": "object", "properties": {}},
        },
        {
            "type": "function",
            "function": {"name": "openai_tool", "parameters": {}},
        },
        {
            "type": "web_search_20250305",
            "name": "web_search",
        },
    ]


def test_native_anthropic_messages_flags() -> None:
    assert DeepSeekUpstreamProvider.supports_anthropic_messages is True
    assert DeepSeekUpstreamProvider.supports_anthropic_count_tokens is False


@pytest.mark.parametrize(
    "path,expected_normalized,expected_url",
    [
        (
            "v1/messages",
            "anthropic/v1/messages",
            "https://api.deepseek.com/anthropic/v1/messages",
        ),
        (
            "messages",
            "anthropic/v1/messages",
            "https://api.deepseek.com/anthropic/v1/messages",
        ),
        (
            "v1/messages/",
            "anthropic/v1/messages",
            "https://api.deepseek.com/anthropic/v1/messages",
        ),
        (
            "anthropic/v1/messages",
            "anthropic/v1/messages",
            "https://api.deepseek.com/anthropic/v1/messages",
        ),
        (
            "v1/messages/count_tokens",
            "anthropic/v1/messages/count_tokens",
            "https://api.deepseek.com/anthropic/v1/messages/count_tokens",
        ),
        (
            "v1/chat/completions",
            "chat/completions",
            "https://api.deepseek.com/chat/completions",
        ),
        (
            "chat/completions",
            "chat/completions",
            "https://api.deepseek.com/chat/completions",
        ),
        (
            "v1/models",
            "models",
            "https://api.deepseek.com/models",
        ),
    ],
)
def test_normalize_request_path_and_url(
    path: str, expected_normalized: str, expected_url: str
) -> None:
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    normalized = provider.normalize_request_path(path)
    assert normalized == expected_normalized
    assert provider.build_request_url(normalized) == expected_url


def test_prepare_headers_strips_client_x_api_key_and_sets_anthropic_version() -> None:
    provider = DeepSeekUpstreamProvider(api_key="sk-upstream")

    headers = provider.prepare_headers(
        {
            "x-api-key": "sk-client-secret",
            "Authorization": "Bearer sk-client-secret",
            "content-type": "application/json",
        }
    )
    assert headers["Authorization"] == "Bearer sk-upstream"
    assert headers["anthropic-version"] == "2023-06-01"
    assert not any(k.lower() == "x-api-key" for k in headers)

    mixed_case = provider.prepare_headers(
        {
            "X-API-Key": "sk-client-secret",
            "Anthropic-Version": "2024-01-01",
        }
    )
    assert not any(k.lower() == "x-api-key" for k in mixed_case)
    assert mixed_case["Anthropic-Version"] == "2024-01-01"
    assert "anthropic-version" not in mixed_case


@pytest.mark.asyncio
async def test_forward_request_messages_routes_natively_without_litellm() -> None:
    models, _, _ = await _fetch()
    model = models["deepseek-flash"]

    seen: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    non_stream_payload = json.dumps(
        {
            "id": "msg_native_1",
            "type": "message",
            "role": "assistant",
            "model": "deepseek-flash",
            "content": [{"type": "text", "text": "hello"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 4},
        }
    ).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
            seen.append(
                (self.path, {k.lower(): v for k, v in self.headers.items()}, body)
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(non_stream_payload)))
            self.end_headers()
            self.wfile.write(non_stream_payload)

        def log_message(self, *args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        provider = DeepSeekUpstreamProvider(api_key="sk-deepseek")
        provider.base_url = f"http://127.0.0.1:{server.server_address[1]}"
        key = ApiKey(hashed_key="abcdef0123" * 4, balance=1_000_000)
        request = MagicMock()
        request.method = "POST"
        request.query_params = {}
        request.state.request_id = "req-ds-native"
        session = MagicMock()

        request_body = json.dumps(
            {
                "model": "deepseek/deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 32,
                "tools": [
                    {
                        "type": "custom",
                        "name": "lookup",
                        "input_schema": {"type": "object", "properties": {}},
                    }
                ],
            }
        ).encode()

        headers = provider.prepare_headers(
            {
                "x-api-key": "sk-client-secret",
                "content-type": "application/json",
            }
        )
        cost_data = {
            "total_msats": 10,
            "total_usd": 0.00001,
            "input_msats": 6,
            "output_msats": 4,
            "base_msats": 10,
            "fee_msats": 0,
        }

        with (
            patch.object(
                provider,
                "_forward_messages_via_litellm",
                new=AsyncMock(side_effect=AssertionError("litellm should not run")),
            ),
            patch(
                "routstr.upstream.base.adjust_payment_for_tokens",
                new=AsyncMock(return_value=cost_data),
            ),
        ):
            response = await provider.forward_request(
                request=request,
                path="v1/messages",
                headers=headers,
                request_body=request_body,
                key=key,
                max_cost_for_model=10_000,
                session=session,
                model_obj=model,
            )

        assert response.status_code == 200
        assert len(seen) == 1
        req_path, req_headers, req_json = seen[0]
        assert req_path == "/anthropic/v1/messages"
        assert req_headers["authorization"] == "Bearer sk-deepseek"
        assert req_headers["anthropic-version"] == "2023-06-01"
        assert "x-api-key" not in req_headers
        assert req_json["model"] == "deepseek-flash"
        assert req_json["tools"] == [
            {"name": "lookup", "input_schema": {"type": "object", "properties": {}}}
        ]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_forward_request_messages_streaming_routes_natively(
    anthropic_stub: tuple[str, list[tuple[str, dict[str, Any]]]],
) -> None:
    api_base, seen = anthropic_stub
    models, _, _ = await _fetch()
    model = models["deepseek-flash"]
    provider = DeepSeekUpstreamProvider(api_key="sk-deepseek")
    provider.base_url = api_base
    key = ApiKey(hashed_key="abcdef0123" * 4, balance=1_000_000)
    request = MagicMock()
    request.method = "POST"
    request.query_params = {}
    request.state.request_id = "req-ds-stream"
    session = MagicMock()

    request_body = json.dumps(
        {
            "model": "deepseek/deepseek-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 16,
            "stream": True,
        }
    ).encode()
    headers = provider.prepare_headers({"content-type": "application/json"})

    mock_session_cm = MagicMock()
    mock_session_cm.__aenter__ = AsyncMock(return_value=MagicMock(get=AsyncMock(return_value=key)))
    mock_session_cm.__aexit__ = AsyncMock(return_value=False)

    with (
        patch.object(
            provider,
            "_forward_messages_via_litellm",
            new=AsyncMock(side_effect=AssertionError("litellm should not run")),
        ),
        patch("routstr.upstream.base.create_session", return_value=mock_session_cm),
        patch(
            "routstr.upstream.base.adjust_payment_for_tokens",
            new=AsyncMock(return_value={"total_msats": 5}),
        ),
    ):
        response = await provider.forward_request(
            request=request,
            path="v1/messages",
            headers=headers,
            request_body=request_body,
            key=key,
            max_cost_for_model=10_000,
            session=session,
            model_obj=model,
        )
        chunks = [
            chunk if isinstance(chunk, bytes) else chunk.encode()
            async for chunk in response.body_iterator  # type: ignore[union-attr]
        ]

    assert response.status_code == 200
    assert b"message_stop" in b"".join(chunks)
    assert len(seen) == 1
    assert seen[0][0] == "/anthropic/v1/messages"
    assert seen[0][1]["model"] == "deepseek-flash"


@pytest.mark.asyncio
async def test_forward_x_cashu_request_messages_routes_natively(
    anthropic_stub: tuple[str, list[tuple[str, dict[str, Any]]]],
) -> None:
    api_base, seen = anthropic_stub
    models, _, _ = await _fetch()
    model = models["deepseek-flash"]
    provider = DeepSeekUpstreamProvider(api_key="sk-deepseek")
    provider.base_url = api_base
    request = MagicMock()
    request.method = "POST"
    request.query_params = {}
    request.state.request_id = "req-ds-xcashu-msg"
    request_body = json.dumps(
        {
            "model": "deepseek/deepseek-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 16,
            "stream": True,
        }
    ).encode()
    request.body = AsyncMock(return_value=request_body)
    headers = provider.prepare_headers({"content-type": "application/json"})

    with (
        patch.object(
            provider,
            "_forward_x_cashu_messages_via_litellm",
            new=AsyncMock(side_effect=AssertionError("litellm should not run")),
        ),
        patch.object(
            provider,
            "send_refund",
            new=AsyncMock(return_value="refund-token"),
        ),
    ):
        response = await provider.forward_x_cashu_request(
            request=request,
            path="v1/messages",
            headers=headers,
            amount=5_000,
            unit="sat",
            max_cost_for_model=10_000,
            model_obj=model,
            mint="https://mint",
        )

    assert response.status_code == 200
    assert len(seen) == 1
    assert seen[0][0] == "/anthropic/v1/messages"
    assert seen[0][1]["model"] == "deepseek-flash"


@pytest.mark.asyncio
async def test_forward_request_count_tokens_stays_local() -> None:
    models, _, _ = await _fetch()
    model = models["deepseek-flash"]
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    key = ApiKey(hashed_key="abcdef0123" * 4, balance=1_000_000)
    request = MagicMock()
    request.state.request_id = "req-ds-count"
    session = MagicMock()
    revert = AsyncMock()

    request_body = json.dumps(
        {
            "model": "deepseek-flash",
            "messages": [{"role": "user", "content": "count these tokens"}],
        }
    ).encode()

    with (
        patch.object(
            provider,
            "prepare_request_body",
            side_effect=AssertionError("upstream should not be called"),
        ),
        patch("routstr.upstream.base.revert_pay_for_request", new=revert),
    ):
        response = await provider.forward_request(
            request=request,
            path="v1/messages/count_tokens",
            headers={},
            request_body=request_body,
            key=key,
            max_cost_for_model=10_000,
            session=session,
            model_obj=model,
        )

    revert.assert_awaited_once_with(key, session, 10_000, None)
    assert response.status_code == 200
    body = response.body if isinstance(response.body, bytes) else bytes(response.body)
    payload = json.loads(body.decode())
    assert isinstance(payload["input_tokens"], int)
    assert payload["input_tokens"] > 0


@pytest.mark.asyncio
async def test_forward_x_cashu_count_tokens_stays_local_and_refunds() -> None:
    models, _, _ = await _fetch()
    model = models["deepseek-flash"]
    provider = DeepSeekUpstreamProvider(api_key="sk-test")
    request = MagicMock()
    request.state.request_id = "req-ds-xcashu-count"
    request_body = json.dumps(
        {
            "model": "deepseek-flash",
            "messages": [{"role": "user", "content": "count these tokens"}],
        }
    ).encode()
    request.body = AsyncMock(return_value=request_body)

    with (
        patch.object(
            provider,
            "prepare_request_body",
            side_effect=AssertionError("upstream should not be called"),
        ),
        patch.object(
            provider,
            "send_refund",
            new=AsyncMock(return_value="refund-token"),
        ) as send_refund,
    ):
        response = await provider.forward_x_cashu_request(
            request=request,
            path="v1/messages/count_tokens",
            headers={},
            amount=5_000,
            unit="sat",
            max_cost_for_model=10_000,
            model_obj=model,
            mint="https://mint",
        )

    send_refund.assert_awaited_once_with(
        5_000,
        "sat",
        "https://mint",
        request_id="req-ds-xcashu-count",
    )
    assert response.status_code == 200
    assert response.headers["X-Cashu"] == "refund-token"
    body = response.body if isinstance(response.body, bytes) else bytes(response.body)
    payload = json.loads(body.decode())
    assert isinstance(payload["input_tokens"], int)
    assert payload["input_tokens"] > 0
