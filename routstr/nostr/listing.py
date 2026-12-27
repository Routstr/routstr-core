#!/usr/bin/env python3
"""
Listing: Routstr Provider Discoverability Implementation
Automatically announces this Routstr proxy instance to Nostr relays.
"""

import asyncio
import json
import os
import random
import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from nostr_sdk import Event

from ..core import get_logger
from ..core.settings import settings
from .sdk import (
    EventQueryResult,
    QueryStatus,
    create_signed_event,
    fetch_events_with_status,
    parse_keypair,
    send_event,
)

logger = get_logger(__name__)


def get_app_version() -> str | None:
    try:
        from ..core.version import __version__ as imported_version

        return imported_version
    except Exception:
        return None


def nsec_to_keypair(nsec: str) -> tuple[str, str] | None:
    """
    Convert a Nostr private key (nsec) to a keypair (privkey_hex, pubkey_hex).

    Args:
        nsec: Nostr private key in nsec format or hex format

    Returns:
        Tuple of (private_key_hex, public_key_hex) or None if invalid
    """
    try:
        if not (nsec.startswith("nsec") or len(nsec) == 64):
            logger.error(f"Invalid private key format/length: {len(nsec)}")
            return None
        return parse_keypair(nsec)
    except Exception as e:
        logger.error(f"Failed to convert nsec to keypair: {e}")
        return None


@dataclass(frozen=True)
class EnclavaNodeClaim:
    """Public, origin-specific operator attribution, not release authorization."""

    organization_id: str
    application_id: str
    org_keyring_sha256: str


EnclavaOrigins = dict[str, EnclavaNodeClaim]


def create_listing_event(
    private_key_hex: str,
    provider_id: str,
    endpoint_urls: list[str],
    mint_urls: list[str] | None = None,
    version: str | None = None,
    metadata: dict[str, Any] | None = None,
    confidential: int | None = None,
    enclava_origins: EnclavaOrigins | None = None,
) -> dict[str, Any]:
    """
    Create a listing provider announcement event (kind:38421).

    Args:
        private_key_hex: 32-byte hex private key for signing
        provider_id: Unique identifier for this provider (d tag)
        endpoint_urls: List of URLs to connect to the provider
        mint_urls: Optional list of ecash mint URLs for payments
        version: Provider software version
        metadata: Optional metadata dictionary (name, picture, about, etc.)
        confidential: The routstr-confidential protocol version this node
            serves (a ``confidential`` tag), so clients can filter before
            they fetch offers; ``None`` when it serves none
        enclava_origins: Validated operator identity claims per origin.

    Returns:
        Complete signed nostr event as a dict ready for publishing
    """
    tags = [["d", provider_id]]
    for url in endpoint_urls:
        tags.append(["u", url])
        if enclava_origins and url in enclava_origins:
            claim = enclava_origins[url]
            tags.append(["attestation", "enclava-tee", url])
            tags.append(
                [
                    "enclava-node-v1",
                    url,
                    claim.organization_id,
                    claim.application_id,
                    claim.org_keyring_sha256,
                ]
            )
    if mint_urls:
        for m in mint_urls:
            if m:
                tags.append(["mint", m])
    if version:
        tags.append(["version", version])
    if confidential is not None:
        tags.append(["confidential", str(confidential)])

    content = json.dumps(metadata, separators=(",", ":")) if metadata else ""

    return create_signed_event(
        private_key_hex,
        kind=38421,
        content=content,
        tags=tags,
    )


def _confidential_version() -> int | None:
    """The routstr-confidential protocol version this node serves, or
    ``None`` when confidential mode is off (no sidecar configured)."""
    if not settings.confidential_sidecar_url:
        return None
    from ..confidential import CONFIDENTIAL_VERSION

    return CONFIDENTIAL_VERSION


def _get_tag_values(event: dict[str, Any], key: str) -> list[str]:
    tags = event.get("tags", [])
    values: list[str] = []
    for tag in tags:
        if isinstance(tag, list) and tag and tag[0] == key and len(tag) >= 2:
            values.append(tag[1])
    return values


def _get_single_tag_value(event: dict[str, Any], key: str) -> str | None:
    values = _get_tag_values(event, key)
    return values[0] if values else None


