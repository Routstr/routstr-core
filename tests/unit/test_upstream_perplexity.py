import json
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from routstr.auth import ReservationSnapshot
from routstr.core.db import ApiKey
from routstr.payment.models import Architecture, Model, Pricing
from routstr.payment.usage import normalize_usage
from routstr.upstream import base
from routstr.upstream.perplexity import PerplexityUpstreamProvider


def _make_model(
    model_id: str, forwarded_model_id: str | None = None
) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        created=0,
        description=f"Test model {model_id}",
        context_length=130000,
        architecture=Architecture(
            modality="text->text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="other",
        ),
        pricing=Pricing(prompt=0.25e-6, completion=2.5e-6, web_search=0.0025),
        forwarded_model_id=forwarded_model_id,
    )


def _make_sse_response(chunks: list[bytes]) -> MagicMock:
    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        for chunk in chunks:
            yield chunk

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {"content-type": "text/event-stream"}
    mock_response.aiter_bytes = aiter_bytes
    return mock_response


async def _collect_stream(response: Any) -> bytes:
    out: list[bytes] = []
    async for chunk in response.body_iterator:
        out.append(chunk if isinstance(chunk, bytes) else chunk.encode())
    return b"".join(out)


@pytest.mark.parametrize(
    ("request_headers", "expected_headers"),
    [
        (
            {},
            {
                "Authorization": "Bearer test-key",
                "accept-encoding": "gzip, deflate, br, identity",
                "X-Pplx-Integration": "routstr",
            },
        ),
        (
            {"x-pplx-integration": "custom"},
            {
                "x-pplx-integration": "custom",
                "Authorization": "Bearer test-key",
                "accept-encoding": "gzip, deflate, br, identity",
            },
        ),
    ],
)
def test_prepare_headers(
    request_headers: dict[str, str], expected_headers: dict[str, str]
) -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")

    assert provider.prepare_headers(request_headers) == expected_headers


@pytest.mark.parametrize(
    ("model_id", "expected_uses_agent", "expected_transformed"),
    [
        ("sonar", True, "perplexity/sonar"),
        ("perplexity/sonar", True, "perplexity/sonar"),
        ("sonar-pro", False, "sonar-pro"),
        ("perplexity/sonar-pro", False, "sonar-pro"),
        ("perplexity/sonar-reasoning-pro", False, "sonar-reasoning-pro"),
    ],
)
def test_model_routing_and_name_transformation(
    model_id: str, expected_uses_agent: bool, expected_transformed: str
) -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model(model_id)

    assert provider.uses_agent_api(model_id) is expected_uses_agent
    assert provider.uses_agent_api(model) is expected_uses_agent
    assert provider.transform_model_name(model_id) == expected_transformed


def test_uses_agent_api_checks_forwarded_model_id() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    aliased = _make_model("search-default", forwarded_model_id="perplexity/sonar")

    assert provider.uses_agent_api(aliased) is True
    assert provider.uses_agent_api(None) is False


@pytest.mark.parametrize(
    ("path", "model_id", "expected_url"),
    [
        ("v1/chat/completions", "perplexity/sonar", "https://api.perplexity.ai/v1/agent"),
        ("chat/completions", "sonar", "https://api.perplexity.ai/v1/agent"),
        ("v1/responses", "perplexity/sonar", "https://api.perplexity.ai/v1/agent"),
        ("v1/agent", None, "https://api.perplexity.ai/v1/agent"),
        ("agent", None, "https://api.perplexity.ai/v1/agent"),
        ("v1/chat/completions", "perplexity/sonar-pro", "https://api.perplexity.ai/chat/completions"),
        ("chat/completions", "sonar-reasoning-pro", "https://api.perplexity.ai/chat/completions"),
        ("v1/chat/completions", None, "https://api.perplexity.ai/chat/completions"),
    ],
)
def test_endpoint_routing(
    path: str, model_id: str | None, expected_url: str
) -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model(model_id) if model_id is not None else None

    normalized = provider.normalize_request_path(path, model)
    assert provider.build_request_url(normalized, model) == expected_url


