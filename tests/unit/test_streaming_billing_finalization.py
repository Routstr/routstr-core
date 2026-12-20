import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

import routstr.auth as auth_module
import routstr.upstream.gemini_messages as gemini_messages
from routstr.auth import (
    ReservationSnapshot,
    adjust_payment_for_tokens,
    get_reservation_snapshot,
    pay_for_request,
    release_reservation,
)
from routstr.core.db import ApiKey, ReservationRelease
from routstr.core.terminal_outcomes import TerminalOutcomeContext
from routstr.payment.cost_calculation import MaxCostData
from routstr.payment.models import Architecture, Model, Pricing
from routstr.payment.usage import normalize_usage
from routstr.upstream.base import BaseUpstreamProvider
from routstr.upstream.terminal_outcome_tracking import (
    TerminalOutcomeState,
    observe_terminal_sse_bytes,
)


async def _engine() -> AsyncEngine:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    return engine


@pytest.mark.asyncio
async def test_release_reservation_is_durable_and_idempotent() -> None:
    engine = await _engine()
    key = ApiKey(hashed_key="key", balance=1_000)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500, session)
        snapshot = await get_reservation_snapshot(key, session)

        record = await session.get(ReservationRelease, snapshot.release_id)
        assert record is not None and record.status == "active"
        assert await release_reservation(snapshot, session, 500) is True
        assert await release_reservation(snapshot, session, 500) is True

        await session.refresh(key)
        await session.refresh(record)
        assert key.reserved_balance == 0
        assert key.reserved_at is None
        assert record.status == "released"
    await engine.dispose()


@pytest.mark.asyncio
async def test_release_only_owns_its_concurrent_reservation() -> None:
    engine = await _engine()
    key = ApiKey(hashed_key="key", balance=1_000)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(key)
        await session.commit()

        await pay_for_request(key, 400, session)
        first = await get_reservation_snapshot(key, session)
        await pay_for_request(key, 400, session)
        second = await get_reservation_snapshot(key, session)

        assert first.release_id != second.release_id
        assert await release_reservation(first, session, 400) is True
        assert await release_reservation(first, session, 400) is True
        await session.refresh(key)
        assert key.reserved_balance == 400

        assert await release_reservation(second, session, 400) is True
        await session.refresh(key)
        assert key.reserved_balance == 0
    await engine.dispose()


@pytest.mark.asyncio
async def test_release_clears_reservation_aggregates_atomically() -> None:
    engine = await _engine()
    key = ApiKey(hashed_key="key", balance=1_000)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500, session)
        snapshot = await get_reservation_snapshot(key, session)

        assert await release_reservation(snapshot, session, 500) is True
        await session.refresh(key)
        assert (key.reserved_balance, key.reserved_at) == (0, None)
    await engine.dispose()


@pytest.mark.asyncio
async def test_release_repairs_partial_aggregate_corruption() -> None:
    """An aggregate that no longer holds the reservation must not leave
    the durable row active forever: the release rolls the subtraction back and
    terminalizes the reservation without touching aggregates."""
    engine = await _engine()
    key = ApiKey(hashed_key="key", balance=1_000)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500, session)
        snapshot = await get_reservation_snapshot(key, session)
        key.reserved_balance = 100
        session.add(key)
        await session.commit()

        assert await release_reservation(snapshot, session, 500) is True
        await session.refresh(key)
        record = await session.get(ReservationRelease, snapshot.release_id)
        # Aggregates untouched — legacy cleanup reconciles them when stale.
        assert key.reserved_balance == 100
        assert record is not None and record.status == "released"
    await engine.dispose()


@pytest.mark.asyncio
async def test_post_commit_failure_cannot_release_charged_reservation() -> None:
    engine = await _engine()
    key = ApiKey(hashed_key="key", balance=1_000)
    cost = MaxCostData(
        base_msats=500,
        input_msats=0,
        output_msats=0,
        total_msats=500,
        input_source="reported",
        cache_read_source="reported",
    )
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500, session)
        snapshot = await get_reservation_snapshot(key, session)
        terminal_outcome = TerminalOutcomeContext(
            outcome_id="post-commit-refresh-failure",
            model_identifier="test-model",
        )
        record_outcome = MagicMock()

        with (
            patch("routstr.auth.calculate_cost", AsyncMock(return_value=cost)),
            patch("routstr.auth.record_terminal_outcome", record_outcome),
            patch.object(
                session,
                "refresh",
                AsyncMock(side_effect=SQLAlchemyError("post-commit refresh failed")),
            ),
        ):
            with pytest.raises(SQLAlchemyError, match="post-commit refresh failed"):
                await adjust_payment_for_tokens(
                    key,
                    {},
                    session,
                    500,
                    reservation_snapshot=snapshot,
                    terminal_outcome=terminal_outcome,
                )

        await session.rollback()
        assert await release_reservation(snapshot, session, 500) is False
        charged_key = await session.get(ApiKey, "key")
        record = await session.get(ReservationRelease, snapshot.release_id)
        assert charged_key is not None
        assert (charged_key.balance, charged_key.reserved_balance) == (500, 0)
        assert record is not None and record.status == "charged"
        record_outcome.assert_called_once_with(
            TerminalOutcomeContext(
                outcome_id="post-commit-refresh-failure",
                model_identifier="test-model",
                pricing_source="missing",
                input_source="reported",
                output_source="missing",
                cache_read_source="reported",
                cache_creation_source="missing",
            ),
            input_tokens=0,
            output_tokens=0,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
            revenue_msats=500,
            usage=None,
        )
    await engine.dispose()


@pytest.mark.asyncio
async def test_generic_stream_settlement_uses_explicit_reservation() -> None:
    engine = await _engine()
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key", provider_fee=1.0
    )
    key = ApiKey(hashed_key="generic-key", balance=1_000)
    cost = MaxCostData(
        base_msats=500,
        input_msats=0,
        output_msats=0,
        total_msats=500,
    )

    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500, session)
        snapshot = await get_reservation_snapshot(key, session)

    context_token = auth_module._current_reservation.set(None)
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
            patch("routstr.auth.calculate_cost", AsyncMock(return_value=cost)),
        ):
            await provider._finalize_generic_streaming_payment(
                key.hashed_key,
                500,
                "audio/speech",
                model_obj=None,
                provider_fee=provider.provider_fee,
                reservation_snapshot=snapshot,
            )
    finally:
        auth_module._current_reservation.reset(context_token)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        settled_key = await session.get(ApiKey, key.hashed_key)
        record = await session.get(ReservationRelease, snapshot.release_id)
        assert settled_key is not None
        assert (settled_key.balance, settled_key.reserved_balance) == (500, 0)
        assert record is not None and record.status == "charged"
    await engine.dispose()


def _opaque_stream_response(*chunks: bytes) -> MagicMock:
    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        for chunk in chunks:
            yield chunk

    response = MagicMock(spec=httpx.Response)
    response.aiter_bytes = aiter_bytes
    response.aclose = AsyncMock()
    return response


class _CountingAsyncByteStream(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks
        self.close_count = 0

    async def __aiter__(self) -> AsyncGenerator[bytes, None]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.close_count += 1


@pytest.mark.asyncio
async def test_generic_stream_completion_settles_and_closes_once() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    finalize = AsyncMock()
    provider._finalize_generic_streaming_payment = finalize  # type: ignore[method-assign]
    response = _opaque_stream_response(b"first", b"second")
    reservation = MagicMock(spec=ReservationSnapshot)

    stream = provider._stream_generic_with_settlement(
        response,
        "key-hash",
        500,
        "audio/speech",
        None,
        provider.provider_fee,
        reservation,
    )
    assert [chunk async for chunk in stream] == [b"first", b"second"]
    await stream.aclose()

    finalize.assert_awaited_once_with(
        "key-hash",
        500,
        "audio/speech",
        None,
        provider.provider_fee,
        reservation,
    )
    response.aclose.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_generic_stream_abort_settles_and_closes_once() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    finalize = AsyncMock()
    provider._finalize_generic_streaming_payment = finalize  # type: ignore[method-assign]
    response = _opaque_stream_response(b"first", b"second")
    reservation = MagicMock(spec=ReservationSnapshot)

    stream = provider._stream_generic_with_settlement(
        response,
        "key-hash",
        500,
        "audio/speech",
        None,
        provider.provider_fee,
        reservation,
    )
    assert await anext(stream) == b"first"
    await stream.aclose()
    await stream.aclose()

    finalize.assert_awaited_once_with(
        "key-hash",
        500,
        "audio/speech",
        None,
        provider.provider_fee,
        reservation,
    )
    response.aclose.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_aborted_generic_stream_still_records_its_settlement() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=MagicMock(spec=ApiKey))
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    adjust = AsyncMock(return_value={"input_tokens": 0, "output_tokens": 0})
    terminal_outcome = TerminalOutcomeContext(
        outcome_id="generic-aborted", model_identifier="test-model"
    )
    upstream_response = _opaque_stream_response(b"first", b"second")
    upstream_response.status_code = 200
    upstream_response.headers = {}

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.create_session", return_value=session_context),
    ):
        response = await provider._generic_streaming_response(
            upstream_response,
            "key-hash",
            500,
            "audio/speech",
            None,
            provider.provider_fee,
            MagicMock(spec=ReservationSnapshot),
            terminal_outcome,
        )
        stream = cast(AsyncGenerator[bytes, None], response.body_iterator)
        assert await anext(stream) == b"first"
        await stream.aclose()

    adjust.assert_awaited_once()
    assert adjust.await_args is not None
    assert adjust.await_args.kwargs["terminal_outcome"] is terminal_outcome