def _parse_content_json(content: str) -> dict[str, Any]:
    if not content:
        return {}
    try:
        parsed = json.loads(content)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def events_semantically_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a.get("kind") != b.get("kind"):
        return False

    if _get_single_tag_value(a, "d") != _get_single_tag_value(b, "d"):
        return False

    urls_a = set(_get_tag_values(a, "u"))
    urls_b = set(_get_tag_values(b, "u"))
    if urls_a != urls_b:
        return False

    def enclava_tags(event: dict[str, Any]) -> list[list[str]]:
        return sorted(
            tag
            for tag in event.get("tags", [])
            if tag[:1] in (["attestation"], ["enclava-node-v1"])
        )

    if enclava_tags(a) != enclava_tags(b):
        return False

    mints_a = set(_get_tag_values(a, "mint"))
    mints_b = set(_get_tag_values(b, "mint"))
    if mints_a != mints_b:
        return False

    if _get_single_tag_value(a, "version") != _get_single_tag_value(b, "version"):
        return False

    if _get_single_tag_value(a, "confidential") != _get_single_tag_value(
        b, "confidential"
    ):
        return False

    content_a = _parse_content_json(cast(str, a.get("content", "")))
    content_b = _parse_content_json(cast(str, b.get("content", "")))
    if content_a != content_b:
        return False

    return True


async def query_listing_events(
    relay_url: str,
    pubkey: str,
    provider_id: str | None = None,
    timeout: float = 30,
) -> EventQueryResult:
    """Query listings, preserving completion status before provider filtering."""
    result = await fetch_events_with_status(
        relay_url,
        kind=38421,
        author=pubkey,
        limit=10,
        timeout=timeout,
    )
    events = result.events
    if provider_id is not None:
        events = [
            event
            for event in events
            if _get_single_tag_value(event, "d") == provider_id
        ]
    return EventQueryResult(events, result.status)


def discover_onion_url_from_tor(base_dir: str = "/var/lib/tor") -> str | None:
    """Discover onion URL by reading Tor hidden service hostname files.

    Tries common paths first, then scans recursively for any 'hostname' file.
    Returns an http URL like 'http://<host>.onion' if found.
    """
    common_candidates = [
        os.path.join(base_dir, "hs", "router", "hostname"),
        os.path.join(base_dir, "hs", "ROUTER", "hostname"),
        os.path.join(base_dir, "hidden_service", "hostname"),
    ]

    for candidate in common_candidates:
        try:
            with open(candidate, "r", encoding="utf-8") as f:
                host = f.readline().strip()
            if host and host.endswith(".onion"):
                return f"http://{host}"
        except Exception:
            pass

    try:
        for root, _dirs, files in os.walk(base_dir):
            if "hostname" in files:
                path = os.path.join(root, "hostname")
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        host = f.readline().strip()
                    if host and host.endswith(".onion"):
                        return f"http://{host}"
                except Exception:
                    continue
    except Exception:
        pass

    return None


async def _determine_provider_id(public_key_hex: str, relay_urls: list[str]) -> str:
    explicit = settings.provider_id
    if explicit:
        logger.info(f"Using configured provider_id from env: {explicit}")
        return explicit

    async def query_single_relay(relay_url: str) -> list[dict[str, Any]]:
        try:
            result = await query_listing_events(relay_url, public_key_hex, None)
            return result.events if result.status != QueryStatus.FAILED else []
        except Exception:
            return []

    # Query all relays concurrently
    all_events_lists = await asyncio.gather(
        *[query_single_relay(relay_url) for relay_url in relay_urls]
    )

    latest_event: dict[str, Any] | None = None
    latest_ts = -1

    for events_list in all_events_lists:
        for ev in events_list:
            ts = int(ev.get("created_at", 0))
            if ts > latest_ts:
                latest_event = ev
                latest_ts = ts

    existing_d = _get_single_tag_value(latest_event, "d") if latest_event else None
    if existing_d:
        logger.info(f"Reusing existing provider_id from relay: {existing_d}")
        return existing_d

    fallback = public_key_hex[:12]
    logger.info(f"No existing provider_id found; using fallback: {fallback}")
    return fallback


