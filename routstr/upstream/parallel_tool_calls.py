"""Keep parallel tool calls apart in litellm's Chat Completions → Anthropic
stream translation.

Chat Completions streams parallel calls side by side, told apart only by
``tool_calls[].index``. litellm's Anthropic wrapper ignores that index: it keeps
one block open and appends every argument fragment to it, so
two calls in one chunk, or fragments that alternate between calls, end up glued
together as ``{"a":1}{"b":2}`` in a single ``tool_use`` input (issue #992).

The wrapper is correct when it sees one call per chunk and never returns to an
earlier call, so the stream is put into that order before it gets there.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

from .stream_ownership import aclose_if_needed


def _is_complete_json(text: str) -> bool:
    if not text.endswith(("}", " ", "\n")):
        return False  # Spares reparsing long arguments on every fragment.
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _with_only_call(chunk: Any, call: Any) -> Any:
    single = chunk.model_copy(deep=True)
    choice = single.choices[0]
    choice.finish_reason = None
    choice.delta = type(choice.delta)(tool_calls=[call])
    if getattr(single, "usage", None) is not None:
        # Usage stays on the source chunk; a copy would report it twice.
        del single.usage
    return single


def _without_calls(chunk: Any) -> Any:
    rest = chunk.model_copy(deep=True)
    rest.choices[0].delta.tool_calls = None
    return rest


class _CallQueue:
    """Orders call fragments so that each call is finished before the next.

    The current call is passed on as it streams. Fragments of other calls wait
    until its arguments are complete JSON, or until the turn ends.
    """

    def __init__(self) -> None:
        self._current: int | None = None
        self._current_args = ""
        self._waiting: dict[int, Any] = {}
        self._calls_seen = 0
        self._by_index: dict[int, int] = {}
        self._by_index_and_id: dict[tuple[int, str], int] = {}
        self._repeated_headers: dict[int, Any] = {}

    def _is_finished(self, number: int) -> bool:
        if number == self._current:
            return _is_complete_json(self._current_args)
        if number in self._waiting:
            return _is_complete_json(self._waiting[number].function.arguments or "")
        return True

    def _identify(self, call: Any) -> int:
        """Number calls in arrival order. Neither key is enough alone: some
        servers send every call as index 0, others reuse an id across calls."""
        number = self._by_index.get(call.index)
        has_header = bool(call.id and call.function.name)
        if has_header:
            number = self._by_index_and_id.get((call.index, call.id))
            self._repeated_headers.pop(call.index, None)
        if (
            number is not None
            and (has_header or call.index in self._repeated_headers)
            and self._is_finished(number)
        ):
            # Only arguments tell another call from a repeat of this one's name.
            if (call.function.arguments or "").strip():
                header = self._repeated_headers.pop(call.index, call)
                call.id, call.type = header.id, header.type
                call.function.name = header.function.name
                number = None
            elif has_header:
                self._repeated_headers[call.index] = call
        if number is None:
            number = self._calls_seen
            self._calls_seen += 1
        self._by_index[call.index] = number
        if call.id:
            self._by_index_and_id[call.index, call.id] = number
        return number

    def _start(self, number: int, call: Any) -> Any:
        self._current = number
        self._current_args = call.function.arguments or ""
        return call

    def add(self, call: Any) -> list[Any]:
        next_number = self._calls_seen
        number = self._identify(call)
        if self._repeated_headers.get(call.index) is call:
            return []
        args = call.function.arguments or ""
        ready: list[Any] = []
        if self._current is None:
            ready.append(self._start(number, call))
        elif number == self._current:
            self._current_args += args
            ready.append(call)
        elif number in self._waiting:
            function = self._waiting[number].function
            function.arguments = (function.arguments or "") + args
        elif number == next_number:
            self._waiting[number] = call
        # Otherwise the call is finished. Its input is already complete, and the
        # wrapper would append this fragment to another call, so it is dropped.
        while self._waiting and _is_complete_json(self._current_args):
            ready.append(self._start(*self._pop_waiting()))
        return ready

    def _pop_waiting(self) -> tuple[int, Any]:
        number = next(iter(self._waiting))
        return number, self._waiting.pop(number)

    def drain(self) -> list[Any]:
        ready = []
        while self._waiting:
            ready.append(self._start(*self._pop_waiting()))
        return ready


async def serialize_parallel_tool_calls(
    upstream: AsyncIterator[Any],
) -> AsyncGenerator[Any, None]:
    """Yield ``upstream``'s chunks with each tool call finished before the next."""
    queue = _CallQueue()
    last_call_chunk: Any = None
    try:
        async for chunk in upstream:
            choice = chunk.choices[0] if chunk.choices else None
            calls = (choice.delta.tool_calls or []) if choice else []
            finished = bool(choice and choice.finish_reason)
            if choice and calls:
                last_call_chunk = chunk
                ready = [out for call in calls for out in queue.add(call)]
                if len(calls) == 1 and ready == calls and not finished:
                    yield chunk
                    continue
                delta = choice.delta
                if not finished and (
                    delta.content or getattr(delta, "reasoning_content", None)
                ):
                    yield _without_calls(chunk)
                for call in ready:
                    yield _with_only_call(chunk, call)
            if finished:
                for call in queue.drain():
                    yield _with_only_call(last_call_chunk, call)
                yield _without_calls(chunk) if calls else chunk
            elif not calls:
                yield chunk
        for call in queue.drain():
            yield _with_only_call(last_call_chunk, call)
    finally:
        await aclose_if_needed(upstream)


def install_parallel_tool_call_fix() -> None:
    """Put :func:`serialize_parallel_tool_calls` in front of litellm's wrapper.

    litellm offers no hook between the two. Idempotent.
    """
    from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import (  # noqa: E501
        AnthropicAdapter,
    )

    original = AnthropicAdapter.translate_completion_output_params_streaming
    if getattr(original, "_routstr_serialized", False):
        return

    def translate(self: Any, completion_stream: Any, *args: Any, **kwargs: Any) -> Any:
        if hasattr(completion_stream, "__aiter__") and kwargs.get("is_async", True):
            completion_stream = serialize_parallel_tool_calls(completion_stream)
        return original(self, completion_stream, *args, **kwargs)

    translate._routstr_serialized = True  # type: ignore[attr-defined]
    AnthropicAdapter.translate_completion_output_params_streaming = translate  # type: ignore[method-assign]