def test_prepare_request_body_translates_sonar_to_agent_api() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model("perplexity/sonar")
    payload = {
        "model": "perplexity/sonar",
        "messages": [
            {"role": "system", "name": "sys", "content": "Be concise."},
            {"role": "user", "content": "   "},
            {
                "role": "user",
                "name": "alice",
                "content": [
                    {"type": "text", "text": ""},
                    {"type": "text", "text": "What shipped in space news?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "https://example.com/rocket.png", "detail": "high"},
                    },
                ],
            },
            {"role": "assistant", "content": "Artemis II launched."},
        ],
        "stream": True,
        "temperature": 0.3,
        "top_p": 0.9,
        "max_tokens": 512,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "news_summary",
                "schema": {"type": "object", "properties": {"headline": {"type": "string"}}},
            },
        },
        "web_search_options": {
            "max_uses": 5,
            "search_context_size": "high",
            "user_location": {"country": "US"},
            "allowed_domains": ["nasa.gov"],
            "blocked_domains": ["reddit.com", "-spam.example"],
        },
    }

    encoded = provider.prepare_request_body(
        json.dumps(payload).encode(), model, include_stream_usage=True
    )
    assert encoded is not None
    translated = json.loads(encoded)

    assert translated == {
        "model": "perplexity/sonar",
        "input": [
            {
                "role": "system",
                "content": [{"type": "input_text", "text": "Be concise."}],
            },
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "What shipped in space news?"},
                    {
                        "type": "input_image",
                        "image_url": "https://example.com/rocket.png",
                        "detail": "high",
                    },
                ],
            },
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Artemis II launched."}],
            },
        ],
        "tools": [
            {
                "type": "web_search",
                "max_results": 5,
                "user_location": {"country": "US"},
                "search_context_size": "high",
                "filters": {
                    "search_domain_filter": ["nasa.gov", "-reddit.com", "-spam.example"]
                },
            }
        ],
        "tool_choice": "required",
        "stream": True,
        "temperature": 0.3,
        "top_p": 0.9,
        "max_output_tokens": 512,
        "text": {
            "format": {
                "type": "json_schema",
                "name": "news_summary",
                "schema": {
                    "type": "object",
                    "properties": {"headline": {"type": "string"}},
                },
            }
        },
    }
    assert "stream_options" not in translated


def test_prepare_request_body_handles_tool_calls_json_object_and_legacy_filters() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model("sonar")
    payload = {
        "model": "sonar",
        "messages": [
            {"role": "user", "content": "Check status"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_status", "arguments": '{"id":1}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": '{"ok":true}'},
        ],
        "max_completion_tokens": 256,
        "response_format": {"type": "json_object"},
        "search_domain_filter": ["esa.int"],
    }

    encoded = provider.prepare_request_body(json.dumps(payload).encode(), model)
    assert encoded is not None
    translated = json.loads(encoded)

    assert translated["model"] == "perplexity/sonar"
    assert translated["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "Check status"}]},
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "get_status",
            "arguments": '{"id":1}',
        },
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": '{"ok":true}',
        },
    ]
    assert translated["max_output_tokens"] == 256
    assert translated["text"] == {"format": {"type": "json_object"}}
    assert translated["tools"] == [
        {"type": "web_search", "filters": {"search_domain_filter": ["esa.int"]}}
    ]
    assert translated["tool_choice"] == "required"