@pytest.mark.asyncio
async def test_streaming_response_closes_iterator_when_downstream_send_is_cancelled() -> (
    None
):
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    finalize = AsyncMock()
    provider._finalize_generic_streaming_payment = finalize  # type: ignore[method-assign]
    upstream_response = _opaque_stream_response(b"first", b"second")
    reservation = MagicMock(spec=ReservationSnapshot)
    upstream_response.status_code = 201
    upstream_response.headers = {"x-upstream": "preserved"}
    response = await provider._generic_streaming_response(
        upstream_response,
        "key-hash",
        500,
        "audio/speech",
        None,
        provider.provider_fee,
        reservation,
    )
    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, str]:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            raise asyncio.CancelledError

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": "/v1/audio/speech",
        "raw_path": b"/v1/audio/speech",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
        "scheme": "http",
    }

    with pytest.raises(asyncio.CancelledError):
        await response(scope, receive, send)  # type: ignore[arg-type]

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 201
    headers = cast(list[tuple[bytes, bytes]], sent[0]["headers"])
    assert (b"x-upstream", b"preserved") in headers
    finalize.assert_awaited_once_with(
        "key-hash",
        500,
        "audio/speech",
        None,
        provider.provider_fee,
        reservation,
        None,
    )
    upstream_response.aclose.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_generic_stream_settles_when_response_start_fails() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    finalize = AsyncMock()
    provider._finalize_generic_streaming_payment = finalize  # type: ignore[method-assign]
    upstream_response = _opaque_stream_response(b"never-read")
    upstream_response.status_code = 201
    upstream_response.headers = {"x-upstream": "preserved"}
    reservation = MagicMock(spec=ReservationSnapshot)
    response = await provider._generic_streaming_response(
        upstream_response,
        "key-hash",
        500,
        "audio/speech",
        None,
        provider.provider_fee,
        reservation,
    )

    async def receive() -> dict[str, str]:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        assert message["type"] == "http.response.start"
        raise RuntimeError("response start failed")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": "/v1/audio/speech",
        "raw_path": b"/v1/audio/speech",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
        "scheme": "http",
    }

    with pytest.raises(RuntimeError, match="response start failed"):
        await response(scope, receive, send)  # type: ignore[arg-type]

    finalize.assert_awaited_once_with(
        "key-hash",
        500,
        "audio/speech",
        None,
        provider.provider_fee,
        reservation,
        None,
    )
    upstream_response.aclose.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["chat", "responses", "messages"])
async def test_parsed_stream_finalizes_when_response_start_fails(api: str) -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    upstream_response = _opaque_stream_response(b"never-read")
    upstream_response.status_code = 200
    upstream_response.headers = {"content-type": "text/event-stream"}
    key = MagicMock(spec=ApiKey)
    key.hashed_key = f"{api}-start-failure"
    key.balance = 10_000
    snapshot = ReservationSnapshot(
        release_id=f"{api}-start-failure-release",
        key_hash=key.hashed_key,
        billing_key_hash=key.hashed_key,
        reserved_msats=500,
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    adjust = AsyncMock(return_value={"input_tokens": 0, "output_tokens": 0})

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.create_session", return_value=session_context),
    ):
        if api == "chat":
            response = await provider.handle_streaming_chat_completion(
                upstream_response, key, 500, reservation_snapshot=snapshot
            )
        elif api == "responses":
            response = await provider.handle_streaming_responses_completion(
                upstream_response, key, 500, reservation_snapshot=snapshot
            )
        else:
            response = await provider.handle_streaming_messages_completion(
                upstream_response, key, 500, reservation_snapshot=snapshot
            )

        async def receive() -> dict[str, str]:
            return {"type": "http.disconnect"}

        async def send(message: dict[str, object]) -> None:
            assert message["type"] == "http.response.start"
            raise RuntimeError("response start failed")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "method": "GET",
            "path": f"/v1/{api}",
            "raw_path": f"/v1/{api}".encode(),
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "scheme": "http",
        }
        with pytest.raises(RuntimeError, match="response start failed"):
            await response(scope, receive, send)  # type: ignore[arg-type]

    adjust.assert_awaited_once()
    upstream_response.aclose.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_streaming_release_is_terminal_before_error_propagates() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield b"data: [DONE]\n\n"

    upstream_response = MagicMock()
    upstream_response.status_code = 200
    upstream_response.headers = {"content-type": "text/event-stream"}
    upstream_response.aiter_bytes = aiter_bytes

    key = MagicMock(spec=ApiKey)
    key.hashed_key = "test-key-hash"
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.rollback = AsyncMock()
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    release = AsyncMock(return_value=True)
    reservation_snapshot = MagicMock()
    reservation_snapshot.reserved_msats = 500

    with (
        patch(
            "routstr.upstream.base.adjust_payment_for_tokens",
            AsyncMock(side_effect=SQLAlchemyError("database unavailable")),
        ),
        patch(
            "routstr.upstream.base.get_reservation_snapshot",
            AsyncMock(return_value=reservation_snapshot),
        ),
        patch("routstr.upstream.base.release_reservation", release),
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch("routstr.upstream.base.mark_terminal_outcome_unknown") as mark_unknown,
    ):
        response = await provider.handle_streaming_chat_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
        )

        with pytest.raises(SQLAlchemyError, match="database unavailable"):
            async for _ in response.body_iterator:
                pass

    session.rollback.assert_awaited_once()
    release.assert_awaited_once_with(reservation_snapshot, session, 500)
    mark_unknown.assert_called_once_with(None, "stream settlement failed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "release_outcome",
    [True, False, RuntimeError("release failed"), asyncio.CancelledError()],
)
async def test_responses_streaming_releases_and_raises_on_billing_failure(
    release_outcome: bool | BaseException,
) -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            b'data: {"type":"response.completed","response":{"model":"test",'
            b'"usage":{"input_tokens":1,"output_tokens":1}}}\n\n'
        )
        yield b"data: [DONE]\n\n"

    upstream_response = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
    )
    upstream_response.aiter_bytes = aiter_bytes
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "responses-key"
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.rollback = AsyncMock()
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    snapshot = ReservationSnapshot(
        release_id="responses-release",
        key_hash=key.hashed_key,
        billing_key_hash=key.hashed_key,
        reserved_msats=500,
    )
    release = (
        AsyncMock(side_effect=release_outcome)
        if isinstance(release_outcome, BaseException)
        else AsyncMock(return_value=release_outcome)
    )
    adjust = AsyncMock(side_effect=SQLAlchemyError("database unavailable"))

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.release_reservation", release),
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch("routstr.upstream.base.mark_terminal_outcome_unknown") as mark_unknown,
    ):
        response = await provider.handle_streaming_responses_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
            reservation_snapshot=snapshot,
        )
        emitted = bytearray()
        with pytest.raises(SQLAlchemyError, match="database unavailable"):
            async for chunk in response.body_iterator:
                if isinstance(chunk, str):
                    emitted.extend(chunk.encode())
                else:
                    emitted.extend(bytes(chunk))

    assert b'"total_msats": 0' not in emitted
    adjust.assert_awaited_once()
    session.rollback.assert_awaited_once()
    release.assert_awaited_once_with(snapshot, session, 500)
    mark_unknown.assert_called_once_with(None, "Responses stream settlement failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("finalization_fails", [False, True])
async def test_partial_remote_protocol_error_finalizes_and_closes_once(
    api: str,
    finalization_fails: bool,
) -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield b'data: {"model":"test","choices":[{"delta":{"content":"hi"}}]}\n\n'
        raise httpx.RemoteProtocolError("incomplete chunked read")

    upstream_response = MagicMock(
        status_code=200, headers={"content-type": "text/event-stream"}
    )
    upstream_response.aiter_bytes = aiter_bytes
    upstream_response.aclose = AsyncMock()
    key = MagicMock(spec=ApiKey)
    key.hashed_key = f"{api}-partial"
    key.balance = 10_000
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.rollback = AsyncMock()
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    adjust = (
        AsyncMock(side_effect=SQLAlchemyError("database unavailable"))
        if finalization_fails
        else AsyncMock(return_value={"input_tokens": 0, "output_tokens": 0})
    )
    snapshot = ReservationSnapshot(
        release_id=f"{api}-partial-release",
        key_hash=key.hashed_key,
        billing_key_hash=key.hashed_key,
        reserved_msats=500,
    )
    terminal_outcome = TerminalOutcomeContext(
        outcome_id=f"{api}-partial-outcome",
        model_identifier="test-model",
    )
    release = AsyncMock(return_value=True)

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.release_reservation", release),
        patch("routstr.upstream.base.create_session", return_value=session_context),
    ):
        if api == "chat":
            response = await provider.handle_streaming_chat_completion(
                response=upstream_response,
                key=key,
                max_cost_for_model=500,
                reservation_snapshot=snapshot,
                terminal_outcome=terminal_outcome,
            )
        else:
            response = await provider.handle_streaming_responses_completion(
                response=upstream_response,
                key=key,
                max_cost_for_model=500,
                reservation_snapshot=snapshot,
                terminal_outcome=terminal_outcome,
            )
        emitted = bytearray()
        async for chunk in response.body_iterator:
            emitted.extend(chunk.encode() if isinstance(chunk, str) else bytes(chunk))

    adjust.assert_awaited_once()
    assert adjust.await_args is not None
    assert adjust.await_args.kwargs["terminal_outcome"] is terminal_outcome
    if finalization_fails:
        session.rollback.assert_awaited_once()
        release.assert_awaited_once_with(snapshot, session, 500)
    else:
        release.assert_not_awaited()
    upstream_response.aclose.assert_awaited_once()
    assert b"[DONE]" not in emitted


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["chat", "responses", "messages"])
async def test_stream_closed_before_first_chunk_still_records_its_settlement(
    api: str,
) -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    upstream_response = MagicMock(
        status_code=200, headers={"content-type": "text/event-stream"}
    )
    upstream_response.aclose = AsyncMock()

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield b"data: {}\n\n"

    upstream_response.aiter_bytes = aiter_bytes
    key = MagicMock(spec=ApiKey)
    key.hashed_key = f"{api}-never-started"
    key.balance = 10_000
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    adjust = AsyncMock(return_value={"input_tokens": 0, "output_tokens": 0})
    snapshot = ReservationSnapshot(
        release_id=f"{api}-never-started-release",
        key_hash=key.hashed_key,
        billing_key_hash=key.hashed_key,
        reserved_msats=500,
    )
    terminal_outcome = TerminalOutcomeContext(
        outcome_id=f"{api}-never-started", model_identifier="test-model"
    )
    handler = getattr(provider, f"handle_streaming_{api}_completion")

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.create_session", return_value=session_context),
    ):
        response = await handler(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
            reservation_snapshot=snapshot,
            terminal_outcome=terminal_outcome,
        )
        # The client leaves before the first byte, so only the finalizer runs.
        await cast(AsyncGenerator[bytes, None], response.body_iterator).aclose()

    adjust.assert_awaited_once()
    assert adjust.await_args is not None
    assert adjust.await_args.kwargs["terminal_outcome"] is terminal_outcome
    upstream_response.aclose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["chat", "responses"])
