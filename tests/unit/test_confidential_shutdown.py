"""A stop of the node under live confidential connections: a real uvicorn with
the app's own lifespan, a real signal, real sockets."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn
import websockets

import routstr.confidential_ws as cws
from routstr.core import main, shutdown

from .test_analytics_lifespan import isolated_lifespan  # noqa: F401
from .test_confidential import (
    _HEAD,
    _app,
    _attest,
    _fresh_module_state,  # noqa: F401
    _Ledger,
    _ready,
    _released,
    _request,
    _request_ok,
    _setup,
    _usage,
    _use_sidecar,
    node_identity,  # noqa: F401
)

DEP = 700


@pytest.fixture
def outer_signals() -> Iterator[list[int]]:
    """Handlers below uvicorn's: it raises the signal it caught again when it
    has stopped, which would end the test run."""
    seen: list[int] = []
    before = {
        sig: signal.signal(sig, lambda signum, frame: seen.append(signum))
        for sig in (signal.SIGTERM, signal.SIGINT)
    }
    yield seen
    for sig, handler in before.items():
        signal.signal(sig, handler)
    shutdown._stopping = False


@pytest.mark.parametrize(
    "stage,sig,calls",
    [
        # Nothing the client did ended these: the money goes back.
        ("idle", signal.SIGTERM, ["release:dep"]),
        ("idle", signal.SIGINT, ["release:dep"]),
        ("accepted", signal.SIGTERM, ["release:dep", "release:rel-1"]),
        ("second", signal.SIGTERM, ["settle:rel-1", "release:dep", "release:rel-2"]),
        # The provider has the request: its reservation is charged.
        ("released", signal.SIGTERM, ["release:dep", "charge:rel-1"]),
        # A client that leaves pays for the handshake, whatever close code it
        # picks (1012 is the server's own on a stop).
        ("client_1012", signal.SIGTERM, ["charge:dep"]),
    ],
)
async def test_a_stop_of_the_node_is_not_the_client_leaving(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
    isolated_lifespan: list[str],  # noqa: F811
    outer_signals: list[int],
    stage: str,
    sig: signal.Signals,
    calls: list[str],
) -> None:
    async def nothing(**_: Any) -> None:
        pass

    monkeypatch.setattr(main, "prepare_analytics", nothing)
    monkeypatch.setattr(main, "shutdown_analytics", nothing)
    monkeypatch.setattr(main, "periodic_x_cashu_recovery", nothing)
    ledger = _Ledger(monkeypatch, deposit=DEP)
    answers: dict[int, list[dict[str, Any]]] = {1: [_request_ok(1, "2")]}
    if stage == "released":
        answers[1] += [_released(1)]
    if stage == "second":
        answers[1] += [_released(1), _attest(1, "2"), _usage(1, "2")]
        answers[2] = [_request_ok(2, "2")]

    async def sidecar(ws: Any) -> None:
        async for frame in ws:
            msg = json.loads(frame)
            if msg["type"] == "setup":
                out = [_ready("2"), _HEAD]
            else:
                out = answers.get(msg.get("n"), [])
            for f in out:
                await ws.send(json.dumps(f))

    app = _app()
    app.router.lifespan_context = main.lifespan
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    )

    async def until(client: Any, kind: str) -> None:
        while json.loads(await asyncio.wait_for(client.recv(), 60))["type"] != kind:
            pass

    async with websockets.serve(sidecar, "127.0.0.1", 0) as side:
        _use_sidecar(monkeypatch, next(iter(side.sockets)).getsockname()[1])
        serving = asyncio.create_task(server.serve())
        while not server.started:
            assert not serving.done()
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        url = f"ws://127.0.0.1:{port}/v1/confidential/ws?session_id={uuid.uuid4()}&v=3"
        async with websockets.connect(url) as client:
            await client.send(json.dumps(_setup("2")))
            await until(client, "head_written")
            if stage in ("accepted", "released", "second"):
                await client.send(json.dumps(_request(1)))
                await until(client, "request_ok")
            if stage in ("released", "second"):
                await until(client, "body_released")
            if stage == "second":
                await until(client, "receipt")
                await client.send(json.dumps(_request(2)))
                await until(client, "request_ok")
            if stage == "client_1012":
                await client.close(1012)
                while cws._live_sids:
                    await asyncio.sleep(0.01)
            assert not shutdown.node_stopping()
            os.kill(os.getpid(), sig)
            await asyncio.wait_for(serving, 60)
    made = [c for c in ledger.calls if ":" in c]
    assert made == calls
    # The server got the signal too (it stopped, and passed it on).
    assert outer_signals == [sig]


def test_a_signal_nobody_handles_is_left_alone() -> None:
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        stop_watching = shutdown.watch_stop_signals()
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        stop_watching()
        assert not shutdown.node_stopping()
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)