async def resolve_provider_id_strict(public_key_hex: str, relay_urls: list[str]) -> str:
    """Resolve the coordinate durable stats are published under.

    Order: explicit ``PROVIDER_ID``, else the one signed listing ``d`` tag the
    reachable relays agree on, else ``pubkey_hex[:12]``, the same fallback the
    listing publisher announces. Real ambiguity (two coordinates, or a
    truncated page that could hide one) pauses stats for an operator choice;
    no reachable relay pauses until one answers.
    """
    explicit = settings.provider_id
    if explicit:
        if len(explicit) > 64 or any(
            unicodedata.category(char) in ("Cc", "Cs") for char in explicit
        ):
            raise ValueError("PROVIDER_ID must contain 1 to 64 printable characters")
        return explicit
    results = await asyncio.gather(
        *(query_listing_events(url, public_key_hex) for url in relay_urls),
        return_exceptions=True,
    )
    candidates: set[str] = set()
    reachable = 0
    for result in results:
        # An unreachable relay is skipped, as the listing publisher does; a
        # dead relay in the list must not disable public stats.
        if isinstance(result, BaseException) or result.status == QueryStatus.FAILED:
            continue
        reachable += 1
        if result.status == QueryStatus.TRUNCATED or len(result.events) >= 10:
            raise ValueError("Configure PROVIDER_ID when listing history is incomplete")
        for event in result.events:
            try:
                signed = Event.from_json(json.dumps(event))
                if not signed.verify() or event.get("pubkey") != public_key_hex:
                    continue
                values = _get_tag_values(event, "d")
                if event.get("kind") == 38421 and len(values) == 1 and values[0]:
                    candidates.add(values[0])
            except Exception:
                continue
    if len(candidates) > 1:
        raise ValueError(
            "Configure PROVIDER_ID to select one provider for public stats"
        )
    if candidates:
        return next(iter(candidates))
    if relay_urls and not reachable:
        # The claimed coordinate is reused without re-resolution, so a total
        # outage must not lock in the fallback over a listing it could not see.
        raise ValueError("Configure PROVIDER_ID while listing relays are unavailable")
    fallback = public_key_hex[:12]
    logger.info(f"No listing provider_id found for stats; using fallback: {fallback}")
    return fallback


async def publish_to_relay(
    relay_url: str,
    event: dict[str, Any],
    timeout: int = 30,
) -> bool:
    """
    Publish a listing event to a nostr relay via nostr library.
    """

    try:
        await send_event(relay_url, event, timeout=timeout)
        logger.debug(f"Sent listing event {event.get('id', '')} to {relay_url}")
        return True
    except Exception as e:
        logger.debug(f"Failed to publish to {relay_url}: {type(e).__name__}")
        return False


# Re-announce cadence once a provider is listed.
ANNOUNCEMENT_INTERVAL_SECONDS = 24 * 60 * 60
# Poll cadence while there is nothing to announce (no NSEC, no endpoint, ...).
DISABLED_POLL_SECONDS = 60
# How often the long re-announce sleep re-checks the configured NSEC, so a
# newly saved identity is announced promptly instead of up to 24h later.
IDENTITY_POLL_SECONDS = 30

# Shared fallback when RELAYS is unset. Every default must complete reads:
# resolve_provider_id_strict treats one FAILED relay as ambiguous identity
# history, so a relay that never sends EOSE stalls stats publication.
DEFAULT_RELAY_URLS = [
    "wss://relay.damus.io",
    "wss://relay.routstr.com",
    "wss://nos.lol",
]


def _is_unroutable_url(url: str) -> bool:
    """True for localhost/loopback/private/link-local hosts.

    Such URLs are useless to other users, and announcing them publishes a test
    or dev node to public relays (seen with ``HTTP_URL=http://127.0.0.1:8000``).
    """
    import ipaddress
    from urllib.parse import urlsplit

    host = (urlsplit(url).hostname or "").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified


# The config store delivers values as files, not as process environment.
ENCLAVA_LISTING_FILE = Path("/state/.enclava/config/ROUTSTR_ENCLAVA_LISTING")
_MAX_LISTING_BYTES = 16_384
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HTTPS_DNS_ORIGIN = re.compile(
    rf"https://(?:{_DNS_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?(?::[1-9][0-9]{{0,4}})?"
)


# Last failure reported for the Enclava listing config, so a persistently bad
# file warns once instead of on every IDENTITY_POLL_SECONDS tick (~2880/day).
_enclava_listing_failure: str | None = None


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _unique_listing_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # json.loads normally silently keeps the last of two conflicting claims.
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate key in Enclava listing config")
        obj[key] = value
    return obj


def _parse_enclava_claim(value: Any) -> EnclavaNodeClaim:
    fields = {
        "organization_id": _UUID,
        "application_id": _UUID,
        "org_keyring_sha256": _HEX64,
    }
    if (
        not isinstance(value, dict)
        or value.keys() != fields.keys()
        or any(
            not isinstance(value[k], str) or not pattern.fullmatch(value[k])
            for k, pattern in fields.items()
        )
    ):
        raise ValueError("invalid Enclava node identity")
    return EnclavaNodeClaim(**value)