async def test_partial_stream_closes_when_billing_db_is_down(
    api: str,
) -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield b'data: {"model":"test","choices":[]}\n\n'
        raise httpx.RemoteProtocolError("incomplete chunked read")

    upstream_response = MagicMock(
        status_code=200, headers={"content-type": "text/event-stream"}
    )
    upstream_response.aiter_bytes = aiter_bytes
    upstream_response.aclose = AsyncMock()
    key = MagicMock(spec=ApiKey)
    key.hashed_key = f"{api}-database-down"
    key.balance = 10_000
    snapshot = ReservationSnapshot(
        release_id=f"{api}-database-down-release",
        key_hash=key.hashed_key,
        billing_key_hash=key.hashed_key,
        reserved_msats=500,
    )
    unavailable_session = MagicMock()
    unavailable_session.__aenter__ = AsyncMock(
        side_effect=SQLAlchemyError("database unavailable")
    )
    unavailable_session.__aexit__ = AsyncMock(return_value=None)

    with patch(
        "routstr.upstream.base.create_session", return_value=unavailable_session
    ):
        if api == "chat":
            response = await provider.handle_streaming_chat_completion(
                response=upstream_response,
                key=key,
                max_cost_for_model=500,
                reservation_snapshot=snapshot,
            )
        else:
            response = await provider.handle_streaming_responses_completion(
                response=upstream_response,
                key=key,
                max_cost_for_model=500,
                reservation_snapshot=snapshot,
            )
        async for _ in response.body_iterator:
            pass

    upstream_response.aclose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending", ["stop", "read_error", "read_timeout", "close_after_cost"]
)
async def test_messages_streaming_bills_cumulative_usage_once(ending: str) -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":'
            b'{"model":"test","usage":{"input_tokens":4,"output_tokens":3,'
            b'"cache_creation_input_tokens":2839,"cache_read_input_tokens":0}}}\n\n'
        )
        yield (
            b'event: message_delta\ndata: {"type":"message_delta","delta":{},'
            b'"usage":{"input_tokens":6,"output_tokens":143,'
            b'"cache_creation_input_tokens":10661,"cache_read_input_tokens":2839,'
            b'"server_tool_use":{"web_search_requests":1}}}\n\n'
        )
        if ending == "read_timeout":
            raise httpx.ReadTimeout("upstream stalled after message_delta")
        if ending != "stop":
            raise httpx.ReadError("connection lost after message_delta")
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    upstream_response = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
    )
    upstream_response.aiter_bytes = aiter_bytes
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "messages-cumulative"
    key.balance = 10_000
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    usage: dict = {}

    async def adjust(
        fresh_key: object, data: dict, *args: object, **kwargs: object
    ) -> dict:
        usage.update(data["usage"])
        return {"total_msats": 0, "total_usd": 0.0}

    with (
        patch(
            "routstr.upstream.base.adjust_payment_for_tokens", wraps=adjust
        ) as settled,
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch.object(provider, "_release_failed_streaming_reservation") as release,
    ):
        response = await provider.handle_streaming_messages_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
        )
        body = cast(AsyncGenerator[bytes, None], response.body_iterator)
        chunks = []
        async for chunk in body:
            chunks.append(chunk)
            if ending == "close_after_cost" and chunk.startswith(b"event: cost\n"):
                await body.aclose()

    settled.assert_awaited_once()
    release.assert_not_awaited()
    errors = [chunk for chunk in chunks if chunk.startswith(b"event: error\n")]
    assert len(errors) == int(ending in ("read_error", "read_timeout"))
    if ending == "read_timeout":
        error = json.loads(errors[0].split(b"data: ", 1)[1])
        assert error["error"]["code"] == "UPSTREAM_TIMEOUT"
    assert usage["input_tokens"] == 6
    assert usage["output_tokens"] == 143
    assert usage["cache_creation_input_tokens"] == 10661
    assert usage["cache_read_input_tokens"] == 2839
    assert usage["server_tool_use"] == {"web_search_requests": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["message_start", "message_delta"])
