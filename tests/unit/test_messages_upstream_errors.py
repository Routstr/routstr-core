import json
import os
from collections.abc import AsyncGenerator
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import pytest
from litellm.exceptions import MidStreamFallbackError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

os.environ.setdefault("UPSTREAM_BASE_URL", "http://test")
os.environ.setdefault("UPSTREAM_API_KEY", "test")

import routstr.auth as auth_module  # noqa: E402
from routstr.auth import (  # noqa: E402
    ReservationSnapshot,
    get_reservation_snapshot,
    pay_for_request,
)
from routstr.core.db import ApiKey, ReservationRelease  # noqa: E402
from routstr.core.exceptions import UpstreamError  # noqa: E402
from routstr.core.terminal_outcomes import TerminalOutcomeContext  # noqa: E402
from routstr.payment.models import Architecture, Model, Pricing  # noqa: E402
from routstr.upstream.base import BaseUpstreamProvider  # noqa: E402
from routstr.upstream.messages_dispatch import (  # noqa: E402
    collapse_litellm_message,
)

_MIDSTREAM_FAILURE = MidStreamFallbackError(
    message="No credits.",
    model="x",
    llm_provider="openai",
    original_exception=litellm.APIError(
        status_code=500, message="No credits.", llm_provider="openai", model="x"
    ),
)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("You have no credits remaining.", "You have no credits remaining."),
        # upstream_error_from_exception reads `.message`, which omits the
        # "Original exception:" chain that only `str()` appends.
        (_MIDSTREAM_FAILURE.message, "No credits."),
        (str(_MIDSTREAM_FAILURE), "No credits."),
        ("x" * 301, "x" * 299 + "…"),
    ],
)
def test_collapse_litellm_message(message: str, expected: str) -> None:
    assert collapse_litellm_message(message) == expected


_RATE_LIMIT = litellm.RateLimitError(
    message=(
        "Rate limit reached for gpt-4o on tokens per min (TPM): Limit 30000, "
        "Used 29000, Requested 2000. Please try again in 1.2s."
    ),
    llm_provider="openai",
    model="gpt-4o",
)
_BAD_REQUEST = litellm.BadRequestError(
    message="context length exceeded", model="gpt-4o", llm_provider="openai"
)

_MID_STREAM_CASES = [
    pytest.param(_RATE_LIMIT, 429, "UPSTREAM_RATE_LIMIT", id="rate-limit"),
    pytest.param(_BAD_REQUEST, 400, None, id="bad-request"),
    pytest.param(_MIDSTREAM_FAILURE, 500, None, id="midstream-fallback"),
]


def _make_model() -> Model:
    return Model(
        id="gpt-4o",
        name="gpt-4o",
        created=0,
        description="",
        context_length=8192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="x",
            instruct_type=None,
        ),
        pricing=Pricing(
            prompt=0.0,
            completion=0.0,
            request=0.0,
            image=0.0,
            web_search=0.0,
            internal_reasoning=0.0,
            max_cost=0.0,
        ),
    )


def _failing_stream(exc: Exception) -> AsyncIterator[dict]:
    async def gen() -> AsyncIterator[dict]:
        yield {
            "type": "message_start",
            "message": {"id": "msg_1", "model": "gpt-4o", "usage": {}},
        }
        raise exc

    return gen()


def _assert_upstream_error(
    err: UpstreamError, status_code: int, code: str | None
) -> None:
    assert err.status_code == status_code
    assert err.code == code
    assert err.from_upstream_response is True
    assert "litellm." not in str(err)


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "status_code", "code"), _MID_STREAM_CASES)
async def test_non_streaming_aggregation_surfaces_mid_stream_failure(
    exc: Exception, status_code: int, code: str | None
) -> None:
    async def fake_acreate(**kwargs: Any) -> AsyncIterator[dict]:
        return _failing_stream(exc)

    with (
        patch(
            "litellm.anthropic.messages.acreate",
            new=AsyncMock(side_effect=fake_acreate),
        ),
        pytest.raises(UpstreamError) as exc_info,
    ):
        await BaseUpstreamProvider(
            base_url="http://test", api_key="k"
        )._dispatch_anthropic_messages(
            request_body=b'{"messages": [], "max_tokens": 8, "stream": false}',
            model_obj=_make_model(),
        )

    _assert_upstream_error(exc_info.value, status_code, code)


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "status_code", "code"), _MID_STREAM_CASES)
async def test_x_cashu_buffered_stream_surfaces_mid_stream_failure(
    exc: Exception, status_code: int, code: str | None
) -> None:
    provider = BaseUpstreamProvider(base_url="http://test", api_key="k")

    with pytest.raises(UpstreamError) as exc_info:
        await provider._stream_x_cashu_litellm_messages(
            _failing_stream(exc),
            amount=5_000,
            unit="sat",
            max_cost_for_model=10_000,
            requested_model="gpt-4o",
            mint=None,
            request_id="req-test",
        )

    _assert_upstream_error(exc_info.value, status_code, code)


