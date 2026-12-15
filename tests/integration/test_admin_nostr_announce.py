"""Tests for the admin "rebroadcast provider announcement" endpoint.

Node runners used to re-publish their kind 38421 listing by hand (nak plus the
node's nsec). The admin UI button calls this endpoint instead, which signs the
listing with the node's own identity and publishes it to every relay.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient

from routstr.core.admin import admin_sessions
from routstr.nostr import listing

NSEC_HEX = "1" * 64


@pytest_asyncio.fixture
async def admin_client(
    integration_client: AsyncClient,
) -> AsyncGenerator[AsyncClient, None]:
    token = secrets.token_urlsafe(24)
    admin_sessions[token] = int(time.time()) + 3600
    integration_client.headers["Authorization"] = f"Bearer {token}"
    yield integration_client
    admin_sessions.pop(token, None)


def _node_settings(monkeypatch: pytest.MonkeyPatch, nsec: str) -> None:
    monkeypatch.setattr(listing.settings, "nsec", nsec)
    monkeypatch.setattr(listing.settings, "http_url", "https://node.example.com")
    monkeypatch.setattr(listing.settings, "onion_url", "")
    monkeypatch.setattr(listing.settings, "relays", ["wss://a", "wss://b"])
    monkeypatch.setattr(listing.settings, "provider_id", "testprovider")
    monkeypatch.setattr(listing, "discover_onion_url_from_tor", lambda: None)


def _fake_publish(monkeypatch: pytest.MonkeyPatch, accepting: set[str]) -> list[str]:
    sent: list[str] = []

    async def fake_publish(
        relay_url: str, event: dict[str, Any], timeout: int = 30
    ) -> bool:
        sent.append(relay_url)
        return relay_url in accepting

    monkeypatch.setattr(listing, "publish_to_relay", fake_publish)
    return sent


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rebroadcast_publishes_listing(
    admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _node_settings(monkeypatch, NSEC_HEX)
    sent = _fake_publish(monkeypatch, {"wss://a", "wss://b"})

    resp = await admin_client.post("/admin/api/nostr/announce", json={})

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["published"] == 2
    assert body["total"] == 2
    assert body["provider_id"] == "testprovider"
    assert sorted(sent) == ["wss://a", "wss://b"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rebroadcast_without_nsec_is_a_client_error(
    admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _node_settings(monkeypatch, "")
    sent = _fake_publish(monkeypatch, {"wss://a"})

    resp = await admin_client.post("/admin/api/nostr/announce", json={})

    assert resp.status_code == 400
    assert "nsec" in resp.json()["detail"]
    assert sent == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rebroadcast_reports_when_no_relay_accepts(
    admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _node_settings(monkeypatch, NSEC_HEX)
    _fake_publish(monkeypatch, set())

    resp = await admin_client.post("/admin/api/nostr/announce", json={})

    assert resp.status_code == 502


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rebroadcast_requires_admin(
    integration_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _node_settings(monkeypatch, NSEC_HEX)
    sent = _fake_publish(monkeypatch, {"wss://a"})

    resp = await integration_client.post("/admin/api/nostr/announce", json={})

    assert resp.status_code in (401, 403)
    assert sent == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rebroadcast_blocks_publish_when_all_relay_reads_fail(
    admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _node_settings(monkeypatch, NSEC_HEX)
    monkeypatch.setattr(listing.settings, "provider_id", "")
    sent = _fake_publish(monkeypatch, {"wss://a", "wss://b"})

    async def fail_reads(*args: Any, **kwargs: Any) -> listing.EventQueryResult:
        return listing.EventQueryResult([], listing.QueryStatus.FAILED)

    monkeypatch.setattr(listing, "query_listing_events", fail_reads)

    resp = await admin_client.post("/admin/api/nostr/announce", json={})

    assert resp.status_code == 400
    assert "PROVIDER_ID" in resp.json()["detail"]
    assert sent == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_rebroadcast_uses_fallback_coordinate_when_reachable_relay_is_empty(
    admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _node_settings(monkeypatch, NSEC_HEX)
    monkeypatch.setattr(listing.settings, "provider_id", "")
    sent = _fake_publish(monkeypatch, {"wss://a", "wss://b"})
    keypair = listing.nsec_to_keypair(NSEC_HEX)
    assert keypair is not None
    expected_id = keypair[1][:12]

    async def query(
        relay_url: str, *args: Any, **kwargs: Any
    ) -> listing.EventQueryResult:
        if relay_url == "wss://a":
            return listing.EventQueryResult([], listing.QueryStatus.FAILED)
        return listing.EventQueryResult([], listing.QueryStatus.COMPLETE)

    monkeypatch.setattr(listing, "query_listing_events", query)

    resp = await admin_client.post("/admin/api/nostr/announce", json={})

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["provider_id"] == expected_id
    assert body["published"] == 2
    assert sorted(sent) == ["wss://a", "wss://b"]
