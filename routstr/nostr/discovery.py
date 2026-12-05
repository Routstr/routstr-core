import asyncio
import json
import random
import string
from contextvars import Context
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
import websockets
from fastapi import APIRouter, HTTPException
from nostr_sdk import Event

from ..core.logging import get_logger
from ..core.settings import settings
from ..net_guard import BlockedDestinationError, validated_fetch_target
from .listing import DEFAULT_RELAY_URLS
from .sdk import EventQueryResult, QueryStatus

logger = get_logger(__name__)

providers_router = APIRouter(prefix="/v1/providers")

# In-memory providers cache and lock
_PROVIDERS_CACHE: list[dict[str, Any]] = []
_PROVIDERS_CACHE_LOCK = asyncio.Lock()
_PROVIDERS_CACHE_REFRESH_TASK: asyncio.Task[None] | None = None
_PROVIDER_RELAY_SNAPSHOTS: dict[str, list[dict[str, Any]]] = {}

# websockets 12 can take up to five times close_timeout to close a client.
_RELAY_CLOSE_TIMEOUT = 1.0
_PROVIDER_HEALTH_ATTEMPT_TIMEOUT = 30.0


def _is_signed(event: Any) -> bool:
    try:
        return bool(Event.from_json(json.dumps(event)).verify())
    except Exception:
        return False


def generate_subscription_id() -> str:
    """Generate a random subscription ID."""
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=10))


async def query_nostr_relay_for_providers(
    relay_url: str,
    pubkey: str | None = None,
    limit: int = 1000,
    timeout: float = 30,
) -> EventQueryResult:
    """
    Query a Nostr relay for provider announcements.
    Searches for NIP-91 (kind:38421) events.
    """
    events: list[dict[str, Any]] = []
    status = QueryStatus.FAILED

    # Build filter for NIP-91 events
    filter_obj: dict[str, Any] = {
        "kinds": [38421],  # NIP-91 Provider Announcements
        "limit": limit,
    }

    # If specific pubkey provided, filter by author
    if pubkey:
        filter_obj["authors"] = [pubkey]

    sub_id = generate_subscription_id()
    req_message = json.dumps(["REQ", sub_id, filter_obj])

    deadline = asyncio.get_running_loop().time() + timeout
    try:
        async with websockets.connect(
            relay_url, open_timeout=timeout, close_timeout=_RELAY_CLOSE_TIMEOUT
        ) as websocket:
            async with asyncio.timeout_at(deadline):
                await websocket.send(req_message)

                while True:
                    try:
                        message = await asyncio.wait_for(websocket.recv(), timeout=5)
                        data = json.loads(message)
                    except TimeoutError:
                        logger.debug("Timeout waiting for message")
                        break
                    except json.JSONDecodeError:
                        logger.warning("Failed to decode message as JSON")
                        continue

                    if data[0] == "EVENT" and data[1] == sub_id:
                        event = data[2]
                        if len(events) < limit and _is_signed(event):
                            events.append(event)
                    elif data[0] == "EOSE" and data[1] == sub_id:
                        status = QueryStatus.COMPLETE
                        break
                    elif data[0] == "NOTICE":
                        logger.debug(
                            f"Relay notice: {data[1] if len(data) > 1 else ''}"
                        )

                await websocket.send(json.dumps(["CLOSE", sub_id]))

    except Exception as e:
        logger.debug(f"Query failed: {type(e).__name__}")

    logger.info(
        f"Relay query {status.value}. Found {len(events)} provider announcements"
    )
    return EventQueryResult(events, status)