async def test_messages_streaming_keeps_pricing_dimensions_from_either_event(
    event: str,
) -> None:
    """Fast mode and US inference bill at a multiple, so the stream must keep
    ``speed``/``inference_geo`` whichever usage event carries them."""
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    dims = '"speed":"fast","inference_geo":"us"'
    start_dims = f",{dims}" if event == "message_start" else ""
    delta_dims = f",{dims}" if event == "message_delta" else ""

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            'event: message_start\ndata: {"type":"message_start","message":'
            '{"model":"test","usage":{"input_tokens":4,"output_tokens":1'
            f"{start_dims}}}}}}}\n\n"
        ).encode()
        yield (
            'event: message_delta\ndata: {"type":"message_delta","delta":{},'
            f'"usage":{{"output_tokens":9{delta_dims}}}}}\n\n'
        ).encode()
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    upstream_response = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
    )
    upstream_response.aiter_bytes = aiter_bytes
    key = MagicMock(spec=ApiKey)
    key.hashed_key = f"messages-dims-{event}"
    key.balance = 10_000
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    usage: dict = {}

    async def adjust(
        fresh_key: object, data: dict, *args: object, **kwargs: object
    ) -> dict:
        usage.update(data["usage"])
        return {"total_msats": 0, "total_usd": 0.0}

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.create_session", return_value=session_context),
    ):
        response = await provider.handle_streaming_messages_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
        )
        async for _ in response.body_iterator:
            pass

    assert usage["speed"] == "fast"
    assert usage["inference_geo"] == "us"


@pytest.mark.asyncio
async def test_responses_streaming_duplicate_publishes_zero_settled_cost() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            b'data: {"type":"response.completed","response":{"model":"test",'
            b'"usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )
        yield b"data: [DONE]\n\n"

    upstream_response = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
    )
    upstream_response.aiter_bytes = aiter_bytes
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "responses-duplicate"
    key.balance = 10_000
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    cost_data = {
        "input_tokens": 2,
        "output_tokens": 1,
        "input_msats": 1_000,
        "output_msats": 500,
        "total_msats": 1_500,
        "charged_msats": 0,
        "total_usd": 0.0001,
    }

    with (
        patch(
            "routstr.upstream.base.adjust_payment_for_tokens",
            AsyncMock(return_value=cost_data),
        ),
        patch("routstr.upstream.base.create_session", return_value=session_context),
    ):
        response = await provider.handle_streaming_responses_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
        )
        chunks = [
            chunk if isinstance(chunk, str) else bytes(chunk).decode()
            async for chunk in response.body_iterator
        ]

    completed = next(
        json.loads(line[6:])
        for line in "".join(chunks).splitlines()
        if line.startswith("data: {")
    )
    nested_usage = completed["response"]["usage"]
    assert nested_usage["cost_sats"] == 0
    assert nested_usage["cost"]["total_msats"] == 0
    assert nested_usage["cost"]["charged_msats"] == 0
    assert nested_usage["cost"]["computed_msats"] == 1_500
    assert completed["cost"]["total_msats"] == 0
    assert completed["cost"]["computed_msats"] == 1_500


@pytest.mark.asyncio
@pytest.mark.parametrize("via_litellm", [False, True])
@pytest.mark.parametrize(
    "release_outcome",
    [True, False, RuntimeError("release failed"), asyncio.CancelledError()],
)
async def test_messages_streaming_releases_and_raises_on_billing_failure(
    via_litellm: bool,
    release_outcome: bool | BaseException,
) -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "messages-key"
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.rollback = AsyncMock()
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    snapshot = ReservationSnapshot(
        release_id=f"messages-{'litellm' if via_litellm else 'native'}",
        key_hash=key.hashed_key,
        billing_key_hash=key.hashed_key,
        reserved_msats=500,
    )
    release = (
        AsyncMock(side_effect=release_outcome)
        if isinstance(release_outcome, BaseException)
        else AsyncMock(return_value=release_outcome)
    )
    adjust = AsyncMock(side_effect=SQLAlchemyError("database unavailable"))

    async def native_chunks() -> AsyncGenerator[bytes, None]:
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":'
            b'{"model":"test","usage":{"input_tokens":1,"output_tokens":0}}}\n\n'
        )
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    async def litellm_chunks() -> AsyncGenerator[dict, None]:
        yield {
            "type": "message_start",
            "message": {
                "model": "test",
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        }
        yield {"type": "message_stop"}

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.release_reservation", release),
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch("routstr.upstream.base.mark_terminal_outcome_unknown") as mark_unknown,
    ):
        if via_litellm:
            response = provider._stream_litellm_messages(
                iterator=litellm_chunks(),
                key=key,
                max_cost_for_model=500,
                requested_model=None,
                reservation_snapshot=snapshot,
            )
        else:
            upstream_response = MagicMock(
                status_code=200,
                headers={"content-type": "text/event-stream"},
            )
            upstream_response.aiter_bytes = native_chunks
            response = await provider.handle_streaming_messages_completion(
                response=upstream_response,
                key=key,
                max_cost_for_model=500,
                reservation_snapshot=snapshot,
            )

        with pytest.raises(SQLAlchemyError, match="database unavailable"):
            async for _ in response.body_iterator:
                pass

    adjust.assert_awaited_once()
    session.rollback.assert_awaited_once()
    release.assert_awaited_once_with(snapshot, session, 500)
    expected = (
        "LiteLLM Messages stream settlement failed"
        if via_litellm
        else "Messages stream settlement failed"
    )
    assert (None, expected) in [call.args for call in mark_unknown.call_args_list]


