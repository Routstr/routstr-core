import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

os.environ.setdefault("UPSTREAM_BASE_URL", "http://test")
os.environ.setdefault("UPSTREAM_API_KEY", "test")

from routstr.core.terminal_outcomes import TerminalOutcomeContext  # noqa: E402
from routstr.payment.cost_calculation import CostData  # noqa: E402
from routstr.upstream.base import BaseUpstreamProvider, _parse_sse_events  # noqa: E402
from routstr.upstream.terminal_outcome_tracking import (  # noqa: E402
    record_x_cashu_terminal_outcome,
)


def _make_provider() -> BaseUpstreamProvider:
    return BaseUpstreamProvider(base_url="http://test", api_key="test-key")


def _make_httpx_response(status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, headers={})


def _make_cost_data(total_msats: int = 5000) -> CostData:
    return CostData(
        base_msats=0,
        input_msats=3000,
        output_msats=2000,
        total_msats=total_msats,
        total_usd=0.00025,
        input_tokens=100,
        output_tokens=50,
        input_source="reported",
        output_source="reported",
    )


def test_zero_usage_x_cashu_preserves_captured_presence() -> None:
    record = MagicMock()
    context = TerminalOutcomeContext(
        outcome_id="zero-usage",
        model_identifier="author/model",
        input_source="reported",
        output_source="reported",
        cache_read_source="missing",
        cache_creation_source="missing",
    )

    with patch("routstr.upstream.terminal_outcome_tracking.record_terminal_outcome", record):
        record_x_cashu_terminal_outcome(
            context,
            None,
            amount=10,
            unit="sat",
        )

    recorded_context = record.call_args.args[0]
    assert recorded_context.input_source == recorded_context.output_source == "reported"
    assert record.call_args.kwargs["revenue_msats"] == 10_000


def test_x_cashu_outcome_keeps_billing_labels_for_counts_upstream_left_out() -> None:
    writer = MagicMock()
    with patch("routstr.core.terminal_outcomes.terminal_outcome_writer", writer):
        record_x_cashu_terminal_outcome(
            TerminalOutcomeContext("partial-usage", "author/model"),
            {
                "input_tokens": 3,
                "output_tokens": 2,
                "input_source": "estimated",
                "output_source": "estimated",
            },
            amount=100,
            unit="msat",
            usage={"input_tokens": 100},
        )

    queued = writer.submit.call_args.args[0]
    assert (queued.input_tokens, queued.input_source) == (100, "reported")
    assert (queued.output_tokens, queued.output_source) == (2, "estimated")


# ---------------------------------------------------------------------------
# Non-streaming (chat completions)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_non_streaming_includes_cost_sats() -> None:
    provider = _make_provider()
    cost_data = _make_cost_data(total_msats=5000)

    response_body = {
        "model": "gpt-4o",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "cost": 0.00025,
        },
    }
    content_str = json.dumps(response_body)
    httpx_response = _make_httpx_response()

    with (
        patch.object(provider, "get_x_cashu_cost", new=AsyncMock(return_value=cost_data)),
        patch.object(provider, "send_refund", new=AsyncMock(return_value="cashuA_refund_token")),
    ):
        response = await provider.handle_x_cashu_non_streaming_response(
            content_str=content_str,
            response=httpx_response,
            amount=10000,
            unit="msat",
            max_cost_for_model=10000,
            mint=None,
        )

    body = json.loads(response.body)
    assert body["usage"]["cost_sats"] == 5  # 5000 msats // 1000
    assert body["usage"]["cost"]["total_msats"] == 5000
    assert body["usage"]["cost"]["input_msats"] == 3000
    assert body["usage"]["cost"]["output_msats"] == 2000
    assert response.headers["x-routstr-cost-msats"] == "5000"
    assert response.headers["x-routstr-input-cost-msats"] == "3000"
    assert response.headers["x-routstr-output-cost-msats"] == "2000"


