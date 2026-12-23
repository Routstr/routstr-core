"""The orderly stop of this process.

The lifespan's shutdown phase is too late for work that needs its clients: the
server closes their sockets first, and to a handler a socket the server closed
looks like a client that left. So the stop signal is noted before the server
acts on it, and passed on once ``before_stop`` is done."""

from __future__ import annotations

import asyncio
import signal
import threading
from collections.abc import Awaitable, Callable
from types import FrameType

from .logging import get_logger

logger = get_logger(__name__)

# The longest the server's own shutdown is held back. Service managers kill a
# process some time after the signal (docker: 10 s).
BEFORE_STOP_S = 7.0

_stopping = False
_tasks: set[asyncio.Task[None]] = set()

_Handler = Callable[[int, FrameType | None], object]


def node_stopping() -> bool:
    """A stop signal arrived. Only the process's own signals set this."""
    return _stopping


def watch_stop_signals(
    before_stop: Callable[[], Awaitable[None]],
) -> Callable[[], None]:
    """On SIGTERM or SIGINT set ``node_stopping``, run ``before_stop`` (at most
    ``BEFORE_STOP_S``), then pass the signal to the handler the server
    installed (before the lifespan starts). A second signal is passed on at
    once. A signal without such a handler ends the process by itself and is
    left alone. Called in the server's event loop; returns the undo."""
    global _stopping
    _stopping = False
    if threading.current_thread() is not threading.main_thread():
        return lambda: None  # signals are the main thread's
    loop = asyncio.get_running_loop()
    undo: list[Callable[[], None]] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        previous = signal.getsignal(sig)
        if callable(previous) and previous is not signal.default_int_handler:
            undo.append(_chain(loop, sig, previous, before_stop))

    def stop_watching() -> None:
        for restore in undo:
            restore()

    return stop_watching


def _chain(
    loop: asyncio.AbstractEventLoop,
    sig: signal.Signals,
    previous: _Handler,
    before_stop: Callable[[], Awaitable[None]],
) -> Callable[[], None]:
    passed_on = False

    def pass_on(frame: FrameType | None = None) -> None:
        nonlocal passed_on
        if not passed_on:
            passed_on = True
            previous(sig, frame)

    async def finish_first() -> None:
        try:
            await asyncio.wait_for(before_stop(), BEFORE_STOP_S)
        except TimeoutError:
            logger.warning("Stopping before the open sessions have ended")
        except Exception:
            logger.exception("Work before the stop failed")
        finally:
            pass_on()

    def start() -> None:
        task = loop.create_task(finish_first())
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    def note(signum: int, frame: FrameType | None) -> None:
        global _stopping
        first, _stopping = not _stopping, True
        if not first or loop.is_closed():
            if passed_on:
                previous(signum, frame)
            else:
                pass_on(frame)
            return
        loop.call_soon_threadsafe(start)

    signal.signal(sig, note)

    def restore() -> None:
        if signal.getsignal(sig) is note:
            signal.signal(sig, previous)

    return restore