@pytest.mark.asyncio
async def test_gemini_messages_finalizes_when_response_start_fails() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "gemini-start-failure"
    key.balance = 10_000
    snapshot = ReservationSnapshot(
        release_id="gemini-start-failure-release",
        key_hash=key.hashed_key,
        billing_key_hash=key.hashed_key,
        reserved_msats=500,
    )
    model = MagicMock(spec=Model)
    model.id = "gemini-test"
    model.forwarded_model_id = None
    upstream_stream = _CountingAsyncByteStream(
        b'data: {"choices":[{"delta":{"content":"unused"}}]}\n\n'
    )
    upstream_response = httpx.Response(
        200,
        request=httpx.Request("POST", "https://gemini.example/chat/completions"),
        stream=upstream_stream,
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    adjust = AsyncMock(return_value={"input_tokens": 0, "output_tokens": 0})
    post_and_stream = AsyncMock(return_value=upstream_response)

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch.object(
            gemini_messages,
            "_translate_anthropic_to_openai",
            return_value={"messages": []},
        ),
        patch.object(gemini_messages, "_post_and_stream", post_and_stream),
    ):
        (
            client_stream,
            iterator,
            requested_model,
        ) = await gemini_messages.dispatch_gemini_messages(
            request_body=json.dumps(
                {"model": model.id, "messages": [], "stream": True}
            ).encode(),
            model_obj=model,
            base_url="https://gemini.example",
            api_key="test-key",
            transform_model_name=lambda name: name,
        )
        assert client_stream is True
        assert requested_model == model.id
        response = provider._stream_litellm_messages(
            iterator=iterator,
            key=key,
            max_cost_for_model=500,
            requested_model=requested_model,
            reservation_snapshot=snapshot,
        )

        async def receive() -> dict[str, str]:
            return {"type": "http.disconnect"}

        async def send(message: dict[str, object]) -> None:
            assert message["type"] == "http.response.start"
            raise RuntimeError("response start failed")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "method": "GET",
            "path": "/v1/messages",
            "raw_path": b"/v1/messages",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "scheme": "http",
        }
        with pytest.raises(RuntimeError, match="response start failed"):
            await response(scope, receive, send)  # type: ignore[arg-type]

    post_and_stream.assert_awaited_once()
    adjust.assert_awaited_once()
    assert upstream_response.is_closed
    assert upstream_stream.close_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tail, failure, expected_terminal",
    [
        pytest.param(b"", None, "error", id="eof"),
        pytest.param(b"", httpx.ReadError, "error", id="read-error"),
        pytest.param(b"", httpx.RemoteProtocolError, "error", id="protocol-error"),
        pytest.param(b"", httpx.ReadTimeout, "error", id="read-timeout"),
        pytest.param(
            b'event: message_stop\ndata: {"type":', None, "error", id="partial-json"
        ),
        pytest.param(
            b'event: message_stop\ndata: {"type":"message_stop"}\n',
            None,
            "error",
            id="unterminated-stop",
        ),
        pytest.param(
            b'event: message_stop\r\ndata: {"type":"message_stop"}\r\n\r\n',
            httpx.ReadError,
            "message_stop",
            id="read-error-after-stop",
        ),
        pytest.param(
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            httpx.ReadTimeout,
            "message_stop",
            id="read-timeout-after-stop",
        ),
        pytest.param(
            b'data: {"type":"message_stop"}\n\n',
            None,
            "message_stop",
            id="data-only-stop",
        ),
        pytest.param(b"", asyncio.CancelledError, None, id="client-cancel"),
    ],
)
async def test_native_messages_stream_terminal_event(
    tail: bytes, failure: type[BaseException] | None, expected_terminal: str | None
) -> None:
    async def chunks() -> AsyncGenerator[bytes, None]:
        yield b'event: message_start\ndata: {"type":"message_start","message":'
        yield b'{"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
        yield b'event: content_block_delta\ndata: {"type":"content_block_delta",'
        yield b'"delta":{"type":"text_delta","text":"hello"}}\n\n'
        if tail:
            yield tail[: len(tail) // 2]
            yield tail[len(tail) // 2 :]
        if failure:
            raise failure("private upstream details")

    upstream = MagicMock(status_code=200, headers={"content-type": "text/event-stream"})
    upstream.aiter_bytes = chunks
    upstream.aclose = AsyncMock()
    provider = BaseUpstreamProvider("https://unused.example", "test-key")
    key = ApiKey(hashed_key="messages-interruption", balance=1000)
    session_context = MagicMock()
    session_context.__aenter__.return_value.get = AsyncMock(return_value=key)
    adjust = AsyncMock(return_value={"total_msats": 5, "total_usd": 0.0})
    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch("routstr.upstream.count_tokens._count_text_with_litellm", return_value=4),
    ):
        response = await provider.handle_streaming_messages_completion(
            upstream, key, 500
        )
        body = cast(AsyncGenerator[bytes, None], response.body_iterator)
        emitted = bytearray()
        with (
            pytest.raises(asyncio.CancelledError)
            if failure is asyncio.CancelledError
            else nullcontext()
        ):
            async for chunk in body:
                emitted.extend(chunk)

    adjust.assert_awaited_once()
    upstream.aclose.assert_awaited_once()
    assert b"private upstream details" not in emitted
    assert b"hello" in emitted
    if expected_terminal is None:
        assert b"event: error" not in emitted
        return

    frames = bytes(emitted).split(b"\n\n")
    assert frames.pop() == b""
    events = [json.loads(frame.split(b"data: ", 1)[1]) for frame in frames]
    assert [event.get("type") for event in events if "type" in event] == [
        "message_start",
        "content_block_delta",
        expected_terminal,
    ]
    assert emitted.count(b"event: cost\n") == 1
    if expected_terminal == "error":
        assert frames[-1].startswith(b"event: error\n")
        assert events[-1]["error"]["type"] == "api_error"
        assert events[-1]["error"]["code"] == (
            "UPSTREAM_TIMEOUT"
            if failure is httpx.ReadTimeout
            else "UPSTREAM_STREAM_INTERRUPTED"
        )
        assert events[-1]["error"]["message"]
        assert adjust.await_args is not None
        usage = adjust.await_args.args[1]["usage"]
        assert usage["input_tokens"] == 10
        assert usage["output_tokens"] == 4
        assert usage["estimated"] is True


async def _drain_native_messages_stream(
    chunks: list[bytes],
) -> tuple[bytes, AsyncMock]:
    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        for chunk in chunks:
            yield chunk

    upstream = MagicMock(status_code=200, headers={"content-type": "text/event-stream"})
    upstream.aiter_bytes = aiter_bytes
    upstream.aclose = AsyncMock()
    provider = BaseUpstreamProvider("https://unused.example", "test-key")
    key = ApiKey(hashed_key="messages-interruption", balance=1000)
    session_context = MagicMock()
    session_context.__aenter__.return_value.get = AsyncMock(return_value=key)
    adjust = AsyncMock(return_value={"total_msats": 5, "total_usd": 0.0})
    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch("routstr.upstream.count_tokens._count_text_with_litellm", return_value=4),
    ):
        response = await provider.handle_streaming_messages_completion(
            upstream, key, 500
        )
        emitted = b"".join([chunk async for chunk in response.body_iterator])
    return emitted, adjust


@pytest.mark.asyncio
async def test_native_messages_interruption_keeps_parseable_eof_tail() -> None:
    emitted, adjust = await _drain_native_messages_stream(
        [
            b'event: message_start\ndata: {"type":"message_start","message":'
            b'{"usage":{"input_tokens":10,"output_tokens":1}}}\n\n',
            b'data: {"type":"content_block_delta",'
            b'"delta":{"type":"text_delta","text":"tail"}}',
        ]
    )

    adjust.assert_awaited_once()
    frames = emitted.split(b"\n\n")
    assert frames.pop() == b""
    start, tail, cost, error = frames
    assert json.loads(tail.removeprefix(b"data: "))["delta"]["text"] == "tail"
    assert cost.startswith(b"event: cost\n")
    assert error.startswith(b"event: error\n")
    error_event = json.loads(error.split(b"data: ", 1)[1])
    assert error_event["error"]["code"] == "UPSTREAM_STREAM_INTERRUPTED"


@pytest.mark.asyncio
async def test_native_messages_interruption_keeps_1h_cache_write_breakdown() -> None:
    cache_creation = {
        "ephemeral_5m_input_tokens": 0,
        "ephemeral_1h_input_tokens": 2000,
    }
    message_start = {
        "type": "message_start",
        "message": {
            "usage": {
                "input_tokens": 10,
                "output_tokens": 1,
                "cache_creation_input_tokens": 2000,
                "cache_read_input_tokens": 0,
                "cache_creation": cache_creation,
            }
        },
    }
    emitted, adjust = await _drain_native_messages_stream(
        [
            f"event: message_start\ndata: {json.dumps(message_start)}\n\n".encode(),
            b'event: content_block_delta\ndata: {"type":"content_block_delta",'
            b'"delta":{"type":"text_delta","text":"hello"}}\n\n',
        ]
    )

    assert emitted.count(b"event: error\n") == 1
    adjust.assert_awaited_once()
    assert adjust.await_args is not None
    usage = adjust.await_args.args[1]["usage"]
    assert usage["cache_creation_input_tokens"] == 2000
    assert usage["cache_creation"] == cache_creation
    assert usage["estimated"] is True