def test_prepare_request_body_preserves_legacy_sonar_pro_chat_completions() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model("perplexity/sonar-pro")
    payload = {
        "model": "perplexity/sonar-pro",
        "messages": [{"role": "user", "content": "Hello"}],
        "stream": True,
    }

    encoded = provider.prepare_request_body(
        json.dumps(payload).encode(), model, include_stream_usage=True
    )
    assert encoded is not None
    body = json.loads(encoded)

    assert body == {
        "model": "sonar-pro",
        "messages": [{"role": "user", "content": "Hello"}],
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def test_prepare_responses_request_body_for_agent_api() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model("sonar")
    payload = {
        "model": "sonar",
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "   "},
                    {"type": "input_text", "text": "Latest moon mission"},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "input_text", "text": ""}],
            },
        ],
    }

    encoded = provider.prepare_responses_request_body(
        json.dumps(payload).encode(), model
    )
    assert encoded is not None
    body = json.loads(encoded)

    assert body == {
        "model": "perplexity/sonar",
        "input": [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "Latest moon mission"}],
            }
        ],
    }


def test_adapt_chat_completion_response_translates_agent_payload() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model("perplexity/sonar")
    agent_json: dict[str, Any] = {
        "id": "resp_1",
        "object": "response",
        "created_at": 1789819970,
        "status": "completed",
        "model": "perplexity/sonar",
        "output": [
            {
                "type": "search_results",
                "queries": ["artemis news"],
                "results": [
                    {
                        "id": 1,
                        "url": "https://www.nasa.gov/artemis",
                        "title": "Artemis News",
                        "snippet": "Artemis II flew around the Moon.",
                        "date": "2026-09-16",
                        "last_updated": "2026-09-17",
                        "source": "web",
                    },
                    {
                        "id": 2,
                        "url": "https://example.org/undated",
                        "title": "Undated",
                    },
                ],
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Artemis II flew."}],
            },
        ],
        "usage": {
            "input_tokens": 2428,
            "output_tokens": 130,
            "total_tokens": 2558,
            "input_tokens_details": {
                "cached_tokens": 12,
                "cache_creation_input_tokens": 1880,
            },
            "output_tokens_details": {"reasoning_tokens": 0},
            "tool_calls_details": {
                "search_web": {"invocation": 2, "cost_usd": 0.005}
            },
        },
    }

    adapted = provider.adapt_chat_completion_response(
        agent_json, model, requested_model="perplexity/sonar"
    )

    assert adapted["id"] == "resp_1"
    assert adapted["object"] == "chat.completion"
    assert adapted["created"] == 1789819970
    assert adapted["model"] == "perplexity/sonar"
    assert adapted["choices"] == [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": "Artemis II flew.",
                "annotations": [
                    {
                        "type": "url_citation",
                        "url_citation": {
                            "url": "https://www.nasa.gov/artemis",
                            "title": "Artemis News",
                            "date": "2026-09-16",
                            "last_updated": "2026-09-17",
                        },
                    },
                    {
                        "type": "url_citation",
                        "url_citation": {
                            "url": "https://example.org/undated",
                            "title": "Undated",
                        },
                    },
                ],
            },
            "finish_reason": "stop",
        }
    ]
    assert adapted["search_results"] == [
        {
            "url": "https://www.nasa.gov/artemis",
            "title": "Artemis News",
            "snippet": "Artemis II flew around the Moon.",
            "date": "2026-09-16",
            "last_updated": "2026-09-17",
            "source": "web",
        },
        {"url": "https://example.org/undated", "title": "Undated"},
    ]
    assert adapted["citations"] == [
        "https://www.nasa.gov/artemis",
        "https://example.org/undated",
    ]
    assert adapted["usage"] == {
        "prompt_tokens": 2428,
        "completion_tokens": 130,
        "total_tokens": 2558,
        "prompt_tokens_details": {
            "cached_tokens": 12,
            "cache_creation_tokens": 1880,
        },
        "tool_calls_details": {"search_web": {"invocation": 2, "cost_usd": 0.005}},
        "server_tool_use": {"web_search_requests": 2},
    }

    # Both raw Agent API usage and translated chat-completions usage normalize
    # to the same canonical billing counts.
    raw_norm = normalize_usage(agent_json["usage"])
    translated_norm = normalize_usage(adapted["usage"])
    assert raw_norm is not None
    assert translated_norm is not None
    assert raw_norm == translated_norm
    assert translated_norm.input_tokens == 536
    assert translated_norm.output_tokens == 130
    assert translated_norm.cache_read_tokens == 12
    assert translated_norm.cache_write_tokens == 1880
    assert translated_norm.web_search_requests == 2


