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
from fastapi.testclient import TestClient

import routstr.confidential_ws as cws
from routstr.core import main, shutdown

from .test_analytics_lifespan import isolated_lifespan  # noqa: F401
from .test_confidential import (
    _HEAD,
    SID,
    SIG,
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
from .test_confidential_v3 import _DepartingClient, _LateSidecar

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


async def _nothing(**_: Any) -> None:
    pass


@pytest.fixture
def _app_lifespan(
    monkeypatch: pytest.MonkeyPatch,
    isolated_lifespan: list[str],  # noqa: F811
) -> None:
    monkeypatch.setattr(main, "prepare_analytics", _nothing)
    monkeypatch.setattr(main, "shutdown_analytics", _nothing)
    monkeypatch.setattr(main, "periodic_x_cashu_recovery", _nothing)


class _Node:
    """The node in a real uvicorn with the app's lifespan, a sidecar that
    answers request n with ``answers[n]``, and one client connection."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, answers: dict[int, list[dict[str, Any]]]
    ) -> None:
        self.monkeypatch, self.answers = monkeypatch, answers

    async def _sidecar(self, ws: Any) -> None:
        async for frame in ws:
            msg = json.loads(frame)
            if msg["type"] == "setup":
                out = [_ready("2"), _HEAD]
            else:
                out = self.answers.get(msg.get("n"), [])
            for f in out:
                await ws.send(json.dumps(f))

    async def __aenter__(self) -> _Node:
        self.side = await websockets.serve(self._sidecar, "127.0.0.1", 0)
        port = next(iter(self.side.sockets)).getsockname()[1]
        _use_sidecar(self.monkeypatch, port)
        app = _app()
        app.router.lifespan_context = main.lifespan
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
        )
        self.serving = asyncio.create_task(self.server.serve())
        while not self.server.started:
            assert not self.serving.done()
            await asyncio.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.client = await websockets.connect(
            f"ws://127.0.0.1:{port}/v1/confidential/ws?session_id={uuid.uuid4()}&v=3"
        )
        await self.client.send(json.dumps(_setup("2")))
        await self.until("head_written")
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.server.should_exit = True
        await self.client.close()
        await asyncio.wait_for(self.serving, 60)
        self.side.close()

    async def until(self, kind: str) -> dict[str, Any]:
        while True:
            msg = json.loads(await asyncio.wait_for(self.client.recv(), 60))
            if msg["type"] == kind:
                return msg

    async def request(self, n: int, last: str) -> None:
        await self.client.send(json.dumps(_request(n)))
        await self.until(last)

    async def stop(self, sig: signal.Signals) -> list[dict[str, Any]]:
        """Signal the node; what the client still gets."""
        assert not shutdown.node_stopping()
        os.kill(os.getpid(), sig)
        await asyncio.wait_for(self.serving, 60)
        got = []
        try:
            while True:
                got.append(json.loads(await self.client.recv()))
        except websockets.ConnectionClosed:
            return got


def _money(ledger: _Ledger) -> list[str]:
    return [c for c in ledger.calls if ":" in c]


@pytest.mark.parametrize(
    "stage,sig,calls",
    [
        ("idle", signal.SIGTERM, ["release:dep"]),
        ("idle", signal.SIGINT, ["release:dep"]),
        ("accepted", signal.SIGTERM, ["release:dep", "release:rel-1"]),
        # The provider has the request: the node bears what it bills.
        ("released", signal.SIGTERM, ["release:dep", "release:rel-1"]),
        ("second", signal.SIGTERM, ["settle:rel-1", "release:dep", "release:rel-2"]),
        # Nothing is held.
        ("settled", signal.SIGTERM, ["settle:rel-1", "release:dep"]),
    ],
)
async def test_a_stop_of_the_node_releases_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
    _app_lifespan: None,
    outer_signals: list[int],
    stage: str,
    sig: signal.Signals,
    calls: list[str],
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    settled = [_request_ok(1, "2"), _released(1), _attest(1, "2"), _usage(1, "2")]
    answers = {
        "idle": {},
        "accepted": {1: [_request_ok(1, "2")]},
        "released": {1: [_request_ok(1, "2"), _released(1)]},
        "second": {1: settled, 2: [_request_ok(2, "2"), _released(2)]},
        "settled": {1: settled},
    }[stage]
    async with _Node(monkeypatch, answers) as node:
        if stage == "accepted":
            await node.request(1, "request_ok")
        elif stage == "released":
            await node.request(1, "body_released")
        elif stage in ("second", "settled"):
            await node.request(1, "receipt")
        if stage == "second":
            await node.request(2, "body_released")
        got = await node.stop(sig)
    assert _money(ledger) == calls
    # The server got the signal too (it stopped, and passed it on).
    assert outer_signals == [sig]
    # The client was told before its socket was closed, signed.
    last = got[-1]
    assert (last["type"], last["status"], last["fault"]) == ("error", 503, "node")
    if stage in ("second", "settled"):
        assert "deposit" not in last
    else:
        out = json.loads(last["deposit_json"])
        assert (out["outcome"], out["reason"]) == ("released", "node_stopping")
        assert out["cost_msats"] == 0
    if stage in ("idle", "settled"):
        assert "request_outcome" not in last
    else:
        out = json.loads(last["request_outcome_json"])
        assert (out["outcome"], out["reason"]) == ("released", "node_stopping")
        assert out["cost_msats"] == 0 and out["n"] == (2 if stage == "second" else 1)


async def test_a_client_cannot_make_its_leaving_look_like_a_stop(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
    _app_lifespan: None,
    outer_signals: list[int],
) -> None:
    """1012 is the close code the server itself uses when it stops."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    async with _Node(monkeypatch, {}) as node:
        await node.client.close(1012)
        while cws._live_sids:
            await asyncio.sleep(0.01)
        await node.stop(signal.SIGTERM)
    assert _money(ledger) == ["charge:dep"]


async def test_a_settlement_that_began_before_the_stop_finishes(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
    _app_lifespan: None,
    outer_signals: list[int],
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    writing = asyncio.Event()
    settle = cws.settle

    async def slow_settle(*a: Any) -> Any:
        writing.set()
        await asyncio.sleep(1)
        return await settle(*a)

    monkeypatch.setattr(cws, "settle", slow_settle)
    frames = [_request_ok(1, "2"), _released(1), _attest(1, "2"), _usage(1, "2")]
    async with _Node(monkeypatch, {1: frames}) as node:
        await node.request(1, "attestation")
        await asyncio.wait_for(writing.wait(), 60)
        got = await node.stop(signal.SIGTERM)
    assert _money(ledger) == ["settle:rel-1", "release:dep"]
    assert [m["type"] for m in got] == ["receipt", "error"]
    assert "request_outcome" not in got[-1] and "deposit" not in got[-1]


@pytest.mark.parametrize("disclosed", [True, False])
async def test_what_the_sidecar_sent_before_the_stop_reached_it_counts(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
    disclosed: bool,
) -> None:
    """A usage already on its way from the sidecar settles the request; a
    ``body_released`` does not make it charged."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    stopping = False
    monkeypatch.setattr(cws, "node_stopping", lambda: stopping)
    state = cws.SessionState()
    state.framing, state.sid = "2", SID
    state.h2_deposit = await cws.reserve_deposit("sk-client-key", SIG)
    late = [_released(1)]
    if disclosed:
        late += [_attest(1, "2"), _usage(1, "2")]
    sidecar = _LateSidecar([_request_ok(1, "2")], late)
    client = _DepartingClient(notices=False)
    session = asyncio.create_task(
        cws._run_h2_session(client, sidecar, state, 0.0)  # type: ignore[arg-type]
    )
    while not state.engaged:
        await asyncio.sleep(0.01)
    while not (ledger.reserved and client.gone):
        await asyncio.sleep(0.01)
    client.gone = False  # still connected, only silent
    stopping = True
    state.h2_moved.set()
    await asyncio.wait_for(session, 30)
    assert _money(ledger) == (
        ["settle:rel-1", "release:dep"]
        if disclosed
        else ["release:dep", "release:rel-1"]
    )


def test_a_connection_that_comes_during_the_stop_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    monkeypatch.setattr(cws, "node_stopping", lambda: True)
    with (
        TestClient(_app()) as client,
        client.websocket_connect(
            f"/v1/confidential/ws?session_id={uuid.uuid4()}&v=3"
        ) as ws,
    ):
        err = ws.receive_json()
        assert (err["type"], err["status"], err["fault"]) == ("error", 503, "node")
        assert ws.receive()["code"] == 1012
    assert ledger.calls == []


async def test_the_signal_is_passed_on_once_the_work_is_done(
    monkeypatch: pytest.MonkeyPatch, outer_signals: list[int]
) -> None:
    """Also when that work fails or takes too long; at once on a second
    signal. Never twice for one: a server takes two as "now"."""
    done = asyncio.Event()

    async def fails() -> None:
        raise RuntimeError("x")

    async def waits() -> None:
        await done.wait()

    async def settle() -> None:
        await asyncio.sleep(0.05)

    stop_watching = shutdown.watch_stop_signals(waits)
    os.kill(os.getpid(), signal.SIGINT)
    await settle()
    assert shutdown.node_stopping() and outer_signals == []
    done.set()
    await settle()
    assert outer_signals == [signal.SIGINT]
    stop_watching()

    outer_signals.clear()
    done.clear()
    stop_watching = shutdown.watch_stop_signals(waits)
    assert not shutdown.node_stopping()
    os.kill(os.getpid(), signal.SIGINT)
    await settle()
    os.kill(os.getpid(), signal.SIGINT)
    await settle()
    assert outer_signals == [signal.SIGINT]
    done.set()
    await settle()
    assert outer_signals == [signal.SIGINT]
    stop_watching()

    for work, limit in ((fails, 5.0), (waits, 0.01)):
        outer_signals.clear()
        done.clear()
        monkeypatch.setattr(shutdown, "BEFORE_STOP_S", limit)
        stop_watching = shutdown.watch_stop_signals(work)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.2)
        assert outer_signals == [signal.SIGTERM]
        stop_watching()


async def test_a_signal_nobody_handles_is_left_alone() -> None:
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        stop_watching = shutdown.watch_stop_signals(_nothing)
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        stop_watching()
        assert not shutdown.node_stopping()
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)
