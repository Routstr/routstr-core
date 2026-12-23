"""Whether this process has been told to stop.

The lifespan's shutdown phase is too late for that: the server closes the
WebSockets first, and to a handler a socket the server closed looks like a
client that left."""

from __future__ import annotations

import signal
import threading
from collections.abc import Callable
from types import FrameType

_stopping = False


def node_stopping() -> bool:
    """A stop signal arrived. Only the process's own signals set this."""
    return _stopping


def watch_stop_signals() -> Callable[[], None]:
    """Note SIGTERM and SIGINT, then pass them on to the handler the server
    installed (before the lifespan starts). A signal without such a handler
    ends the process by itself and is left alone. Returns the undo."""
    global _stopping
    _stopping = False
    if threading.current_thread() is not threading.main_thread():
        return lambda: None  # signals are the main thread's
    undo: list[Callable[[], None]] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        previous = signal.getsignal(sig)
        if callable(previous) and previous is not signal.default_int_handler:
            undo.append(_chain(sig, previous))

    def stop_watching() -> None:
        for restore in undo:
            restore()

    return stop_watching


def _chain(
    sig: signal.Signals, previous: Callable[[int, FrameType | None], object]
) -> Callable[[], None]:
    def note(signum: int, frame: FrameType | None) -> None:
        global _stopping
        _stopping = True
        previous(signum, frame)

    signal.signal(sig, note)

    def restore() -> None:
        if signal.getsignal(sig) is note:
            signal.signal(sig, previous)

    return restore