def parse_provider_announcement(event: dict[str, Any]) -> dict[str, Any] | None:
    """
    Parse provider announcement events.
    Handles NIP-91 (kind:38421) format.
    Returns structured provider data or None if invalid.
    """
    try:
        tags = event.get("tags", [])
        kind = event.get("kind")

        # Common fields
        d_tag = None
        endpoint_urls = []
        provider_name = None
        endpoint_url = None

        for tag in tags:
            if len(tag) >= 2:
                if tag[0] == "endpoint":
                    endpoint_url = tag[1]
                elif tag[0] == "name":
                    provider_name = tag[1]
                elif tag[0] == "d":
                    d_tag = tag[1]

        # Early validation only applies to legacy/other kinds, not NIP-91
        if kind != 38421 and (not endpoint_url or not provider_name or not d_tag):
            logger.warning(
                f"Invalid provider announcement - missing required tags: {event['id']}"
            )
            return None

        # Extract optional tags
        description = None
        mint_urls = []
        version = None

        # Parse NIP-91 format
        if kind == 38421:  # NIP-91 format
            for tag in tags:
                if len(tag) >= 2:
                    if tag[0] == "d":
                        d_tag = tag[1]
                    elif tag[0] == "u":
                        endpoint_urls.append(tag[1])
                    elif tag[0] == "mint":
                        mint_urls.append(tag[1])
                    elif tag[0] == "version":
                        version = tag[1]

            # Parse metadata from content for NIP-91
            content = event.get("content", "")
            if content:
                try:
                    metadata = json.loads(content)
                    provider_name = metadata.get("name", "Unknown Provider")
                    description = metadata.get("about")
                except (json.JSONDecodeError, TypeError):
                    provider_name = "Unknown Provider"
            else:
                provider_name = "Unknown Provider"

            # Use first URL as primary endpoint
            endpoint_url = endpoint_urls[0] if endpoint_urls else None

            # Validate NIP-91 required fields
            if not endpoint_url or not d_tag:
                logger.warning(
                    f"Invalid NIP-91 announcement - missing required fields: {event['id']}"
                )
                return None
        else:
            logger.warning(
                f"Unknown event kind when parsing provider announcement: {kind}"
            )
            return None

        return {
            "id": d_tag,
            "pubkey": event["pubkey"],
            "created_at": event["created_at"],
            "kind": kind,
            "endpoint_url": endpoint_url,
            "endpoint_urls": endpoint_urls,  # All URLs for NIP-91
            "name": provider_name,
            "description": description,
            "mint_urls": mint_urls,
            "version": version,
            "content": event.get("content", ""),
        }

    except Exception as e:
        logger.error(
            f"Error parsing provider announcement {event.get('id', 'unknown')}: {e}"
        )
        return None


async def get_cache() -> list[dict[str, Any]]:
    async with _PROVIDERS_CACHE_LOCK:
        return list(_PROVIDERS_CACHE)


def _get_discovery_relays() -> list[str]:
    try:
        relays = settings.relays
    except Exception:
        relays = []
    if not relays:
        relays = list(DEFAULT_RELAY_URLS)
    return relays


@dataclass(frozen=True)
class _DiscoveredProviders:
    providers: list[dict[str, Any]]
    relay_snapshots: dict[str, list[dict[str, Any]]]
    has_complete_snapshot: bool


