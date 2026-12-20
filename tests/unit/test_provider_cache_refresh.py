import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from nostr_sdk import Keys
from websockets.exceptions import ConnectionClosed
from websockets.server import WebSocketServerProtocol, serve

from routstr.core.middleware import request_id_context
from routstr.nostr import discovery
from routstr.nostr.sdk import EventQueryResult, QueryStatus, create_signed_event


@pytest.fixture(autouse=True)
def reset_discovery_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discovery, "_PROVIDERS_CACHE", [])
    monkeypatch.setattr(discovery, "_PROVIDER_RELAY_SNAPSHOTS", {})


@pytest.fixture
def pending_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AsyncMock, asyncio.Event, asyncio.Event]:
    monkeypatch.setattr(discovery.settings, "providers_refresh_interval_seconds", 300)
    monkeypatch.setattr(discovery.settings, "relays", ["wss://relay.example"])
    started = asyncio.Event()
    release = asyncio.Event()

    async def query_relay(**kwargs: object) -> EventQueryResult:
        started.set()
        await release.wait()
        return EventQueryResult([], QueryStatus.COMPLETE)

    query = AsyncMock(side_effect=query_relay)
    monkeypatch.setattr(discovery, "query_nostr_relay_for_providers", query)
    return query, started, release


@pytest.mark.asyncio
async def test_cancelled_reader_leaves_refresh_running_and_empty_result_allows_retry(
    pending_relay: tuple[AsyncMock, asyncio.Event, asyncio.Event],
) -> None:
    query, started, release = pending_relay
    reader = asyncio.create_task(discovery.get_providers())
    try:
        async with asyncio.timeout(5):
            await started.wait()
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader

            release.set()
            assert await discovery.get_providers() == {"providers": []}
            query.assert_awaited_once()

            assert await discovery.get_providers() == {"providers": []}
            assert query.await_count == 2
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await discovery.stop_providers_cache_refresh()


@pytest.mark.asyncio
async def test_shutdown_cancels_refresh_started_by_a_request(
    pending_relay: tuple[AsyncMock, asyncio.Event, asyncio.Event],
) -> None:
    _, started, _ = pending_relay
    reader = asyncio.create_task(discovery.get_providers())
    try:
        async with asyncio.timeout(5):
            await started.wait()
            await discovery.stop_providers_cache_refresh()
            with pytest.raises(asyncio.CancelledError):
                await reader
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await discovery.stop_providers_cache_refresh()


@pytest.mark.asyncio
async def test_shared_refresh_does_not_inherit_request_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_request_ids = []

    async def discover(**kwargs: object) -> discovery._DiscoveredProviders:
        seen_request_ids.append(request_id_context.get(None))
        return discovery._DiscoveredProviders([], {}, True)

    monkeypatch.setattr(discovery, "_discover_providers", discover)
    token = request_id_context.set("first-directory-reader")
    try:
        await discovery.refresh_providers_cache()
    finally:
        request_id_context.reset(token)

    assert seen_request_ids == [None]


@pytest.mark.asyncio
async def test_explicit_filtered_refresh_still_uses_its_pubkey(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discover = AsyncMock(return_value=discovery._DiscoveredProviders([], {}, True))
    monkeypatch.setattr(discovery, "_discover_providers", discover)

    await discovery.refresh_providers_cache(pubkey="provider-author")

    discover.assert_awaited_once_with(pubkey="provider-author")


@pytest.mark.parametrize("send_eose", [False, True])
async def test_relay_query_bounds_reads_and_websocket_close(
    monkeypatch: pytest.MonkeyPatch, send_eose: bool
) -> None:
    monkeypatch.setattr(discovery, "_RELAY_CLOSE_TIMEOUT", 0.02)
    release = asyncio.Event()

    async def relay(websocket: WebSocketServerProtocol) -> None:
        _, subscription, _ = json.loads(await websocket.recv())
        # Keep the connection open without reading the client's close frame.
        websocket.transport.pause_reading()
        try:
            if send_eose:
                await websocket.send(json.dumps(["EOSE", subscription]))
                await release.wait()
            else:
                while not release.is_set():
                    await websocket.send(json.dumps(["NOTICE", "still running"]))
                    await asyncio.sleep(0.01)
        except ConnectionClosed:
            pass
        finally:
            websocket.transport.abort()

    async with serve(relay, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        try:
            async with asyncio.timeout(2):
                result = await discovery.query_nostr_relay_for_providers(
                    f"ws://127.0.0.1:{port}", timeout=0.2
                )
        finally:
            release.set()

    expected_status = QueryStatus.COMPLETE if send_eose else QueryStatus.FAILED
    assert result == EventQueryResult([], expected_status)


async def test_refresh_keeps_last_snapshot_for_failed_relays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def announcement(url: str, name: str = "Provider") -> dict[str, Any]:
        return create_signed_event(
            Keys.generate().secret_key().to_hex(),
            kind=38421,
            content=json.dumps({"name": name}),
            tags=[["d", url], ["u", url]],
        )

    relay_a, relay_b = "wss://a.example", "wss://b.example"
    provider_a = "https://provider-a.example"
    provider_b = "https://provider-b.example"
    provider_c = "https://provider-c.example"
    shared = "https://shared.example"
    results = {
        relay_a: EventQueryResult(
            [announcement(provider_a), announcement(shared)], QueryStatus.COMPLETE
        ),
        relay_b: EventQueryResult([announcement(provider_b)], QueryStatus.COMPLETE),
    }

    async def query_relay(relay_url: str, **kwargs: object) -> EventQueryResult:
        return results[relay_url]

    async def cached_urls() -> set[str]:
        return {
            entry["provider"]["endpoint_url"] for entry in await discovery.get_cache()
        }

    health = AsyncMock(return_value={"status_code": 200})
    monkeypatch.setattr(discovery.settings, "relays", [relay_a, relay_b])
    monkeypatch.setattr(discovery, "query_nostr_relay_for_providers", query_relay)
    monkeypatch.setattr(discovery, "fetch_provider_health", health)

    await discovery.refresh_providers_cache()
    assert await cached_urls() == {provider_a, provider_b, shared}
    last_good = await discovery.get_cache()
    health.reset_mock()

    results[relay_a] = EventQueryResult([announcement(provider_b)], QueryStatus.FAILED)
    results[relay_b] = EventQueryResult([], QueryStatus.FAILED)
    await discovery.refresh_providers_cache()
    assert await discovery.get_cache() == last_good
    health.assert_not_awaited()

    results[relay_b] = EventQueryResult(
        [announcement(provider_c), announcement(shared, "Updated")],
        QueryStatus.COMPLETE,
    )
    await discovery.refresh_providers_cache()
    assert await cached_urls() == {provider_a, provider_c, shared}
    cached_providers = [entry["provider"] for entry in await discovery.get_cache()]
    assert [p["name"] for p in cached_providers if p["endpoint_url"] == shared] == [
        "Updated"
    ]

    results[relay_a] = results[relay_b] = EventQueryResult([], QueryStatus.COMPLETE)
    await discovery.refresh_providers_cache()
    assert await discovery.get_cache() == []