@pytest.mark.asyncio
async def test_non_streaming_cost_sats_value_rounds_down() -> None:
    provider = _make_provider()
    cost_data = _make_cost_data(total_msats=1999)
    settlement_order: list[str] = []

    async def persist_refund(*args: object, **kwargs: object) -> str:
        settlement_order.append("refund")
        return "cashuA_refund_token"

    def record_outcome(*args: object, **kwargs: object) -> None:
        settlement_order.append("record")

    send_refund = AsyncMock(side_effect=persist_refund)
    record = MagicMock(side_effect=record_outcome)

    response_body = {"model": "gpt-4o", "usage": {"prompt_tokens": 10}}
    content_str = json.dumps(response_body)

    with (
        patch.object(provider, "get_x_cashu_cost", new=AsyncMock(return_value=cost_data)),
        patch.object(provider, "send_refund", new=send_refund),
        patch("routstr.upstream.terminal_outcome_tracking.record_terminal_outcome", record),
    ):
        response = await provider.handle_x_cashu_non_streaming_response(
            content_str=content_str,
            response=_make_httpx_response(),
            amount=10,
            unit="sat",
            max_cost_for_model=10000,
            request_id="sat-rounding-request",
            terminal_outcome=TerminalOutcomeContext("sat-rounding-request", None),
        )

    body = json.loads(response.body)
    assert body["usage"]["cost_sats"] == 1  # 1999 // 1000
    send_refund.assert_awaited_once_with(
        8, "sat", None, request_id="sat-rounding-request"
    )
    record.assert_called_once()
    recorded_context = record.call_args.args[0]
    assert recorded_context.input_source == recorded_context.output_source == "reported"
    assert recorded_context.cache_read_source == "missing"
    assert recorded_context.cache_creation_source == "missing"
    assert record.call_args.kwargs["revenue_msats"] == 2000
    assert settlement_order == ["refund", "record"]


@pytest.mark.asyncio
async def test_non_streaming_preserves_tokens_and_replaces_upstream_cost() -> None:
    provider = _make_provider()
    cost_data = _make_cost_data(total_msats=3000)

    response_body = {
        "model": "gpt-4o",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "cost": 0.00015,
        },
    }

    with (
        patch.object(provider, "get_x_cashu_cost", new=AsyncMock(return_value=cost_data)),
        patch.object(provider, "send_refund", new=AsyncMock(return_value="cashuA_refund_token")),
    ):
        response = await provider.handle_x_cashu_non_streaming_response(
            content_str=json.dumps(response_body),
            response=_make_httpx_response(),
            amount=10000,
            unit="msat",
            max_cost_for_model=10000,
        )

    body = json.loads(response.body)
    usage = body["usage"]
    assert usage["prompt_tokens"] == 100
    assert usage["completion_tokens"] == 50
    assert usage["total_tokens"] == 150
    assert usage["cost"]["total_msats"] == 3000
    assert usage["cost"]["total_usd"] == 0.00025
    assert usage["cost_sats"] == 3


# ---------------------------------------------------------------------------
# Streaming (chat completions)
# ---------------------------------------------------------------------------

async def _collect_streaming(response: object) -> list[str]:
    chunks: list[str] = []
    async for chunk in response.body_iterator:  # type: ignore[attr-defined]
        if isinstance(chunk, bytes):
            chunks.append(chunk.decode("utf-8"))
        else:
            chunks.append(str(chunk))
    return chunks


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["data:", "data: "])
async def test_streaming_includes_cost_sats_in_usage_chunk(prefix: str) -> None:
    provider = _make_provider()
    cost_data = _make_cost_data(total_msats=7000)

    usage_chunk = {
        "id": "chatcmpl-123",
        "model": "gpt-4o",
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
    }
    content_str = "\n\n".join([
        'data: {"id":"chatcmpl-123","model":"gpt-4o","choices":[]}',
        f"{prefix}{json.dumps(usage_chunk)}",
        "data: [DONE]",
    ])

    with (
        patch.object(provider, "get_x_cashu_cost", new=AsyncMock(return_value=cost_data)),
        patch.object(provider, "send_refund", new=AsyncMock(return_value="cashuA_refund_token")),
    ):
        response = await provider.handle_x_cashu_streaming_response(
            content_str=content_str,
            response=_make_httpx_response(),
            amount=10000,
            unit="msat",
            max_cost_for_model=10000,
            mint=None,
        )

    chunks = await _collect_streaming(response)

    full_output = "".join(chunks)
    usage_line = next(
        line for line in full_output.split("\n") if '"usage"' in line and "cost_sats" in line
    )
    data_json = json.loads(usage_line.removeprefix("data:"))
    assert data_json["usage"]["cost_sats"] == 7  # 7000 // 1000