def test_adapt_chat_completion_response_incomplete_and_tool_calls() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")

    incomplete = provider.adapt_chat_completion_response(
        {
            "id": "resp_len",
            "object": "response",
            "created_at": 1789819971,
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "model": "perplexity/sonar",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Partial..."}],
                }
            ],
        }
    )
    assert incomplete["choices"][0]["finish_reason"] == "length"

    tool_call_resp = provider.adapt_chat_completion_response(
        {
            "id": "resp_tc",
            "object": "response",
            "created_at": 1789819972,
            "status": "completed",
            "model": "perplexity/sonar",
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call_abc",
                    "name": "lookup",
                    "arguments": '{"q":"artemis"}',
                }
            ],
        }
    )
    assert tool_call_resp["choices"][0]["finish_reason"] == "tool_calls"
    assert tool_call_resp["choices"][0]["message"]["content"] is None
    assert tool_call_resp["choices"][0]["message"]["tool_calls"] == [
        {
            "id": "call_abc",
            "type": "function",
            "index": 0,
            "function": {"name": "lookup", "arguments": '{"q":"artemis"}'},
        }
    ]


def test_adapt_chat_completion_response_passes_through_legacy_sonar() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    legacy = {
        "id": "chatcmpl-legacy",
        "object": "chat.completion",
        "created": 1234567890,
        "model": "sonar-pro",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Legacy answer."},
                "finish_reason": "stop",
            }
        ],
        "search_results": [{"url": "https://example.com", "date": "2026-09-01"}],
    }

    assert provider.adapt_chat_completion_response(legacy) is legacy


def test_adapt_chat_completion_stream_events() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    state: dict[str, Any] = {}

    created = provider.adapt_chat_completion_stream_event(
        {
            "type": "response.created",
            "response": {
                "id": "resp_1",
                "created_at": 1789819970,
                "model": "perplexity/sonar",
            },
        },
        requested_model="perplexity/sonar",
        state=state,
    )
    assert created is not None
    assert created["id"] == "resp_1"
    assert created["choices"][0]["delta"] == {"role": "assistant"}

    # Progress and keepalive events are dropped.
    assert (
        provider.adapt_chat_completion_stream_event(
            {"type": "response.reasoning.search_queries", "queries": ["artemis"]},
            requested_model="perplexity/sonar",
            state=state,
        )
        is None
    )
    assert (
        provider.adapt_chat_completion_stream_event(
            {"type": "response.reasoning.search_results", "results": []},
            requested_model="perplexity/sonar",
            state=state,
        )
        is None
    )
    assert (
        provider.adapt_chat_completion_stream_event(
            {"type": "keepalive"},
            requested_model="perplexity/sonar",
            state=state,
        )
        is None
    )

    # Completed search_results item emits top-level search_results, citations,
    # and delta.annotations, reusing id/created from stream state.
    sources = provider.adapt_chat_completion_stream_event(
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "search_results",
                "queries": ["artemis"],
                "results": [
                    {
                        "id": 1,
                        "url": "https://www.nasa.gov/artemis",
                        "title": "Artemis News",
                        "snippet": "Artemis II flew.",
                        "date": "2026-09-16",
                        "last_updated": "2026-09-17",
                        "source": "web",
                    }
                ],
            },
        },
        requested_model="perplexity/sonar",
        state=state,
    )
    assert sources is not None
    assert sources["id"] == "resp_1"
    assert sources["created"] == 1789819970
    assert sources["search_results"] == [
        {
            "url": "https://www.nasa.gov/artemis",
            "title": "Artemis News",
            "snippet": "Artemis II flew.",
            "date": "2026-09-16",
            "last_updated": "2026-09-17",
            "source": "web",
        }
    ]
    assert sources["citations"] == ["https://www.nasa.gov/artemis"]
    assert sources["choices"][0]["delta"]["annotations"] == [
        {
            "type": "url_citation",
            "url_citation": {
                "url": "https://www.nasa.gov/artemis",
                "title": "Artemis News",
                "date": "2026-09-16",
                "last_updated": "2026-09-17",
            },
        }
    ]

    delta = provider.adapt_chat_completion_stream_event(
        {"type": "response.output_text.delta", "delta": "Artemis"},
        requested_model="perplexity/sonar",
        state=state,
    )
    assert delta is not None
    assert delta["choices"][0]["delta"]["content"] == "Artemis"

    completed = provider.adapt_chat_completion_stream_event(
        {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "created_at": 1789819970,
                "model": "perplexity/sonar",
                "status": "completed",
                "output": [],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 25,
                    "total_tokens": 125,
                    "tool_calls_details": {"search_web": {"invocation": 1}},
                },
            },
        },
        requested_model="perplexity/sonar",
        state=state,
    )
    assert completed is not None
    assert state["done"] is True
    assert completed["choices"][0]["finish_reason"] == "stop"
    assert completed["usage"]["prompt_tokens"] == 100
    assert completed["usage"]["completion_tokens"] == 25
    assert completed["usage"]["server_tool_use"] == {"web_search_requests": 1}

    # Legacy chat/completions chunk passes through unchanged.
    legacy_chunk = {
        "id": "chunk-1",
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": "sonar-pro",
        "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}],
        "search_results": [{"url": "https://example.com", "date": "2026-09-01"}],
    }
    assert (
        provider.adapt_chat_completion_stream_event(legacy_chunk, state=state)
        is legacy_chunk
    )