@pytest.mark.asyncio
async def test_native_messages_error_event_still_records_its_settlement() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "messages-split-error"
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    adjust = AsyncMock(return_value={"input_tokens": 0, "output_tokens": 0})
    terminal_outcome = TerminalOutcomeContext(
        outcome_id="messages-split-error",
        model_identifier="test-model",
    )

    async def native_chunks() -> AsyncGenerator[bytes, None]:
        yield b'event: error\ndata: {"type":"error",'
        yield b'"error":{"message":"failed"}}\n\n'

    upstream_response = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
    )
    upstream_response.aiter_bytes = native_chunks
    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.create_session", return_value=session_context),
    ):
        response = await provider.handle_streaming_messages_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
            reservation_snapshot=ReservationSnapshot(
                release_id="messages-split-error-release",
                key_hash=key.hashed_key,
                billing_key_hash=key.hashed_key,
                reserved_msats=500,
            ),
            terminal_outcome=terminal_outcome,
        )
        chunks = [chunk async for chunk in response.body_iterator]

    assert (
        sum(
            isinstance(chunk, bytes) and chunk.startswith(b"event: error\n")
            for chunk in chunks
        )
        == 1
    )
    adjust.assert_awaited_once()
    assert adjust.await_args is not None
    assert adjust.await_args.kwargs["terminal_outcome"] is terminal_outcome


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "split_frames,start_usage,delta_usage,charged,tokens,sources",
    [
        (
            False,
            {"input_tokens": 10, "output_tokens": 0},
            {"output_tokens": 5},
            15,
            (10, 5),
            ("reported", "reported"),
        ),
        (
            True,
            {"input_tokens": 10, "output_tokens": 0},
            {"output_tokens": 5},
            15,
            (10, 5),
            ("reported", "reported"),
        ),
        (False, {}, {}, 0, (0, 0), ("missing", "missing")),
        (True, {}, {}, 0, (0, 0), ("missing", "missing")),
        (True, {}, {"output_tokens": 5}, 5, (0, 5), ("missing", "reported")),
    ],
)
async def test_native_messages_stats_ignore_network_chunk_boundaries(
    split_frames: bool,
    start_usage: dict[str, int],
    delta_usage: dict[str, int],
    charged: int,
    tokens: tuple[int, int],
    sources: tuple[str, str],
) -> None:
    engine = await _engine()

    @asynccontextmanager
    async def sessions() -> AsyncGenerator[AsyncSession, None]:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session

    frames = [
        f'event: message_start\ndata: {{"type":"message_start","message":{{"model":"test-model","usage":{json.dumps(start_usage)}}}}}\n\n'.encode(),
        f'event: message_delta\ndata: {{"type":"message_delta","delta":{{"stop_reason":"end_turn"}},"usage":{json.dumps(delta_usage)}}}\n\n'.encode(),
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]

    async def chunks() -> AsyncGenerator[bytes, None]:
        for frame in frames:
            if split_frames:
                boundary = frame.index(b"data: ") + 17
                yield frame[:boundary]
                yield frame[boundary:]
            else:
                yield frame

    upstream_response = MagicMock(
        status_code=200, headers={"content-type": "text/event-stream"}
    )
    upstream_response.aiter_bytes = chunks
    writer = MagicMock()
    provider = BaseUpstreamProvider("https://unused.example", "test-key")
    try:
        async with sessions() as session:
            key = ApiKey(hashed_key="messages-stats", balance=1_000)
            session.add(key)
            await session.commit()
            await pay_for_request(key, 100, session)
            reservation = await get_reservation_snapshot(key, session)

        with (
            patch("routstr.upstream.base.create_session", sessions),
            patch(
                "routstr.upstream.base.adjust_payment_for_tokens",
                auth_module.adjust_payment_for_tokens,
            ),
            patch("routstr.core.terminal_outcomes.terminal_outcome_writer", writer),
            patch(
                "routstr.payment.cost_calculation._get_pricing_rates",
                return_value=(1_000.0, 1_000.0, 1_000.0, 1_000.0, "configured"),
            ),
            patch(
                "routstr.payment.cost_calculation.sats_usd_price", return_value=0.0005
            ),
            patch("routstr.auth.ROUTSTR_FEE_PERCENT", 0),
            patch("routstr.upstream.count_tokens._count_with_litellm", return_value=3),
            patch(
                "routstr.upstream.count_tokens._count_text_with_litellm", return_value=0
            ),
        ):
            response = await provider.handle_streaming_messages_completion(
                upstream_response,
                key,
                100,
                reservation_snapshot=reservation,
                terminal_outcome=TerminalOutcomeContext(
                    "messages-request", "test-model"
                ),
            )
            async for _ in response.body_iterator:
                pass

        # The stream guard hands billing whole SSE events, so neither billing
        # nor stats depend on where the network split them.
        async with sessions() as session:
            stored_key = await session.get(ApiKey, key.hashed_key)
            assert stored_key is not None
            assert stored_key.balance == 1_000 - charged
            assert stored_key.reserved_balance == 0
        writer.submit.assert_called_once()
        outcome = writer.submit.call_args.args[0]
        assert outcome.revenue_msats == charged
        assert (outcome.input_tokens, outcome.output_tokens) == tokens
        assert (outcome.input_source, outcome.output_source) == sources
        writer.declare_loss.assert_not_called()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_native_messages_hang_up_does_not_report_start_output() -> None:
    engine = await _engine()

    @asynccontextmanager
    async def sessions() -> AsyncGenerator[AsyncSession, None]:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session

    async def chunks() -> AsyncGenerator[bytes, None]:
        # message_start carries a placeholder output count; the real one only
        # arrives in message_delta, which this client never waits for.
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":'
            b'{"model":"test-model","usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
        )
        yield (
            b'event: message_delta\ndata: {"type":"message_delta","delta":'
            b'{"stop_reason":"end_turn"},"usage":{"output_tokens":5}}\n\n'
        )

    upstream_response = MagicMock(
        status_code=200, headers={"content-type": "text/event-stream"}
    )
    upstream_response.aiter_bytes = chunks
    upstream_response.aclose = AsyncMock()
    writer = MagicMock()
    provider = BaseUpstreamProvider("https://unused.example", "test-key")
    try:
        async with sessions() as session:
            key = ApiKey(hashed_key="messages-hang-up", balance=1_000)
            session.add(key)
            await session.commit()
            await pay_for_request(key, 100, session)
            reservation = await get_reservation_snapshot(key, session)

        with (
            patch("routstr.upstream.base.create_session", sessions),
            patch(
                "routstr.upstream.base.adjust_payment_for_tokens",
                auth_module.adjust_payment_for_tokens,
            ),
            patch("routstr.core.terminal_outcomes.terminal_outcome_writer", writer),
            patch(
                "routstr.payment.cost_calculation._get_pricing_rates",
                return_value=(1_000.0, 1_000.0, 1_000.0, 1_000.0, "configured"),
            ),
            patch(
                "routstr.payment.cost_calculation.sats_usd_price", return_value=0.0005
            ),
            patch("routstr.auth.ROUTSTR_FEE_PERCENT", 0),
            patch("routstr.upstream.count_tokens._count_with_litellm", return_value=3),
            patch(
                "routstr.upstream.count_tokens._count_text_with_litellm", return_value=0
            ),
        ):
            response = await provider.handle_streaming_messages_completion(
                upstream_response,
                key,
                100,
                reservation_snapshot=reservation,
                terminal_outcome=TerminalOutcomeContext(
                    "messages-hang-up", "test-model"
                ),
            )
            body = cast(AsyncGenerator[bytes, None], response.body_iterator)
            await anext(body)
            await body.aclose()

        writer.submit.assert_called_once()
        outcome = writer.submit.call_args.args[0]
        assert (outcome.input_tokens, outcome.input_source) == (10, "reported")
        assert outcome.output_source == "estimated"
    finally:
        await engine.dispose()


def test_stream_cut_inside_a_character_does_not_raise() -> None:
    state = TerminalOutcomeState()
    tail = 'data: {"delta":{"text":"日本'.encode()[:-1]

    assert observe_terminal_sse_bytes(state, bytearray(), tail, final=True) == b""


def test_deeply_nested_event_does_not_raise() -> None:
    state = TerminalOutcomeState()
    event = b"data: " + b"[" * 200_000 + b"]" * 200_000 + b"\n\n"

    assert observe_terminal_sse_bytes(state, bytearray(), event, final=True) == b""
    assert state.usage is None


def test_routstr_upstream_cost_event_is_not_provider_usage() -> None:
    state = TerminalOutcomeState()
    stream = (
        b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
        b'{"input_tokens":100,"cache_read_input_tokens":1000,"output_tokens":1}}}\n\n'
        b'event: message_delta\ndata: {"type":"message_delta",'
        b'"delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":50}}\n\n'
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        # A Routstr upstream ends with its own cost summary, cache folded into input.
        b'event: cost\ndata: {"model":"m","usage":{"input_tokens":1100,'
        b'"cache_read_input_tokens":1000,"output_tokens":50}}\n\n'
    )

    assert observe_terminal_sse_bytes(state, bytearray(), stream, final=True) == b""
    assert state.usage == {
        "input_tokens": 100,
        "cache_read_input_tokens": 1000,
        "output_tokens": 50,
    }


@pytest.mark.asyncio
async def test_cross_key_reservation_snapshot_is_rejected_without_mutation() -> None:
    engine = await _engine()
    first = ApiKey(hashed_key="first", balance=1_000)
    second = ApiKey(hashed_key="second", balance=1_000)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(first)
        session.add(second)
        await session.commit()
        await pay_for_request(first, 500, session)
        snapshot = await get_reservation_snapshot(first, session)

        with pytest.raises(RuntimeError, match="does not belong"):
            await adjust_payment_for_tokens(
                second,
                {"model": "test", "usage": None},
                session,
                500,
                reservation_snapshot=snapshot,
            )

        await session.refresh(first)
        await session.refresh(second)
        assert first.reserved_balance == 500
        assert second.reserved_balance == 0

    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reported_output", [50, 0])