@pytest.mark.asyncio
async def test_streaming_multiline_usage_preserves_event_framing() -> None:
    provider = _make_provider()
    cost = AsyncMock(return_value=_make_cost_data(total_msats=7000))
    prefix = ": heartbeat\r\n\r\ndata:42\n\ndata:invalid\r\r"
    fields = "id: 42\r\nevent: chunk\r\n"
    middle = ": interleaved comment\r\nretry: 500\r\n"
    suffix = "\r\ndata:[DONE]"
    usage = {"prompt_tokens": 10, "completion_tokens": 2}
    body = (
        prefix + fields
        + 'data:{"metadata":\r\n'
        + middle
        + 'data: {"usage":{"prompt_tokens":999}}\r\n'
        + f'data:  ,"model":"real","usage":{json.dumps(usage)}}}\r\n'
        + suffix
    )

    with patch.object(provider, "get_x_cashu_cost", new=cost):
        response = await provider.handle_x_cashu_streaming_response(
            content_str=body,
            response=_make_httpx_response(),
            amount=7000,
            unit="msat",
            max_cost_for_model=7000,
        )

    assert cost.await_args is not None
    assert cost.await_args.args[0] == {"model": "real", "usage": usage}
    streamed = "".join(await _collect_streaming(response))
    start = prefix + fields + "data: "
    end = "\r\n" + middle + "data:\r\ndata:\r\n" + suffix
    assert streamed.startswith(start) and streamed.endswith(end)
    payload = json.loads(streamed[len(start) : -len(end)])
    assert payload["usage"]["cost_sats"] == 7
    assert payload["metadata"] == {"usage": {"prompt_tokens": 999}}


@pytest.mark.asyncio
async def test_streaming_mixed_endings_keep_done_event_separate() -> None:
    provider = _make_provider()
    body = 'data:{"usage":\rdata:{"prompt_tokens":1}}\n\ndata:[DONE]\n\n'

    with patch.object(provider, "get_x_cashu_cost", new=AsyncMock(return_value=None)):
        response = await provider.handle_x_cashu_streaming_response(
            content_str=body,
            response=_make_httpx_response(),
            amount=1000,
            unit="msat",
            max_cost_for_model=1000,
        )

    streamed = "".join(await _collect_streaming(response))
    (_, annotated), (_, done) = _parse_sse_events(streamed)
    assert json.loads(annotated)["provider"] == "base"
    assert done == "[DONE]"