def _read_enclava_origins() -> EnclavaOrigins:
    global _enclava_listing_failure
    try:
        with ENCLAVA_LISTING_FILE.open("rb") as handle:
            raw = handle.read(_MAX_LISTING_BYTES + 1)
        if len(raw) > _MAX_LISTING_BYTES:
            raise ValueError("oversized listing")
        config = json.loads(raw, object_pairs_hook=_unique_listing_keys)
        if not isinstance(config, dict) or config.keys() != {"origins"}:
            raise ValueError("expected only an origins map")
        origins = config.get("origins")
        if not isinstance(origins, dict):
            raise ValueError("expected origins map")
        claims: EnclavaOrigins = {}
        for origin, value in origins.items():
            parsed = urlsplit(origin)
            # Accept canonical DNS HTTPS origins (including an optional port),
            # not arbitrary provider paths or URLs containing credentials.
            if (
                not _HTTPS_DNS_ORIGIN.fullmatch(origin)
                or parsed.port == 443
                or _is_unroutable_url(origin)
            ):
                raise ValueError("invalid Enclava origin")
            claims[origin] = _parse_enclava_claim(value)
        _enclava_listing_failure = None
        return claims
    except FileNotFoundError:
        _enclava_listing_failure = None
        return {}
    except (OSError, ValueError, RecursionError) as error:
        # Repeat failures are expected while the file is bad or mid-write;
        # log once per distinct failure so a poll loop cannot flood the log.
        failure = f"{type(error).__name__}: {error}"
        if failure != _enclava_listing_failure:
            _enclava_listing_failure = failure
            logger.warning("Ignoring unreadable or invalid Enclava listing config")
        else:
            logger.debug("Ignoring unreadable or invalid Enclava listing config")
        return {}


def _resolve_endpoint_urls() -> list[str]:
    """Endpoints to advertise: a public HTTP URL and/or an onion URL."""
    endpoint_urls: list[str] = []

    base_url = (settings.http_url or "").strip()
    if base_url and not _is_unroutable_url(base_url):
        endpoint_urls.append(base_url)

    onion_url = (settings.onion_url or "").strip()
    if not onion_url:
        discovered = discover_onion_url_from_tor()
        if discovered:
            onion_url = discovered
            logger.info(f"Discovered onion URL via Tor volume: {onion_url}")

    if onion_url:
        if onion_url.endswith(".onion") and not (
            onion_url.startswith("http://") or onion_url.startswith("https://")
        ):
            onion_url = f"http://{onion_url}"
        endpoint_urls.append(onion_url)

    return endpoint_urls


def _resolve_relay_urls() -> list[str]:
    relay_urls = [u.strip() for u in getattr(settings, "relays", []) if u.strip()]
    return relay_urls or list(DEFAULT_RELAY_URLS)


def _resolve_mint_urls() -> list[str] | None:
    mints = [m.strip() for m in (settings.cashu_mints or []) if m.strip()]
    return mints or None


def _resolve_announced_endpoints() -> tuple[list[str], EnclavaOrigins]:
    """Endpoints and validated Enclava claims to advertise in kind 38421."""
    enclava_origins = _read_enclava_origins()
    # Normalise the trailing slash before de-duplicating: HTTP_URL
    # "https://x.com/" and the canonical attestation origin
    # "https://x.com" are the same endpoint, and publishing both would
    # leave one `u` tag without an attestation claim.
    endpoint_urls = list(
        dict.fromkeys(
            url.rstrip("/") for url in [*_resolve_endpoint_urls(), *enclava_origins]
        )
    )
    return endpoint_urls, enclava_origins


def _build_listing_event(
    private_key_hex: str,
    provider_id: str,
    endpoint_urls: list[str],
    enclava_origins: EnclavaOrigins | None = None,
) -> dict[str, Any]:
    """Sign the announcement this node currently stands for."""
    metadata = {
        "name": settings.name or "Routstr Proxy",
        "about": settings.description or "Privacy-preserving AI proxy via Nostr",
    }
    return create_listing_event(
        private_key_hex=private_key_hex,
        provider_id=provider_id,
        endpoint_urls=endpoint_urls,
        mint_urls=_resolve_mint_urls(),
        version=get_app_version(),
        metadata=metadata,
        confidential=_confidential_version(),
        enclava_origins=enclava_origins,
    )