@pytest.mark.asyncio
async def test_handle_non_streaming_chat_completion_translates_agent_response() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model("perplexity/sonar")
    agent_payload = {
        "id": "resp_nonstream",
        "object": "response",
        "created_at": 1789819970,
        "status": "completed",
        "model": "perplexity/sonar",
        "output": [
            {
                "type": "search_results",
                "results": [
                    {
                        "url": "https://www.nasa.gov/artemis",
                        "title": "Artemis News",
                        "date": "2026-09-16",
                    }
                ],
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Artemis II flew."}],
            },
        ],
        "usage": {
            "input_tokens": 500,
            "output_tokens": 50,
            "total_tokens": 550,
            "tool_calls_details": {"search_web": {"invocation": 1}},
        },
    }

    upstream_response = MagicMock()
    upstream_response.status_code = 200
    upstream_response.headers = {"content-type": "application/json"}
    upstream_response.aread = AsyncMock(
        return_value=json.dumps(agent_payload).encode()
    )

    key = MagicMock(spec=ApiKey)
    key.hashed_key = "test_hash_1234"
    key.balance = 5000
    session = MagicMock()
    session.refresh = AsyncMock()
    adjustment = AsyncMock(
        return_value={
            "total_usd": 0.003,
            "total_msats": 3000,
            "input_msats": 1000,
            "output_msats": 2000,
        }
    )

    with patch.object(base, "adjust_payment_for_tokens", adjustment):
        result = await provider.handle_non_streaming_chat_completion(
            response=upstream_response,
            key=key,
            session=session,
            deducted_max_cost=10000,
            requested_model="perplexity/sonar",
            model_obj=model,
        )

    body = json.loads(result.body)
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "Artemis II flew."
    assert body["citations"] == ["https://www.nasa.gov/artemis"]
    assert body["search_results"] == [
        {
            "url": "https://www.nasa.gov/artemis",
            "title": "Artemis News",
            "date": "2026-09-16",
        }
    ]
    assert body["usage"]["prompt_tokens"] == 500
    assert body["usage"]["completion_tokens"] == 50
    assert body["provider"] == "perplexity"
    # Billing received the translated OpenAI usage with web_search_requests.
    billed_payload = adjustment.await_args.args[1]
    assert billed_payload["usage"]["server_tool_use"] == {"web_search_requests": 1}