def _parse_sse_frames(raw: bytes) -> list[tuple[str | None, dict[str, Any]]]:
    frames: list[tuple[str | None, dict[str, Any]]] = []
    for block in raw.decode("utf-8").split("\n\n"):
        if not block.strip():
            continue
        event_name: str | None = None
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].lstrip())
        if data_lines:
            frames.append((event_name, json.loads("\n".join(data_lines))))
    return frames


@pytest.mark.asyncio
async def test_native_messages_stream_read_error_finalizes_billing_and_emits_sse_error() -> (
    None
):
    provider = BaseUpstreamProvider(base_url="http://test", api_key="k")
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "messages-read-error-key"
    key.balance = 10_000
    snapshot = ReservationSnapshot(
        release_id="messages-read-error-release",
        key_hash=key.hashed_key,
        billing_key_hash=key.hashed_key,
        reserved_msats=500,
    )
    terminal_outcome = TerminalOutcomeContext(
        outcome_id="messages-read-error",
        model_identifier="claude-sonnet-4",
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    adjust = AsyncMock(
        return_value={"total_msats": 123, "input_tokens": 42, "output_tokens": 3}
    )

    async def truncated_chunks() -> AsyncGenerator[bytes, None]:
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":'
            b'{"id":"msg_1","model":"claude-sonnet-4",'
            b'"usage":{"input_tokens":42,"output_tokens":1}}}\n\n'
        )
        yield (
            b'event: content_block_delta\ndata: {"type":"content_block_delta",'
            b'"index":0,"delta":{"type":"text_delta","text":"Partial answer"}}\n\n'
        )
        raise httpx.ReadError("Connection reset by peer")

    upstream_response = MagicMock(spec=httpx.Response)
    upstream_response.status_code = 200
    upstream_response.headers = {"content-type": "text/event-stream"}
    upstream_response.aiter_bytes = truncated_chunks
    upstream_response.aclose = AsyncMock()

    with (
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
    ):
        response = await provider.handle_streaming_messages_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
            reservation_snapshot=snapshot,
            request_body=b'{"model":"claude-sonnet-4","messages":[{"role":"user","content":"hi"}],"stream":true}',
            terminal_outcome=terminal_outcome,
        )
        emitted = b"".join(
            [
                chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
                async for chunk in response.body_iterator
            ]
        )

    adjust.assert_awaited_once()
    assert adjust.await_args is not None
    billing_data = adjust.await_args.args[1]
    assert billing_data["usage"]["input_tokens"] == 42
    assert billing_data["usage"]["estimated"] is True
    assert adjust.await_args.args[6] is snapshot
    assert adjust.await_args.kwargs["terminal_outcome"] is terminal_outcome
    assert adjust.await_args.kwargs["terminal_usage"] == {"input_tokens": 42}
    upstream_response.aclose.assert_awaited_once()

    assert emitted.count(b"Partial answer") == 1
    frames = _parse_sse_frames(emitted)
    assert [name for name, _ in frames] == [
        "message_start",
        "content_block_delta",
        "cost",
        "error",
    ]
    assert frames[-2][1] == {
        "cost": {"total_msats": 123, "input_tokens": 42, "output_tokens": 3}
    }
    assert frames[-1][1] == {
        "type": "error",
        "error": {
            "type": "api_error",
            "code": "UPSTREAM_UNAVAILABLE",
            "message": "Upstream stream interrupted",
        },
    }


