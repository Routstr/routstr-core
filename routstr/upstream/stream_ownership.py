from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from typing import Any, Self, cast

import httpx
import openai
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from ..core import get_logger
from ..core.exceptions import UpstreamError
from ..core.lifecycle import AnswerCut
from ..core.settings import settings

logger = get_logger(__name__)


async def aclose_if_needed(resource: object | None) -> None:
    if resource is None:
        return
    close = getattr(resource, "aclose", None)
    if close is None:
        return
    result = close()
    if inspect.isawaitable(result):
        await result


async def shielded_aclose(resource: object | None) -> None:
    await asyncio.shield(aclose_if_needed(resource))


class ResponseHandoff:
    """Close a response unless ownership is transferred to a stream."""

    def __init__(self) -> None:
        self._response: object | None = None

    def acquire(self, response: object) -> None:
        self._response = response

    def handoff(self) -> None:
        self._response = None

    async def close(self, *, suppress_errors: bool = False) -> None:
        response = self._response
        self._response = None
        if response is None:
            return
        try:
            await shielded_aclose(response)
        except BaseException:
            if not suppress_errors:
                raise
            logger.exception("Failed to close upstream response before handoff")


async def finalize_and_close_stream(
    finalize: Callable[[], Awaitable[None]] | None,
    response: object | None,
) -> None:
    """Settle billing, then return the response connection to its pool."""
    try:
        if finalize is not None:
            await finalize()
    finally:
        await aclose_if_needed(response)


_stream_finalizers: set[PersistentStreamFinalizer] = set()


async def drain_stream_finalizers() -> bool:
    """Drain detached settlement before the collector can record a clean stop.

    Finalizers register at construction, not task creation: a disconnected
    request may not have started its shielded cleanup task yet.
    """
    deadline = (
        asyncio.get_running_loop().time() + settings.request_cleanup_timeout_seconds
    )
    successful = True
    while _stream_finalizers:
        tasks = {
            asyncio.create_task(finalizer.run())
            for finalizer in _stream_finalizers.copy()
        }
        done, pending = await asyncio.wait(
            tasks, timeout=max(0, deadline - asyncio.get_running_loop().time())
        )
        for task in done:
            if task.cancelled() or task.exception() is not None:
                successful = False
        if pending:
            # run() shields settlement. Do not wait for cancellation-suppressing
            # billing code: leave the collector's run unclean instead.
            for task in pending:
                task.cancel()
            return False
    return successful


class PersistentStreamFinalizer:
    """Run one stream finalizer to completion across cancellation boundaries."""

    def __init__(self, finalize: Callable[[], Awaitable[None]]) -> None:
        self._finalize = finalize
        self._task: asyncio.Future[None] | None = None
        self._lock = asyncio.Lock()
        _stream_finalizers.add(self)

    async def _bounded_finalize(self) -> None:
        try:
            async with asyncio.timeout(settings.request_cleanup_timeout_seconds):
                await self._finalize()
        except BaseException:
            # An abandoned finalizer can otherwise leave a drained collector
            # falsely claiming complete coverage. Import lazily to avoid the
            # upstream/payment import cycle.
            from ..core.terminal_outcomes import terminal_outcome_writer

            terminal_outcome_writer.declare_loss("stream settlement finalizer failed")
            raise
        finally:
            _stream_finalizers.discard(self)

    async def run(self) -> None:
        async with self._lock:
            if self._task is None:
                self._task = asyncio.ensure_future(self._bounded_finalize())
            task = self._task
        await asyncio.shield(task)


class FinalizingAsyncIterator:
    """Tie iterator shutdown to a finalizer created before streaming starts."""

    def __init__(
        self,
        iterator: AsyncIterator[bytes],
        finalizer: PersistentStreamFinalizer,
    ) -> None:
        self._iterator = iterator
        self._finalizer = finalizer

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._iterator.__anext__()
        except BaseException:
            await self._finalizer.run()
            raise

    async def aclose(self) -> None:
        try:
            await aclose_if_needed(self._iterator)
        finally:
            await self._finalizer.run()


# LiteLLM's errors derive from the OpenAI ones; unreadable data fails to decode.
_PROVIDER_FAULTS = (
    httpx.RequestError,
    openai.OpenAIError,
    UpstreamError,
    json.JSONDecodeError,
)


async def _cut_or_whole(
    body: AsyncIterable[Any], ended: Callable[[], bool] | None, cut_event: bytes
) -> AsyncIterator[Any]:
    """Pass an answer on, and end it the way the provider ended it."""
    try:
        async for chunk in body:
            yield chunk
    except Exception as error:
        if ended is None or not ended():
            if cut_event:
                yield cut_event
            raise AnswerCut(
                "The answer stream failed",
                node_fault=not isinstance(error, _PROVIDER_FAULTS),
            ) from error
        # Only our own work is left, such as booking the payment: the client has
        # the whole answer and must not ask for it again.
        logger.exception("Failed after relaying an answer")
        return
    if ended is not None and not ended():
        # The client already has the error event, from the provider or from us.
        raise AnswerCut("The provider stalled or reported an error")


class ClosingStreamingResponse(StreamingResponse):
    """Close the body iterator even when downstream ASGI sends fail."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        finalizer: PersistentStreamFinalizer | None = None,
        ended: Callable[[], bool] | None = None,
        cut_event: bytes = b"",
        **kwargs: Any,
    ) -> None:
        self._ended = ended
        self._cut_event = cut_event
        if finalizer is not None:
            content = FinalizingAsyncIterator(content, finalizer)
        super().__init__(content, **kwargs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        body = self.body_iterator
        self.body_iterator = _cut_or_whole(body, self._ended, self._cut_event)
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.shield(aclose_if_needed(body))


class OwnedUpstreamStream:
    """Keep a one-shot HTTP client alive for the lifetime of its response."""

    def __init__(
        self,
        iterator: AsyncIterator[bytes],
        response: httpx.Response,
        client: httpx.AsyncClient,
    ) -> None:
        self._iterator = iterator
        self._response = response
        self._client = client
        self._cleanup_complete = False
        self._cleanup_task: asyncio.Task[None] | None = None
        self._close_lock = asyncio.Lock()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._iterator.__anext__()
        except StopAsyncIteration:
            await self.aclose()
            raise

    async def _cleanup(self) -> None:
        try:
            await aclose_if_needed(self._iterator)
        finally:
            try:
                await self._response.aclose()
            finally:
                await self._client.aclose()
        self._cleanup_complete = True

    async def aclose(self) -> None:
        async with self._close_lock:
            if self._cleanup_complete:
                return
            if self._cleanup_task is None or self._cleanup_task.done():
                self._cleanup_task = asyncio.create_task(self._cleanup())
            cleanup_task = self._cleanup_task
        await asyncio.shield(cleanup_task)


def attach_upstream_stream_owner(
    result: StreamingResponse,
    response: httpx.Response,
    client: httpx.AsyncClient,
) -> StreamingResponse:
    result.body_iterator = OwnedUpstreamStream(
        cast(AsyncIterator[bytes], result.body_iterator), response, client
    )
    return result


async def close_upstream_exchange(
    response: httpx.Response | None, client: httpx.AsyncClient
) -> None:
    try:
        if response is not None:
            await response.aclose()
    finally:
        await client.aclose()