@pytest.mark.asyncio
async def test_handle_streaming_chat_completion_translates_agent_sse_stream() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model("perplexity/sonar")

    sse_frames = [
        (
            b"event: response.created\n"
            b'data: {"type":"response.created","response":{"id":"resp_s1","created_at":1789819970,"model":"perplexity/sonar"}}\n\n'
            b"event: response.reasoning.search_queries\n"
            b'data: {"type":"response.reasoning.search_queries","queries":["artemis"]}\n\n'
        ),
        (
            b"event: response.output_item.done\n"
            b'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"search_results","results":[{"url":"https://www.nasa.gov/artemis","title":"Artemis News","date":"2026-09-16"}]}}\n\n'
            b"event: response.output_text.delta\n"
            b'data: {"type":"response.output_text.delta","delta":"Artemis II flew."}\n\n'
        ),
        (
            b"event: response.completed\n"
            b'data: {"type":"response.completed","response":{"id":"resp_s1","created_at":1789819970,"model":"perplexity/sonar","status":"completed","output":[],"usage":{"input_tokens":300,"output_tokens":40,"total_tokens":340,"tool_calls_details":{"search_web":{"invocation":1}}}}}\n\n'
        ),
    ]

    key = MagicMock(spec=ApiKey)
    key.hashed_key = "test_hash_stream"
    key.balance = 5000

    adjustment = AsyncMock(
        return_value={
            "total_usd": 0.002,
            "total_msats": 2000,
            "input_msats": 500,
            "output_msats": 1500,
        }
    )
    mock_session = MagicMock()
    mock_session.get = AsyncMock(return_value=key)
    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    mock_ctx.__aexit__ = AsyncMock(return_value=None)

    with (
        patch.object(base, "adjust_payment_for_tokens", adjustment),
        patch.object(base, "create_session", MagicMock(return_value=mock_ctx)),
    ):
        streaming_response = await provider.handle_streaming_chat_completion(
            response=_make_sse_response(sse_frames),
            key=key,
            max_cost_for_model=10000,
            requested_model="perplexity/sonar",
            model_obj=model,
            reservation_snapshot=ReservationSnapshot(
                release_id="rel-1",
                key_hash="test_hash_stream",
                billing_key_hash="test_hash_stream",
                reserved_msats=10000,
            ),
        )
        raw_out = await _collect_stream(streaming_response)

    text_out = raw_out.decode()
    assert "event: response." not in text_out

    data_lines = [
        line.removeprefix("data: ")
        for line in text_out.splitlines()
        if line.startswith("data: ")
    ]
    assert data_lines[-1] == "[DONE]"

    chunks = [json.loads(line) for line in data_lines[:-1]]
    assert any(
        chunk.get("citations") == ["https://www.nasa.gov/artemis"] for chunk in chunks
    )
    assert any(
        chunk.get("choices")
        and chunk["choices"][0]["delta"].get("content") == "Artemis II flew."
        for chunk in chunks
    )
    assert any(
        chunk.get("choices") and chunk["choices"][0].get("finish_reason") == "stop"
        for chunk in chunks
    )
    # Final JSON chunk before [DONE] is the Routstr usage+cost trailer.
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"]["prompt_tokens"] == 300
    assert chunks[-1]["usage"]["completion_tokens"] == 40
    assert chunks[-1]["usage"]["server_tool_use"] == {"web_search_requests": 1}
    billed_payload = adjustment.await_args.args[1]
    assert billed_payload["usage"]["prompt_tokens"] == 300


