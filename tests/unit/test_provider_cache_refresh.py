import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from routstr.core.middleware import request_id_context
from routstr.nostr import discovery


@pytest.fixture
def pending_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AsyncMock, asyncio.Event, asyncio.Event]:
    monkeypatch.setattr(discovery, "_PROVIDERS_CACHE", [])
    monkeypatch.setattr(discovery.settings, "providers_refresh_interval_seconds", 300)
    monkeypatch.setattr(discovery.settings, "relays", ["wss://relay.example"])
    started = asyncio.Event()
    release = asyncio.Event()

    async def query_relay(**kwargs: object) -> list[dict[str, object]]:
        started.set()
        await release.wait()
        return []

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

    async def discover(**kwargs: object) -> list[dict[str, object]]:
        seen_request_ids.append(request_id_context.get(None))
        return []

    monkeypatch.setattr(discovery, "_PROVIDERS_CACHE", [])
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
    discover = AsyncMock(return_value=[])
    monkeypatch.setattr(discovery, "_PROVIDERS_CACHE", [])
    monkeypatch.setattr(discovery, "_discover_providers", discover)

    await discovery.refresh_providers_cache(pubkey="provider-author")

    discover.assert_awaited_once_with(pubkey="provider-author")


@pytest.mark.asyncio
async def test_continuously_active_relay_returns_partial_results_at_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = {"id": "provider-event"}
    subscription = ""
    sent_event = False

    async def send(message: str) -> None:
        nonlocal subscription
        _, subscription, *_ = json.loads(message)

    async def receive() -> str:
        nonlocal sent_event
        if not sent_event:
            sent_event = True
            return json.dumps(["EVENT", subscription, event])
        await asyncio.sleep(0.001)
        return json.dumps(["NOTICE", "Still connected"])

    @asynccontextmanager
    async def connect(
        *args: object, **kwargs: object
    ) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(send=send, recv=receive)

    monkeypatch.setattr(discovery.websockets, "connect", connect)
    monkeypatch.setattr(discovery, "_is_signed", lambda event: True)

    async with asyncio.timeout(2):
        events = await discovery.query_nostr_relay_for_providers(
            "wss://relay.example", timeout=0.05
        )

    assert events == [event]
