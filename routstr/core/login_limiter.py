"""Per-worker cooldowns for admin logins with a known client address."""

import ipaddress
import math
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from starlette.datastructures import Address

FREE_ATTEMPTS = 5
BASE_LOCKOUT_SECONDS = 2
MAX_LOCKOUT_SECONDS = 300
FAILURE_MEMORY_SECONDS = 3600
MAX_TRACKED_ADDRESSES = 10_000


def login_source_mode() -> Literal["direct", "proxy"] | None:
    # Uvicorn trusts loopback by default. Only an explicit empty list declares
    # direct connections; an unset value tells us nothing about the topology.
    allowed = os.getenv("FORWARDED_ALLOW_IPS")
    if allowed == "":
        return "direct"
    if not allowed or not allowed.strip() or "*" in allowed:
        return None
    return "proxy"


def client_key(client: Address | None) -> str | None:
    mode = login_source_mode()
    if client is None or mode is None:
        return None
    # Uvicorn sets port 0 when it replaces the peer with a forwarded address.
    # Otherwise this could be the proxy itself. Never parse X-Forwarded-For here.
    if mode == "proxy" and client.port != 0:
        return None
    try:
        ip = ipaddress.ip_address(client.host)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((ip, 64), strict=False))
    return str(ip)


@dataclass
class _Failures:
    count: int = 0
    last_failure: float = 0.0
    delay: int = 0


class LoginLimiter:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_tracked: int = MAX_TRACKED_ADDRESSES,
    ) -> None:
        self._clock = clock
        self._max_tracked = max_tracked
        self._failures: OrderedDict[str, _Failures] = OrderedDict()

    def retry_after(self, key: str | None) -> int | None:
        if key is None:
            return None
        entry = self._failures.get(key)
        if entry is None:
            return None
        remaining = entry.last_failure + entry.delay - self._clock()
        return math.ceil(remaining) if remaining > 0 else None

    def record_result(self, key: str | None, success: bool) -> None:
        if key is None:
            return
        entry = self._failures.pop(key, None)
        if success:
            return
        now = self._clock()
        if entry is None or now - entry.last_failure >= FAILURE_MEMORY_SECONDS:
            entry = _Failures()
        entry.count += 1
        entry.last_failure = now
        if entry.count >= FREE_ATTEMPTS:
            delay = BASE_LOCKOUT_SECONDS if not entry.delay else 2 * entry.delay
            entry.delay = min(delay, MAX_LOCKOUT_SECONDS)
        self._failures[key] = entry
        if len(self._failures) > self._max_tracked:
            self._failures.popitem(last=False)