@pytest.mark.asyncio
async def test_native_messages_stream_read_error_settles_reservation_and_records_outcome() -> (
    None
):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)

    provider = BaseUpstreamProvider(
        base_url="http://test", api_key="k", provider_fee=1.0
    )
    key = ApiKey(hashed_key="messages-read-error-db-key", balance=10_000)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500, session)
        snapshot = await get_reservation_snapshot(key, session)

    terminal_outcome = TerminalOutcomeContext(
        outcome_id="messages-read-error-db",
        model_identifier="gpt-4o",
    )

    async def truncated_chunks() -> AsyncGenerator[bytes, None]:
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":'
            b'{"id":"msg_1","model":"gpt-4o","usage":{}}}\n\n'
        )
        yield (
            b'event: content_block_delta\ndata: {"type":"content_block_delta",'
            b'"index":0,"delta":{"type":"text_delta","text":"Hello"}}\n\n'
        )
        raise httpx.ReadError("EOF while reading upstream body")

    upstream_response = MagicMock(spec=httpx.Response)
    upstream_response.status_code = 200
    upstream_response.headers = {"content-type": "text/event-stream"}
    upstream_response.aiter_bytes = truncated_chunks
    upstream_response.aclose = AsyncMock()
    record_outcome = MagicMock()

    try:
        with (
            patch(
                "routstr.upstream.base.create_session",
                side_effect=lambda: AsyncSession(engine, expire_on_commit=False),
            ),
            patch(
                "routstr.upstream.base.adjust_payment_for_tokens",
                auth_module.adjust_payment_for_tokens,
            ),
            patch("routstr.auth.record_terminal_outcome", record_outcome),
        ):
            response = await provider.handle_streaming_messages_completion(
                response=upstream_response,
                key=key,
                max_cost_for_model=500,
                model_obj=_make_model(),
                reservation_snapshot=snapshot,
                request_body=b'{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}],"stream":true}',
                terminal_outcome=terminal_outcome,
            )
            emitted = b"".join(
                [
                    chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
                    async for chunk in response.body_iterator
                ]
            )
    finally:
        await auth_module._stop_reservation_heartbeat(snapshot.release_id)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        settled_key = await session.get(ApiKey, key.hashed_key)
        record = await session.get(ReservationRelease, snapshot.release_id)
        assert settled_key is not None
        assert settled_key.reserved_balance == 0
        assert record is not None and record.status == "charged"
    await engine.dispose()

    record_outcome.assert_called_once()
    assert record_outcome.call_args.args[0].outcome_id == terminal_outcome.outcome_id
    assert emitted.count(b"Hello") == 1
    frames = _parse_sse_frames(emitted)
    assert frames[-1] == (
        "error",
        {
            "type": "error",
            "error": {
                "type": "api_error",
                "code": "UPSTREAM_UNAVAILABLE",
                "message": "Upstream stream interrupted",
            },
        },
    )


@pytest.mark.asyncio
async def test_litellm_messages_stream_read_error_finalizes_billing_and_emits_sse_error() -> (
    None
):
    provider = BaseUpstreamProvider(base_url="http://test", api_key="k")
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "litellm-read-error-key"
    key.balance = 10_000
    snapshot = ReservationSnapshot(
        release_id="litellm-read-error-release",
        key_hash=key.hashed_key,
        billing_key_hash=key.hashed_key,
        reserved_msats=500,
    )
    terminal_outcome = TerminalOutcomeContext(
        outcome_id="litellm-read-error",
        model_identifier="gpt-4o",
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    adjust = AsyncMock(
        return_value={"total_msats": 75, "input_tokens": 10, "output_tokens": 2}
    )

    async def truncated_events() -> AsyncIterator[dict[str, Any]]:
        yield {
            "type": "message_start",
            "message": {"id": "msg_1", "model": "gpt-4o", "usage": {}},
        }
        yield {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Partial translated"},
        }
        raise httpx.ReadError("Upstream socket closed")

    with (
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
    ):
        response = provider._stream_litellm_messages(
            iterator=truncated_events(),
            key=key,
            max_cost_for_model=500,
            requested_model="gpt-4o",
            model_obj=_make_model(),
            reservation_snapshot=snapshot,
            request_body=b'{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}],"stream":true}',
            terminal_outcome=terminal_outcome,
        )
        emitted = b"".join(
            [
                chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
                async for chunk in response.body_iterator
            ]
        )

    adjust.assert_awaited_once()
    assert adjust.await_args is not None
    assert adjust.await_args.args[6] is snapshot
    assert adjust.await_args.kwargs["terminal_outcome"] is terminal_outcome
    assert emitted.count(b"Partial translated") == 1
    frames = _parse_sse_frames(emitted)
    assert [name for name, _ in frames] == [
        "message_start",
        "content_block_delta",
        "cost",
        "error",
    ]
    assert frames[-1][1] == {
        "type": "error",
        "error": {
            "type": "api_error",
            "code": "UPSTREAM_UNAVAILABLE",
            "message": "Upstream stream interrupted",
        },
    }