def _parse_relay_providers(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_endpoint: dict[str, dict[str, Any]] = {}
    for event in events:
        tags = event.get("tags")
        if isinstance(tags, list) and any(
            isinstance(tag, list) and tag[:2] == ["u", "http://localhost:8000"]
            for tag in tags
        ):
            continue
        if provider := parse_provider_announcement(event):
            by_endpoint.setdefault(provider["endpoint_url"], provider)
    return list(by_endpoint.values())


async def _discover_providers(pubkey: str | None = None) -> _DiscoveredProviders:
    discovery_relays = _get_discovery_relays()

    tasks = [
        query_nostr_relay_for_providers(relay_url=r, pubkey=pubkey, limit=100)
        for r in discovery_relays
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    relay_snapshots = {
        relay: _PROVIDER_RELAY_SNAPSHOTS[relay]
        for relay in discovery_relays
        if not pubkey and relay in _PROVIDER_RELAY_SNAPSHOTS
    }
    has_complete_snapshot = False
    by_endpoint: dict[str, dict[str, Any]] = {}
    for relay, result in zip(discovery_relays, results, strict=True):
        if isinstance(result, BaseException):
            logger.error(f"Relay query failed: {result}")
            continue
        complete = result.status is QueryStatus.COMPLETE
        if not complete and relay in relay_snapshots:
            continue
        relay_providers = _parse_relay_providers(result.events)
        if complete:
            relay_snapshots[relay] = relay_providers
            has_complete_snapshot = True

        for provider in relay_providers:
            by_endpoint.setdefault(provider["endpoint_url"], provider)

    # A fresh announcement takes precedence over a cached copy from another relay.
    for snapshot in relay_snapshots.values():
        for provider in snapshot:
            by_endpoint.setdefault(provider["endpoint_url"], provider)

    providers = list(by_endpoint.values())
    random.shuffle(providers)
    providers = providers[:42]
    published_endpoints = {p["endpoint_url"] for p in providers}
    relay_snapshots = {
        relay: [p for p in snapshot if p["endpoint_url"] in published_endpoints]
        for relay, snapshot in relay_snapshots.items()
    }
    return _DiscoveredProviders(providers, relay_snapshots, has_complete_snapshot)


def _clear_providers_cache_refresh(task: asyncio.Task[None]) -> None:
    global _PROVIDERS_CACHE_REFRESH_TASK
    if _PROVIDERS_CACHE_REFRESH_TASK is task:
        _PROVIDERS_CACHE_REFRESH_TASK = None


async def refresh_providers_cache(pubkey: str | None = None) -> None:
    """Share unfiltered directory refreshes between callers in this worker."""
    global _PROVIDERS_CACHE_REFRESH_TASK
    if pubkey:
        await _refresh_providers_cache(pubkey)
        return

    task = _PROVIDERS_CACHE_REFRESH_TASK
    if task is None or task.done():
        task = asyncio.create_task(
            _refresh_providers_cache(), name="provider-cache-refresh", context=Context()
        )
        _PROVIDERS_CACHE_REFRESH_TASK = task
        task.add_done_callback(_clear_providers_cache_refresh, context=Context())
    # A timed-out or disconnected request must not cancel other callers' refresh.
    await asyncio.shield(task)


async def stop_providers_cache_refresh() -> None:
    """Cancel and wait for active discovery work during application shutdown."""
    task = _PROVIDERS_CACHE_REFRESH_TASK
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _refresh_providers_cache(pubkey: str | None = None) -> None:
    try:
        discovered = await _discover_providers(pubkey=pubkey)
        if not discovered.has_complete_snapshot and _PROVIDERS_CACHE:
            logger.info(
                "Keeping provider cache because no relay returned a complete result"
            )
            return

        providers = discovered.providers
        health_tasks = [
            fetch_provider_health(provider["endpoint_url"]) for provider in providers
        ]
        health_results = await asyncio.gather(*health_tasks, return_exceptions=True)

        new_cache: list[dict[str, Any]] = []
        for provider, hr in zip(providers, health_results):
            if isinstance(hr, Exception):
                health: dict[str, Any] = {
                    "status_code": 500,
                    "endpoint": "error",
                    "json": {"error": str(hr)},
                }
            else:
                health = hr  # type: ignore[assignment]
            new_cache.append({"provider": provider, "health": health})

        async with _PROVIDERS_CACHE_LOCK:
            if not discovered.has_complete_snapshot and _PROVIDERS_CACHE:
                return
            _PROVIDERS_CACHE[:] = new_cache
            if not pubkey:
                _PROVIDER_RELAY_SNAPSHOTS.clear()
                _PROVIDER_RELAY_SNAPSHOTS.update(discovered.relay_snapshots)
        logger.info(
            f"Providers cache refreshed with {len(new_cache)} entries (limit 42)"
        )
    except Exception as e:
        logger.error(f"Failed to refresh providers cache: {e}")


async def providers_cache_refresher(
    interval_seconds: int | None = None, pubkey: str | None = None
) -> None:
    if interval_seconds is None:
        try:
            interval_seconds = settings.providers_refresh_interval_seconds
        except Exception:
            interval_seconds = 300

    await refresh_providers_cache(pubkey=pubkey)
    while True:
        try:
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            break
        await refresh_providers_cache(pubkey=pubkey)


PROVIDER_FETCH_MAX_REDIRECTS = 5


async def _get_announced_url(
    client: httpx.AsyncClient, url: str, is_onion: bool
) -> httpx.Response:
    """GET a URL taken from a provider announcement, following redirects.

    Redirects are followed here rather than by httpx so that every hop is
    checked and clearnet HTTP connects to the address that was checked, with
    relative locations resolved against the announced hostname instead of the
    pinned address. Onion endpoints may only redirect to other onion hosts.
    """
    for _ in range(PROVIDER_FETCH_MAX_REDIRECTS + 1):
        if is_onion:
            if not (urlsplit(url).hostname or "").endswith(".onion"):
                raise BlockedDestinationError("onion provider left the onion network")
            response = await client.get(url)
        else:
            target, host_header = await validated_fetch_target(url)
            response = await client.get(target, headers={"Host": host_header})
        if not response.has_redirect_location:
            return response
        url = str(httpx.URL(url).join(response.headers["Location"]))
    raise httpx.TooManyRedirects("too many redirects")


async def fetch_provider_health(endpoint_url: str) -> dict[str, Any]:
    """Fetch provider health and info, preferring /v1/info for models and pricing."""
    try:
        # Determine if we need Tor proxy based on .onion domain
        is_onion = (urlsplit(endpoint_url).hostname or "").endswith(".onion")

        # Set up client arguments conditionally
        proxy: str | None = None
        if is_onion:
            try:
                tor_proxy = settings.tor_proxy_url
            except Exception:
                tor_proxy = "socks5://127.0.0.1:9050"
            proxy = tor_proxy

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(_PROVIDER_HEALTH_ATTEMPT_TIMEOUT),
            follow_redirects=False,
            proxy=proxy,
        ) as client:
            for endpoint in ("info", "models"):
                url = f"{endpoint_url.rstrip('/')}/v1/{endpoint}"
                try:
                    async with asyncio.timeout(_PROVIDER_HEALTH_ATTEMPT_TIMEOUT):
                        response = await _get_announced_url(client, url, is_onion)
                    if response.status_code == 200:
                        return {
                            "status_code": response.status_code,
                            "endpoint": endpoint,
                            "json": response.json(),
                        }
                except Exception:
                    continue

            async with asyncio.timeout(_PROVIDER_HEALTH_ATTEMPT_TIMEOUT):
                response = await _get_announced_url(client, endpoint_url, is_onion)
            return {
                "status_code": response.status_code,
                "endpoint": "root",
                "json": response.json()
                if response.headers.get("content-type", "").startswith(
                    "application/json"
                )
                else {"message": "OK"},
            }

    except Exception as e:
        return {
            "status_code": 500,
            "endpoint": "error",
            "json": {
                "error": f"Failed to fetch provider: {str(e) or type(e).__name__}"
            },
        }


@providers_router.get("/")
async def get_providers(
    include_json: bool = False, pubkey: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    """
    Return cached providers. If include_json, return provider+health; otherwise provider only.
    Optional filter by pubkey.
    """
    if settings.providers_refresh_interval_seconds == 0:
        raise HTTPException(status_code=404, detail="Provider discovery is disabled")

    cache = await get_cache()
    if not cache:
        await refresh_providers_cache()
        cache = await get_cache()
    if pubkey:
        cache = [c for c in cache if c.get("provider", {}).get("pubkey") == pubkey]
    if include_json:
        return {"providers": cache}
    providers_only = [c["provider"] for c in cache]
    return {"providers": providers_only}