@pytest.mark.parametrize("api", ["chat", "responses"])
async def test_completed_stream_keeps_reported_usage_after_transport_error(
    api: str, reported_output: int
) -> None:
    engine = await _engine()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        key = ApiKey(hashed_key=f"{api}-reported-then-cut", balance=10_000)
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500, session)
        snapshot = await get_reservation_snapshot(key, session)

    events = (
        [
            b'data: {"model":"m","choices":[{"delta":{"content":"hi"},'
            b'"finish_reason":"stop"}],"usage":{"prompt_tokens":100,'
            b'"completion_tokens":%d}}\n\n' % reported_output
        ]
        if api == "chat"
        else [
            b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n',
            b'data: {"type":"response.completed","response":{"status":"completed",'
            b'"usage":{"input_tokens":100,"output_tokens":%d}}}\n\n' % reported_output,
        ]
    )

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        for event in events:
            yield event
        raise httpx.RemoteProtocolError("incomplete chunked read")

    upstream_response = MagicMock(
        status_code=200, headers={"content-type": "text/event-stream"}
    )
    upstream_response.aiter_bytes = aiter_bytes
    upstream_response.aclose = AsyncMock()
    model = Model(
        id="test-model",
        name="test-model",
        created=0,
        description="",
        context_length=8_192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="unknown",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=0.01, completion=0.02),
        sats_pricing=Pricing(prompt=0.01, completion=0.02),
    )
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key", provider_fee=1.0
    )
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
            patch("routstr.upstream.count_tokens._count_with_litellm", return_value=3),
            patch(
                "routstr.upstream.count_tokens._count_text_with_litellm",
                return_value=2,
            ),
            patch(
                "routstr.payment.cost_calculation.sats_usd_price",
                return_value=5.0e-5,
            ),
        ):
            handler = getattr(provider, f"handle_streaming_{api}_completion")
            response = await handler(
                response=upstream_response,
                key=key,
                max_cost_for_model=500,
                model_obj=model,
                reservation_snapshot=snapshot,
                request_body=json.dumps({"model": model.id, "messages": []}).encode(),
                terminal_outcome=TerminalOutcomeContext(f"{api}-outcome", model.id),
            )
            async for _ in response.body_iterator:
                pass
    finally:
        await auth_module._stop_reservation_heartbeat(snapshot.release_id)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        charged = await session.get(ApiKey, key.hashed_key)
    # Billing keeps its fallback estimate: 3 input x 10 + 2 output x 20 msats.
    assert charged is not None and charged.total_spent == 70
    record_outcome.assert_called_once()
    context = record_outcome.call_args.args[0]
    counted = normalize_usage(record_outcome.call_args.kwargs["usage"])
    assert counted is not None
    assert (counted.input_tokens, counted.output_tokens) == (100, reported_output)
    assert (context.input_source, context.output_source) == ("reported", "reported")
    await engine.dispose()


@pytest.mark.asyncio
async def test_client_disconnect_midstream_estimates_usage_and_stops_heartbeat() -> (
    None
):
    """A client abort releases the hold after charging only estimated usage.

    Starlette closes the response generator (``aclose``) on disconnect. The
    finalizer still has the request and streamed deltas, so it can estimate
    usage without converting the reservation ceiling into the charge.
    """
    engine = await _engine()
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key", provider_fee=1.0
    )

    async with AsyncSession(engine, expire_on_commit=False) as session:
        key = ApiKey(hashed_key="disconnect-key", balance=1_000)
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500, session)
        snapshot = await get_reservation_snapshot(key, session)

    assert snapshot.release_id in auth_module._reservation_heartbeats

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        # A live stream that never sends a usage chunk or [DONE]; the client
        # disconnects after the first delta.
        yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        yield b'data: {"choices":[{"delta":{"content":" there"}}]}\n\n'

    upstream_response = MagicMock(
        status_code=200, headers={"content-type": "text/event-stream"}
    )
    upstream_response.aiter_bytes = aiter_bytes

    model = Model(
        id="test-model",
        name="test-model",
        created=0,
        description="",
        context_length=8_192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="unknown",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=0.01, completion=0.02),
        sats_pricing=Pricing(prompt=0.01, completion=0.02),
    )
    request_body = json.dumps(
        {"model": model.id, "messages": [{"role": "user", "content": "hi"}]}
    ).encode()

    terminal_outcome = TerminalOutcomeContext(
        outcome_id="disconnect-outcome",
        model_identifier=model.id,
    )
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
            patch("routstr.upstream.count_tokens._count_with_litellm", return_value=3),
            patch(
                "routstr.upstream.count_tokens._count_text_with_litellm",
                return_value=2,
            ),
            patch(
                "routstr.payment.cost_calculation.sats_usd_price",
                return_value=5.0e-5,
            ),
        ):
            response = await provider.handle_streaming_chat_completion(
                response=upstream_response,
                key=key,
                max_cost_for_model=500,
                model_obj=model,
                reservation_snapshot=snapshot,
                request_body=request_body,
                terminal_outcome=terminal_outcome,
            )
            iterator = cast(AsyncGenerator[bytes, None], response.body_iterator)
            await iterator.__anext__()  # first chunk reaches the client
            await iterator.aclose()  # client aborts the socket here
    finally:
        await auth_module._stop_reservation_heartbeat(snapshot.release_id)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        final_key = await session.get(ApiKey, "disconnect-key")
        record = await session.get(ReservationRelease, snapshot.release_id)

    assert final_key is not None
    # The reservation reached a single terminal outcome; funds are not locked.
    assert record is not None and record.status in {"charged", "released"}
    assert final_key.reserved_balance == 0
    # 3 input tokens × 10 msats + 2 output tokens × 20 msats = 70 msats.
    assert final_key.total_spent == 70
    assert final_key.balance == 930
    record_outcome.assert_called_once()
    recorded_context = record_outcome.call_args.args[0]
    assert recorded_context.outcome_id == terminal_outcome.outcome_id
    assert recorded_context.model_identifier == terminal_outcome.model_identifier
    assert recorded_context.input_source == "estimated"
    assert recorded_context.output_source == "estimated"
    assert recorded_context.cache_read_source == "missing"
    assert recorded_context.cache_creation_source == "missing"
    assert record_outcome.call_args.kwargs["revenue_msats"] == 70
    # The heartbeat is gone — no forever-renewing task on an abandoned request.
    assert snapshot.release_id not in auth_module._reservation_heartbeats
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_usage", "expected_spent"),
    [
        # 3*3 + 500*3.75 + 99497*0.3 + 2*15 = 31763.1, not 100000*3 + 2*15.
        (
            b'{"input_tokens":3,"cache_creation_input_tokens":500,'
            b'"cache_read_input_tokens":99497,"output_tokens":1}',
            31_764,
        ),
        # litellm-adapted streams open with zeroed usage: keep the estimate.
        (
            b'{"input_tokens":0,"cache_creation_input_tokens":0,'
            b'"cache_read_input_tokens":0,"output_tokens":0}',
            300_030,
        ),
    ],
    ids=["anthropic", "zeroed"],
)
async def test_messages_client_disconnect_bills_prompt_usage_from_message_start(
    start_usage: bytes, expected_spent: int
) -> None:
    """A client abort bills the prompt usage message_start already reported.

    Anthropic sends uncached input, cache writes and cache reads before any
    text. Pricing the whole prompt as plain input would charge cache reads at
    the full input rate.
    """
    engine = await _engine()
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key", provider_fee=1.0
    )

    async with AsyncSession(engine, expire_on_commit=False) as session:
        key = ApiKey(hashed_key="messages-disconnect-key", balance=1_000_000)
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500_000, session)
        snapshot = await get_reservation_snapshot(key, session)

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            b'data: {"type":"message_start","message":{"model":"claude-test",'
            b'"usage":' + start_usage + b"}}\n\n"
        )
        yield (
            b'data: {"type":"content_block_delta","index":0,'
            b'"delta":{"type":"text_delta","text":"Sure"}}\n\n'
        )
        yield b'data: {"type":"message_stop"}\n\n'

    upstream_response = MagicMock(
        status_code=200, headers={"content-type": "text/event-stream"}
    )
    upstream_response.aiter_bytes = aiter_bytes
    pricing = Pricing(
        prompt=0.003,
        completion=0.015,
        input_cache_read=0.0003,
        input_cache_write=0.00375,
    )
    model = Model(
        id="claude-test",
        name="claude-test",
        created=0,
        description="",
        context_length=200_000,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="claude",
            instruct_type=None,
        ),
        pricing=pricing,
        sats_pricing=pricing,
    )
    request_body = json.dumps(
        {"model": model.id, "messages": [{"role": "user", "content": "x"}]}
    ).encode()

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
            patch(
                "routstr.upstream.count_tokens._count_with_litellm",
                return_value=100_000,
            ),
            patch(
                "routstr.upstream.count_tokens._count_text_with_litellm",
                return_value=2,
            ),
            patch(
                "routstr.payment.cost_calculation.sats_usd_price",
                return_value=5.0e-5,
            ),
        ):
            response = await provider.handle_streaming_messages_completion(
                response=upstream_response,
                key=key,
                max_cost_for_model=500_000,
                model_obj=model,
                reservation_snapshot=snapshot,
                request_body=request_body,
            )
            iterator = cast(AsyncGenerator[bytes, None], response.body_iterator)
            await iterator.__anext__()
            await iterator.__anext__()
            await iterator.aclose()
    finally:
        await auth_module._stop_reservation_heartbeat(snapshot.release_id)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        final_key = await session.get(ApiKey, "messages-disconnect-key")

    assert final_key is not None
    assert final_key.reserved_balance == 0
    assert final_key.total_spent == expected_spent
    await engine.dispose()