@pytest.mark.asyncio
async def test_x_cashu_streaming_translates_agent_sse_stream() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model("perplexity/sonar")

    content_str = (
        "event: response.created\n"
        'data: {"type":"response.created","response":{"id":"resp_xc","created_at":1789819970,"model":"perplexity/sonar"}}\n\n'
        "event: response.reasoning.search_queries\n"
        'data: {"type":"response.reasoning.search_queries","queries":["artemis"]}\n\n'
        "event: response.output_text.delta\n"
        'data: {"type":"response.output_text.delta","delta":"Hello from Agent API"}\n\n'
        "event: response.completed\n"
        'data: {"type":"response.completed","response":{"id":"resp_xc","created_at":1789819970,"model":"perplexity/sonar","status":"completed","output":[],"usage":{"input_tokens":200,"output_tokens":30,"total_tokens":230,"tool_calls_details":{"search_web":{"invocation":1}}}}}\n\n'
    )

    with patch.object(
        provider, "send_refund", new=AsyncMock(return_value="cashuArefund")
    ):
        response = await provider.handle_x_cashu_streaming_response(
            content_str,
            httpx.Response(200, headers={"content-type": "text/event-stream"}),
            amount=100,
            unit="sat",
            max_cost_for_model=100000,
            model_obj=model,
        )

    raw_out = (await _collect_stream(response)).decode()
    assert "event: response." not in raw_out
    data_lines = [
        line.removeprefix("data: ")
        for line in raw_out.splitlines()
        if line.startswith("data: ")
    ]
    assert data_lines[-1] == "[DONE]"
    chunks = [json.loads(line) for line in data_lines[:-1]]
    assert any(
        c["choices"][0]["delta"].get("content") == "Hello from Agent API"
        for c in chunks
    )
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["prompt_tokens"] == 200
    assert chunks[-1]["usage"]["completion_tokens"] == 30
    assert chunks[-1]["provider"] == "perplexity"


@pytest.mark.asyncio
async def test_x_cashu_non_streaming_translates_agent_response() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    model = _make_model("perplexity/sonar")
    agent_payload = {
        "id": "resp_xc_ns",
        "object": "response",
        "created_at": 1789819970,
        "status": "completed",
        "model": "perplexity/sonar",
        "output": [
            {
                "type": "search_results",
                "results": [
                    {
                        "url": "https://www.nasa.gov/artemis",
                        "title": "Artemis News",
                        "date": "2026-09-16",
                    }
                ],
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Artemis II flew."}],
            },
        ],
        "usage": {
            "input_tokens": 200,
            "output_tokens": 30,
            "total_tokens": 230,
            "tool_calls_details": {"search_web": {"invocation": 1}},
        },
    }

    with patch.object(
        provider, "send_refund", new=AsyncMock(return_value="cashuArefund")
    ):
        response = await provider.handle_x_cashu_non_streaming_response(
            json.dumps(agent_payload),
            httpx.Response(200, headers={"content-type": "application/json"}),
            amount=100,
            unit="sat",
            max_cost_for_model=100000,
            model_obj=model,
        )

    body = json.loads(response.body)
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "Artemis II flew."
    assert body["citations"] == ["https://www.nasa.gov/artemis"]
    assert body["usage"]["prompt_tokens"] == 200
    assert body["usage"]["completion_tokens"] == 30
    assert body["provider"] == "perplexity"


def test_adapt_chat_completion_stream_incomplete_maps_max_output_tokens() -> None:
    provider = PerplexityUpstreamProvider(api_key="test-key")
    state: dict[str, Any] = {}

    chunk = provider.adapt_chat_completion_stream_event(
        {
            "type": "response.incomplete",
            "response": {
                "id": "resp_inc",
                "created_at": 1789819975,
                "model": "perplexity/sonar",
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60},
            },
        },
        requested_model="perplexity/sonar",
        state=state,
    )

    assert chunk is not None
    assert state["done"] is True
    assert chunk["choices"][0]["finish_reason"] == "length"
    assert chunk["usage"]["prompt_tokens"] == 50
    assert chunk["usage"]["completion_tokens"] == 10