class ListingUnavailableError(ValueError):
    """The node cannot safely build an announcement (no identity, endpoint, or coordinate)."""


REBROADCAST_TIMEOUT_SECONDS = 15


async def rebroadcast_listing() -> dict[str, Any]:
    """Sign and publish the provider announcement to every relay right now.

    Unlike the background loop this never skips a relay because a matching
    event is already there: the operator asked for a rebroadcast, typically
    because the listing went missing from a relay (or from clients' view).
    The event is freshly signed with the same ``d`` tag, so it replaces the
    previous announcement rather than adding a second provider.
    """
    nsec = (settings.nsec or "").strip()
    if not nsec:
        raise ListingUnavailableError(
            "No Nostr private key (nsec) is configured for this node"
        )
    keypair = nsec_to_keypair(nsec)
    if not keypair:
        raise ListingUnavailableError("The configured nsec is invalid")
    private_key_hex, public_key_hex = keypair

    endpoint_urls, enclava_origins = _resolve_announced_endpoints()
    if not endpoint_urls:
        raise ListingUnavailableError(
            "No public endpoint to announce: set HTTP URL or Onion URL"
        )

    relay_urls = _resolve_relay_urls()
    try:
        provider_id = await resolve_provider_id_strict(public_key_hex, relay_urls)
    except ValueError as e:
        raise ListingUnavailableError(str(e)) from e
    event = _build_listing_event(
        private_key_hex,
        provider_id,
        endpoint_urls,
        enclava_origins=enclava_origins,
    )

    results = await asyncio.gather(
        *(
            publish_to_relay(url, event, timeout=REBROADCAST_TIMEOUT_SECONDS)
            for url in relay_urls
        )
    )
    relays = [{"url": url, "ok": ok} for url, ok in zip(relay_urls, results)]
    published = sum(1 for ok in results if ok)
    logger.info(
        f"Rebroadcast listing announcement {event['id']} to "
        f"{published}/{len(relay_urls)} relays"
    )
    return {
        "event_id": event["id"],
        "pubkey": public_key_hex,
        "provider_id": provider_id,
        "published": published,
        "total": len(relay_urls),
        "relays": relays,
    }


async def _sleep_until_next_announcement(
    seconds: float,
    parsed_nsec: str | None,
    enclava_origins: EnclavaOrigins | None = None,
) -> None:
    """Wake early on a changed NSEC or a changed Enclava node identity mapping.

    Without the early wake, a node runner who replaces the NSEC in the admin UI
    would wait out the whole re-announce interval before the new identity (and,
    with it, the new ``d`` tag and npub) is announced.
    """
    remaining = float(seconds)
    while remaining > 0:
        if (settings.nsec or "").strip() != (parsed_nsec or ""):
            return
        if enclava_origins is not None and _read_enclava_origins() != enclava_origins:
            return
        chunk = min(float(IDENTITY_POLL_SECONDS), remaining)
        await asyncio.sleep(chunk)
        remaining -= chunk