@pytest.mark.asyncio
@pytest.mark.parametrize("first_event", [
    'data: {"id":"c","model":"gpt-4o","choices":[{"delta":{"content":"hi"}}],"usage":null}',
    'data:{"message":\ndata:"warming up"}',
    'data:{"usage":"pending"}',
    'data:{"message":{"usage":42}}',
], ids=["null-usage", "multiline-notice", "scalar-usage", "scalar-message-usage"])
async def test_streaming_ignores_non_usage_event_before_actual_usage(first_event: str) -> None:
    provider = _make_provider()
    get_cost = AsyncMock(return_value=_make_cost_data(total_msats=200))
    send_refund = AsyncMock(return_value="cashuA_refund_token")
    content_str = "\n\n".join([
        first_event,
        'data: {"id":"c","model":"gpt-4o","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}',
        "data: [DONE]",
    ])

    with (
        patch.object(provider, "get_x_cashu_cost", new=get_cost),
        patch.object(provider, "send_refund", new=send_refund),
    ):
        response = await provider.handle_x_cashu_streaming_response(
            content_str=content_str,
            response=_make_httpx_response(),
            amount=10000,
            unit="msat",
            max_cost_for_model=10000,
            mint=None,
        )
        streamed = "".join(await _collect_streaming(response))

    assert get_cost.await_args is not None
    assert get_cost.await_args.args[0] == {
        "model": "gpt-4o", "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    send_refund.assert_awaited_once_with(9800, "msat", None, request_id=None)
    assert response.headers["x-cashu"] == "cashuA_refund_token"
    (_, first), (_, billed), (_, done) = _parse_sse_events(streamed)
    original = json.loads(_parse_sse_events(first_event)[0][1])
    first_payload = json.loads(first)
    assert first_payload.get("usage") == original.get("usage")
    assert first_payload.get("message") == original.get("message")
    assert json.loads(billed)["usage"]["cost"]["total_msats"] == 200
    assert done == "[DONE]"


@pytest.mark.asyncio
async def test_streaming_null_usage_updates_model_for_later_measured_usage() -> None:
    provider = _make_provider()
    get_cost = AsyncMock(return_value=None)
    body = '\n\n'.join([
        'data:{"model":"model-a"}',
        'data:{"model":"model-b","usage":null}',
        'data:{"usage":{"prompt_tokens":10,"completion_tokens":2}}',
        'data:[DONE]',
    ])

    with patch.object(provider, "get_x_cashu_cost", new=get_cost):
        await provider.handle_x_cashu_streaming_response(
            content_str=body,
            response=_make_httpx_response(),
            amount=10000,
            unit="msat",
            max_cost_for_model=10000,
        )

    assert get_cost.await_args is not None
    assert get_cost.await_args.args[0] == {
        "model": "model-b", "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }


@pytest.mark.asyncio
async def test_streaming_scalar_usage_does_not_reprice_measured_usage() -> None:
    provider = _make_provider()
    get_cost = AsyncMock(return_value=None)
    body = '\n\n'.join([
        'data:{"model":"model-a","usage":{"prompt_tokens":10,"completion_tokens":2}}',
        'data:{"model":"model-b","usage":"pending"}',
        'data:[DONE]',
    ])

    with patch.object(provider, "get_x_cashu_cost", new=get_cost):
        await provider.handle_x_cashu_streaming_response(
            content_str=body,
            response=_make_httpx_response(),
            amount=10000,
            unit="msat",
            max_cost_for_model=10000,
        )

    assert get_cost.await_args is not None
    assert get_cost.await_args.args[0] == {
        "model": "model-a", "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }


@pytest.mark.asyncio
async def test_streaming_non_usage_chunks_unmodified() -> None:
    provider = _make_provider()
    cost_data = _make_cost_data(total_msats=2000)

    regular_chunk = {"id": "chatcmpl-123", "model": "gpt-4o", "choices": [{"delta": {"content": "hi"}}]}
    usage_chunk = {"id": "chatcmpl-123", "model": "gpt-4o", "usage": {"prompt_tokens": 10}}
    content_str = "\n\n".join([
        f"data: {json.dumps(regular_chunk)}",
        f"data: {json.dumps(usage_chunk)}",
        "data: [DONE]",
    ])

    with (
        patch.object(provider, "get_x_cashu_cost", new=AsyncMock(return_value=cost_data)),
        patch.object(provider, "send_refund", new=AsyncMock(return_value="cashuA_refund_token")),
    ):
        response = await provider.handle_x_cashu_streaming_response(
            content_str=content_str,
            response=_make_httpx_response(),
            amount=10000,
            unit="msat",
            max_cost_for_model=10000,
        )

    chunks = await _collect_streaming(response)

    lines = [
        line for line in "".join(chunks).split("\n")
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    regular_line_data = json.loads(lines[0][6:])
    # regular chunk should not have cost_sats injected
    assert "cost_sats" not in regular_line_data.get("usage", {})


@pytest.mark.asyncio
async def test_streaming_no_space_error_event_is_not_recorded() -> None:
    provider = _make_provider()
    record = MagicMock()

    with (
        patch("routstr.upstream.terminal_outcome_tracking.record_terminal_outcome", record),
        patch.object(
            provider, "send_refund", new=AsyncMock(side_effect=RuntimeError("mint down"))
        ),
        pytest.raises(RuntimeError),
    ):
        await provider.handle_x_cashu_streaming_response(
            content_str='data:{"type":"error","error":{"message":"failed"}}\n\n',
            response=_make_httpx_response(),
            amount=10,
            unit="sat",
            max_cost_for_model=10_000,
            request_id="no-space-error",
            terminal_outcome=TerminalOutcomeContext("no-space-error", None),
        )

    record.assert_not_called()


@pytest.mark.asyncio
async def test_streaming_no_space_lines_are_billed() -> None:
    provider = _make_provider()
    cost = AsyncMock(return_value=None)
    body = 'data:{"usage":{"prompt_tokens":100,"completion_tokens":50}}\n\n'

    with patch.object(provider, "get_x_cashu_cost", new=cost):
        response = await provider.handle_x_cashu_streaming_response(
            content_str=body,
            response=_make_httpx_response(),
            amount=10,
            unit="sat",
            max_cost_for_model=10_000,
            request_id="no-space-usage",
        )

    assert cost.await_args is not None
    assert cost.await_args.args[0]["usage"] == {
        "prompt_tokens": 100,
        "completion_tokens": 50,
    }
    streamed = "".join(await _collect_streaming(response)).strip()
    assert json.loads(streamed[len("data:") :])["provider"] == "base"


@pytest.mark.asyncio
async def test_streaming_no_space_usage_is_still_recorded_as_reported() -> None:
    provider = _make_provider()
    record = MagicMock()
    body = 'data:{"usage":{"prompt_tokens":100,"completion_tokens":5}}\n\ndata:[DONE]\n\n'

    with (
        patch("routstr.upstream.terminal_outcome_tracking.record_terminal_outcome", record),
        patch.object(provider, "get_x_cashu_cost", new=AsyncMock(return_value=None)),
    ):
        await provider.handle_x_cashu_streaming_response(
            content_str=body,
            response=_make_httpx_response(),
            amount=10,
            unit="sat",
            max_cost_for_model=10_000,
            request_id="no-space-recorded",
            terminal_outcome=TerminalOutcomeContext("no-space-recorded", None),
        )

    context = record.call_args.args[0]
    assert (context.input_source, context.output_source) == ("reported", "reported")
    assert record.call_args.kwargs["usage"] == {
        "prompt_tokens": 100,
        "completion_tokens": 5,
    }


@pytest.mark.asyncio
async def test_native_messages_stream_keeps_input_usage_in_stats() -> None:
    provider = _make_provider()
    body = (
        'event: message_start\ndata: {"type":"message_start","message":{"model":"test-model","usage":{"input_tokens":10,"output_tokens":0}}}\n\n'
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":5}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )
    writer = MagicMock()
    send_refund = AsyncMock(return_value="cashu-refund")
    with (
        patch("routstr.core.terminal_outcomes.terminal_outcome_writer", writer),
        patch.object(provider, "send_refund", send_refund),
        patch(
            "routstr.payment.cost_calculation._get_pricing_rates",
            return_value=(1_000.0, 1_000.0, 1_000.0, 1_000.0, "configured"),
        ),
        patch("routstr.payment.cost_calculation.sats_usd_price", return_value=0.0005),
    ):
        response = await provider.handle_x_cashu_streaming_response(
            content_str=body,
            response=_make_httpx_response(),
            amount=100,
            unit="msat",
            max_cost_for_model=100,
            request_id="messages-request",
            terminal_outcome=TerminalOutcomeContext("messages-request", None),
        )
        await _collect_streaming(response)

    send_refund.assert_awaited_once_with(
        85, "msat", None, request_id="messages-request"
    )
    assert response.headers["x-cashu"] == "cashu-refund"
    writer.submit.assert_called_once()
    outcome = writer.submit.call_args.args[0]
    assert outcome.revenue_msats == 15
    assert (outcome.input_tokens, outcome.output_tokens) == (10, 5)
    assert outcome.input_source == outcome.output_source == "reported"
    writer.declare_loss.assert_not_called()
