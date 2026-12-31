"""Issue #992: what a /v1/messages client receives when the upstream streams
several tool calls, or Venice's search documents, over Chat Completions.

Runs the whole dispatch, litellm included, against a loopback server.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Iterator

import pytest

from routstr.payment.models import Architecture, Model, Pricing
from routstr.upstream.litellm_routing import configure_litellm
from routstr.upstream.venice import VeniceUpstreamProvider

pytestmark = pytest.mark.integration

A, B = '{"file_path":"/a"}', '{"file_path":"/b"}'
USAGE = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}


def _call(
    index: int, args: str = "", id: str | None = None, name: str = "Read"
) -> dict[str, Any]:
    if id is None:
        return {"index": index, "function": {"arguments": args}}
    return {
        "index": index,
        "id": id,
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


def _chunk(*calls: dict[str, Any], finish: str | None = None, **delta: Any) -> dict:
    if calls:
        delta["tool_calls"] = list(calls)
    chunk: dict[str, Any] = {
        "id": "c",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if finish:
        chunk["usage"] = USAGE
    return chunk


END = _chunk(finish="tool_calls")
SEARCH = _call(
    0,
    json.dumps(
        {
            "documents": [
                {
                    "id": "1",
                    "title": "T",
                    "url": "https://x.test/",
                    "snippet": "s",
                    "published_at": "2026-12-09",
                },
                {"id": "2", "title": None, "url": None},
                {"id": "3", "title": "no url"},
            ]
        }
    ),
    "web_search_call",
    "web_search",
)


@pytest.fixture
def upstream() -> Iterator[tuple[str, list[dict]]]:
    chunks: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server's spelling
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

        def log_message(self, *args: Any) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", chunks
    finally:
        server.shutdown()
        thread.join(timeout=5)


async def _message(upstream: tuple[str, list[dict]], chunks: list[dict]) -> dict:
    base_url, served = upstream
    served[:] = chunks
    configure_litellm()
    provider = VeniceUpstreamProvider(api_key="sk-test")
    provider.base_url = base_url
    model = Model(
        id="m",
        name="m",
        created=0,
        description="",
        context_length=8192,
        architecture=Architecture(
            modality="text->text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="Unknown",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=0.0, completion=0.0),
    )
    body = {
        "messages": [{"role": "user", "content": "read both"}],
        "max_tokens": 64,
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
    }
    _, message, _ = await provider._dispatch_anthropic_messages(
        request_body=json.dumps(body).encode(), model_obj=model
    )
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        pytest.param([_chunk(_call(0, A, "a"), _call(1, B, "b")), END], id="one-chunk"),
        pytest.param(
            [_chunk(_call(0, A, "a"), _call(1, B, "b"), finish="tool_calls")],
            id="one-chunk-with-finish",
        ),
        pytest.param(
            [
                _chunk(_call(0, "", "a")),
                _chunk(_call(0, A)),
                _chunk(_call(1, "", "b")),
                _chunk(_call(1, B)),
                END,
            ],
            id="sequential",
        ),
        pytest.param(
            [
                _chunk(_call(0, "", "a"), _call(1, "", "b")),
                _chunk(_call(0, A[:8])),
                _chunk(_call(1, B[:8])),
                _chunk(_call(0, A[8:]), _call(1, B[8:])),
                END,
            ],
            id="interleaved",
        ),
        pytest.param(
            [_chunk(_call(0, A, "a")), _chunk(_call(0, B, "b")), END],
            id="every-call-index-0",
        ),
    ],
)
async def test_parallel_calls_stay_separate(
    upstream: tuple[str, list[dict]], chunks: list[dict]
) -> None:
    message = await _message(upstream, chunks)

    assert [(b["id"], b["name"], b["input"]) for b in message["content"]] == [
        ("a", "Read", json.loads(A)),
        ("b", "Read", json.loads(B)),
    ]
    assert message["stop_reason"] == "tool_use"
    assert message["usage"]["output_tokens"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        pytest.param(
            [
                _chunk(_call(0, A, "Read")),
                _chunk(_call(1, B, "Grep", "Grep")),
                _chunk(_call(2, B, "Read")),
                END,
            ],
            id="separate-chunks",
        ),
        pytest.param(
            [
                _chunk(_call(0, A, "Read")),
                _chunk(_call(0, B, "Grep", "Grep")),
                _chunk(_call(0, B, "Read")),
                _chunk(_call(0, "", "Grep", "Grep")),
                END,
            ],
            id="every-call-index-0",
        ),
        pytest.param(
            [
                _chunk(_call(0, A, "Read")),
                _chunk(_call(0, B, "Grep", "Grep")),
                _chunk(_call(0, "", "Read")),
                _chunk(_call(0, B[:8])),
                _chunk(_call(0, B[8:])),
                END,
            ],
            id="every-call-index-0-name-before-arguments",
        ),
        pytest.param(
            [
                _chunk(_call(0, "", "Read"), _call(1, "", "Grep", "Grep")),
                _chunk(_call(2, "", "Read")),
                _chunk(_call(0, A), _call(1, B), _call(2, B)),
                END,
            ],
            id="interleaved",
        ),
    ],
)
async def test_calls_reusing_an_id_are_all_kept(
    upstream: tuple[str, list[dict]], chunks: list[dict]
) -> None:
    message = await _message(upstream, chunks)

    assert [(b["name"], b["input"]) for b in message["content"]] == [
        ("Read", json.loads(A)),
        ("Grep", json.loads(B)),
        ("Read", json.loads(B)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second",
    [
        pytest.param([_chunk(_call(0, B, "Read"))], id="whole"),
        pytest.param(
            [_chunk(_call(0, "", "Read")), _chunk(_call(0, B))],
            id="name-before-arguments",
        ),
    ],
)
@pytest.mark.parametrize("first", [[], [_chunk(_call(0, "", "Now", "Now"))]])
async def test_consecutive_calls_reusing_an_id_are_not_joined(
    upstream: tuple[str, list[dict]], first: list[dict], second: list[dict]
) -> None:
    message = await _message(
        upstream, [*first, _chunk(_call(0, A, "Read")), *second, END]
    )

    reads = [b["input"] for b in message["content"] if b["name"] == "Read"]
    assert reads == [json.loads(A), json.loads(B)]
    assert len(message["content"]) == len(first) + 2


@pytest.mark.asyncio
async def test_text_beside_the_calls_is_kept(
    upstream: tuple[str, list[dict]],
) -> None:
    message = await _message(
        upstream,
        [_chunk(_call(0, A, "a"), _call(1, B, "b"), content="Reading."), END],
    )

    assert message["content"][0]["text"] == "Reading."
    assert [b["input"] for b in message["content"][1:]] == [
        json.loads(A),
        json.loads(B),
    ]


@pytest.mark.asyncio
async def test_text_in_the_finishing_chunk_precedes_its_calls(
    upstream: tuple[str, list[dict]],
) -> None:
    message = await _message(
        upstream,
        [
            _chunk(
                _call(0, A, "a"),
                _call(1, B, "b"),
                content="Reading.",
                finish="tool_calls",
            )
        ],
    )

    assert [b["type"] for b in message["content"]] == ["text", "tool_use", "tool_use"]
    assert [b["input"] for b in message["content"][1:]] == [
        json.loads(A),
        json.loads(B),
    ]


@pytest.mark.asyncio
async def test_venice_search_documents_become_search_results(
    upstream: tuple[str, list[dict]],
) -> None:
    message = await _message(
        upstream,
        [
            _chunk(SEARCH),
            _chunk(content="Found it."),
            _chunk(_call(0, A, "a"), _call(1, B, "b")),
            END,
        ],
    )

    use, result, text, first, second = message["content"]
    assert (use["type"], use["name"]) == ("server_tool_use", "web_search")
    assert result["type"] == "web_search_tool_result"
    assert result["tool_use_id"] == use["id"]
    assert result["content"] == [
        {
            "type": "web_search_result",
            "url": "https://x.test/",
            "title": "T",
            "encrypted_content": "",
            "page_age": "2026-12-09",
        }
    ]
    assert text["text"] == "Found it."
    assert [first["input"], second["input"]] == [json.loads(A), json.loads(B)]
    assert message["usage"]["server_tool_use"] == {"web_search_requests": 1}
    assert message["stop_reason"] == "tool_use"


@pytest.mark.asyncio
async def test_a_search_alone_does_not_ask_the_client_to_run_a_tool(
    upstream: tuple[str, list[dict]],
) -> None:
    # Venice finishes with "tool_calls" because its documents are one.
    message = await _message(upstream, [_chunk(SEARCH), _chunk(content="hi"), END])

    assert "tool_use" not in [b["type"] for b in message["content"]]
    assert message["stop_reason"] == "end_turn"


@pytest.mark.asyncio
async def test_unreadable_search_documents_become_a_search_error(
    upstream: tuple[str, list[dict]],
) -> None:
    broken = _call(0, "{}", "web_search_call", "web_search")
    message = await _message(
        upstream, [_chunk(broken), _chunk(content="hi"), _chunk(finish="stop")]
    )

    assert message["content"][1]["content"] == {
        "type": "web_search_tool_result_error",
        "error_code": "unavailable",
    }
    assert message["stop_reason"] == "end_turn"