async def announce_provider() -> None:
    """Background task announcing this Routstr provider to Nostr relays.

    Started unconditionally at boot: while the node has no NSEC the task idles
    and re-checks, so an identity configured later through the admin UI is
    picked up (and announced) without a restart. The identity, endpoints, mints
    and relays are all re-read every iteration, mirroring
    ``publish_usage_analytics``.
    """
    parsed_nsec: str | None = None
    private_key_hex: str | None = None
    public_key_hex: str | None = None
    provider_id: str | None = None
    warned_missing_nsec = False

    # Backoff state is deliberately long-lived: it has to survive an idle poll,
    # a full re-announce cycle and an identity change, otherwise a failing relay
    # would be retried at full rate on every pass.
    backoff_base = 5.0
    backoff_max = 900.0
    backoff_jitter_ratio = 0.2
    relay_next_allowed: dict[str, float] = {}
    relay_current_delay: dict[str, float] = {}

    def _should_skip(relay: str) -> bool:
        return time.time() < relay_next_allowed.get(relay, 0.0)

    def _register_success(relay: str) -> None:
        relay_current_delay[relay] = 0.0
        relay_next_allowed[relay] = time.time()

    def _register_failure(relay: str) -> None:
        previous = relay_current_delay.get(relay, 0.0)
        delay = backoff_base if previous <= 0.0 else min(backoff_max, previous * 2.0)
        jitter = delay * backoff_jitter_ratio * (2.0 * random.random() - 1.0)
        scheduled = time.time() + max(0.0, delay + jitter)
        relay_current_delay[relay] = delay
        relay_next_allowed[relay] = scheduled
        logger.debug(
            f"Backoff: {relay} delay={delay:.1f}s jitter={jitter:.1f}s next={int(scheduled)}"
        )

    while True:
        try:
            nsec = (settings.nsec or "").strip()

            if not nsec:
                if not warned_missing_nsec:
                    logger.info(
                        "Nostr private key not configured (NSEC); waiting for one "
                        "to be set before announcing this provider"
                    )
                    warned_missing_nsec = True
                parsed_nsec = None
                await asyncio.sleep(DISABLED_POLL_SECONDS)
                continue

            # Re-derive the identity whenever the configured NSEC changes, so a
            # key saved (or replaced) through the admin UI takes effect live.
            if nsec != parsed_nsec:
                keypair = nsec_to_keypair(nsec)
                if not keypair:
                    logger.error(
                        "Invalid NSEC; waiting for a valid one before announcing"
                    )
                    parsed_nsec = None
                    await asyncio.sleep(DISABLED_POLL_SECONDS)
                    continue
                private_key_hex, public_key_hex = keypair
                parsed_nsec = nsec
                provider_id = None
                warned_missing_nsec = False
                logger.info(f"Using Nostr pubkey: {public_key_hex}")

            if private_key_hex is None or public_key_hex is None:
                await asyncio.sleep(DISABLED_POLL_SECONDS)
                continue

            endpoint_urls, enclava_origins = _resolve_announced_endpoints()
            if not endpoint_urls:
                logger.warning(
                    "No valid endpoints configured (HTTP_URL/ONION_URL). "
                    "Skipping listing publish until one is set."
                )
                await asyncio.sleep(DISABLED_POLL_SECONDS)
                continue

            relay_urls = _resolve_relay_urls()

            if provider_id is None:
                provider_id = await _determine_provider_id(public_key_hex, relay_urls)
                logger.info(f"Using provider_id: {provider_id}")

            candidate_event = _build_listing_event(
                private_key_hex,
                provider_id,
                endpoint_urls,
                enclava_origins=enclava_origins,
            )

            # Fetch existing events for this provider_id
            existing_events: list[dict[str, Any]] = []
            unread_relays: set[str] = set()
            for relay_url in relay_urls:
                if _should_skip(relay_url):
                    logger.debug(f"Skipping {relay_url} due to backoff")
                    continue
                result = await query_listing_events(
                    relay_url, public_key_hex, provider_id
                )
                # Announcements need matching events, not proof that no other
                # coordinate exists: a truncated successful page is usable.
                if result.status != QueryStatus.FAILED:
                    _register_success(relay_url)
                    existing_events.extend(result.events)
                else:
                    # Write-only or read-limited relays still take the listing;
                    # only a failed publish backs a relay off.
                    unread_relays.add(relay_url)

            found_any = len(existing_events) > 0
            all_match = found_any and all(
                events_semantically_equal(ev, candidate_event) for ev in existing_events
            )

            if all_match and not unread_relays:
                logger.debug(
                    "Matching listing announcement already present; skipping publish"
                )
            else:
                logger.debug(
                    "No matching listing announcement found or differences "
                    "detected; publishing update"
                )
                publish_relays = (
                    [relay for relay in relay_urls if relay in unread_relays]
                    if all_match
                    else relay_urls
                )
                success_count = 0
                for relay_url in publish_relays:
                    if _should_skip(relay_url):
                        logger.debug(f"Skipping publish to {relay_url} due to backoff")
                        continue
                    if await publish_to_relay(relay_url, candidate_event):
                        _register_success(relay_url)
                        success_count += 1
                    else:
                        _register_failure(relay_url)
                logger.info(
                    "Published listing announcement to "
                    f"{success_count}/{len(publish_relays)} relays"
                )

            # Re-announce periodically; also detect identity or node-claim updates.
            await _sleep_until_next_announcement(
                ANNOUNCEMENT_INTERVAL_SECONDS, parsed_nsec, enclava_origins
            )

        except asyncio.CancelledError:
            logger.info("Listing announcement task cancelled")
            break
        except Exception as e:
            logger.debug(f"Error in listing announcement loop: {type(e).__name__}")
            await asyncio.sleep(DISABLED_POLL_SECONDS)