@pytest.mark.asyncio
async def test_messages_streaming_bills_upstream_routstr_node_charge() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":'
            b'{"model":"test","usage":{"input_tokens":4,"output_tokens":3}}}\n\n'
        )
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        yield (
            b'event: cost\ndata: {"model":"test","usage":{"input_tokens":13506,'
            b'"output_tokens":143,"cost":{"total_msats":2460,"total_usd":0.000123}}}\n\n'
        )

    upstream_response = MagicMock(
        status_code=200,
        headers={"content-type": "text/event-stream"},
    )
    upstream_response.aiter_bytes = aiter_bytes
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "messages-routstr-upstream"
    key.balance = 10_000
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    usage: dict = {}

    async def adjust(
        fresh_key: object, data: dict, *args: object, **kwargs: object
    ) -> dict:
        usage.update(data["usage"])
        return {"total_msats": 0, "total_usd": 0.0}

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch("routstr.upstream.base.create_session", return_value=session_context),
    ):
        response = await provider.handle_streaming_messages_completion(
            response=upstream_response,
            key=key,
            max_cost_for_model=500,
        )
        async for _ in response.body_iterator:
            pass

    assert usage["cost"] == pytest.approx(0.000123)


@pytest.mark.asyncio
@pytest.mark.parametrize("input_tokens", [None, 0, 400])
async def test_responses_failed_finalizer_keeps_usage_if_settlement_is_cancelled(
    input_tokens: int | None,
) -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    failed: dict = {"id": "resp-failed", "status": "failed", "output": []}
    if input_tokens is not None:
        failed["usage"] = {
            "input_tokens": input_tokens,
            "output_tokens": 0,
            "total_tokens": input_tokens,
        }

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            b"data: "
            + json.dumps({"type": "response.failed", "response": failed}).encode()
            + b"\n\n"
        )
        pytest.fail("Failure settlement must not wait for another upstream read")

    upstream = MagicMock(status_code=200, headers={"content-type": "text/event-stream"})
    upstream.aiter_bytes = aiter_bytes
    upstream.aclose = AsyncMock()
    key = MagicMock(spec=ApiKey)
    key.hashed_key = "failed-cancelled"
    key.balance = 10_000
    session = MagicMock()
    # Cancel the first settlement before it starts. Persistent cleanup must
    # still have the captured terminal, not only an empty text estimator.
    session.get = AsyncMock(side_effect=[asyncio.CancelledError(), key])
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    adjust = AsyncMock(return_value={"input_tokens": input_tokens or 0})

    with (
        patch("routstr.upstream.base.create_session", return_value=session_context),
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
    ):
        response = await provider.handle_streaming_responses_completion(
            upstream, key, 500, request_body=b'{"input":"hi"}'
        )
        with pytest.raises(asyncio.CancelledError):
            async for _ in response.body_iterator:
                pytest.fail("Cancelled settlement cannot emit a terminal event")

    adjust.assert_awaited_once()
    assert adjust.await_args is not None
    billing_data = adjust.await_args.args[1]
    if input_tokens is None:
        assert billing_data["usage"] is None
    else:
        assert billing_data["usage"]["input_tokens"] == input_tokens
        assert billing_data["usage"]["output_tokens"] == 0
    upstream.aclose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reported_by", ["stream", "request"])
async def test_messages_disconnect_before_usage_bills_fast_mode(
    reported_by: str,
) -> None:
    """A fast-mode stream cut before ``message_delta`` bills its estimate at
    the 2x floor the hold was scaled by, not at the base rate."""
    engine = await _engine()
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key", provider_fee=1.0
    )
    hashed_key = f"messages-fast-disconnect-{reported_by}"

    async with AsyncSession(engine, expire_on_commit=False) as session:
        key = ApiKey(hashed_key=hashed_key, balance=1_000)
        session.add(key)
        await session.commit()
        await pay_for_request(key, 500, session)
        snapshot = await get_reservation_snapshot(key, session)

    start_usage = '"input_tokens":3,"output_tokens":1'
    if reported_by == "stream":
        start_usage += ',"speed":"fast"'

    async def aiter_bytes() -> AsyncGenerator[bytes, None]:
        yield (
            'event: message_start\ndata: {"type":"message_start","message":'
            f'{{"model":"test-model","usage":{{{start_usage}}}}}}}\n\n'
        ).encode()
        yield (
            b'event: content_block_delta\ndata: {"type":"content_block_delta",'
            b'"index":0,"delta":{"type":"text_delta","text":"hi there"}}\n\n'
        )
        yield b'event: ping\ndata: {"type":"ping"}\n\n'

    upstream_response = MagicMock(
        status_code=200, headers={"content-type": "text/event-stream"}
    )
    upstream_response.aiter_bytes = aiter_bytes
    upstream_response.aclose = AsyncMock()

    model = Model(
        id="test-model",
        name="test-model",
        created=0,
        description="",
        context_length=8_192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="unknown",
            instruct_type=None,
        ),
        pricing=Pricing(prompt=0.01, completion=0.02),
        sats_pricing=Pricing(prompt=0.01, completion=0.02),
    )
    body: dict = {
        "model": model.id,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "hi"}],
    }
    if reported_by == "request":
        body["speed"] = "fast"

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
            patch("routstr.upstream.count_tokens._count_with_litellm", return_value=3),
            patch(
                "routstr.upstream.count_tokens._count_text_with_litellm",
                return_value=2,
            ),
            patch(
                "routstr.payment.cost_calculation.sats_usd_price",
                return_value=5.0e-5,
            ),
        ):
            response = await provider.handle_streaming_messages_completion(
                response=upstream_response,
                key=key,
                max_cost_for_model=500,
                model_obj=model,
                reservation_snapshot=snapshot,
                request_body=json.dumps(body).encode(),
            )
            iterator = cast(AsyncGenerator[bytes, None], response.body_iterator)
            await iterator.__anext__()  # message_start
            await iterator.__anext__()  # first text delta
            await iterator.aclose()  # client aborts before message_delta
    finally:
        await auth_module._stop_reservation_heartbeat(snapshot.release_id)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        final_key = await session.get(ApiKey, hashed_key)

    assert final_key is not None
    assert final_key.reserved_balance == 0
    # (3 input × 10 + 2 output × 20 msats) × 2 for fast mode.
    assert final_key.total_spent == 140
    await engine.dispose()


@pytest.mark.asyncio
async def test_messages_without_usage_bills_requested_fast_mode() -> None:
    provider = BaseUpstreamProvider(
        base_url="https://api.example.com", api_key="test-key"
    )
    upstream_response = MagicMock(status_code=200, headers={})
    upstream_response.aread = AsyncMock(
        return_value=json.dumps(
            {"model": "test", "content": [{"type": "text", "text": "hi"}]}
        ).encode()
    )
    usage: dict = {}

    async def adjust(
        fresh_key: object, data: dict, *args: object, **kwargs: object
    ) -> dict:
        usage.update(data["usage"])
        return {"total_msats": 0, "total_usd": 0.0}

    with (
        patch("routstr.upstream.base.adjust_payment_for_tokens", adjust),
        patch.object(provider, "inject_cost_metadata"),
    ):
        await provider.handle_non_streaming_messages_completion(
            response=upstream_response,
            key=MagicMock(spec=ApiKey),
            session=MagicMock(),
            deducted_max_cost=500,
            request_body=json.dumps(
                {"model": "test", "messages": [], "speed": "fast"}
            ).encode(),
        )

    assert usage["estimated"] is True
    assert usage["speed"] == "fast"
