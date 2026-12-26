"""Confidential-upstream websocket proxies (node side), protocol v3.

* ``GET /v1/confidential/ws?session_id=<uuid>&v=3``: the control and
  TLS-record channel of one **connection** (one two-party handshake with the
  provider) to the cu-sidecar. A socket of another version is told to upgrade
  (426 ``upgrade_required``) and closed.

  The first client frame must be ``setup`` (within ``SETUP_TIMEOUT_S``):
  ``{v: 3, http: "2" | "1.1", nonce_c, armed, auth, offer_sig}``. It names
  the connection only. The node checks that the sidecar serves the framing,
  that ``offer_sig`` names an offer it signed and remembers (which then
  stays remembered while the connection lives), that the credential
  (``auth``: an ``sk-`` key or a Cashu token) has funds, and reserves that
  offer's connection deposit; only then it dials the sidecar and forwards
  the setup *without* ``auth``/``offer_sig``.

  Each ``request`` frame carries what is billed (``n``, the kind, model and
  ``max_tokens`` or variant and count, ``auth``, ``offer_sig``, the accepted
  fees). The node validates it, freezes the rates of the offer it names and
  reserves (``reserve`` / ``reserve_image``), then forwards it without the
  credential, the offer signature and the fees. A request it or the sidecar
  does not accept is answered with ``request_refused``: nothing is held for
  it and the connection stays. Framing ``"2"`` carries many requests, one
  after another; framing ``"1.1"`` exactly one, sent before the ClientHello.
  A first-use Cashu credential waits at most ``WALLET_LOCK_TIMEOUT_S`` for
  the wallet lock; past it the setup or the request is refused with 503
  ``wallet_busy``, which a client may retry.

  Of the sidecar's frames the node intercepts:

  - ``ready``: adds the node's Nostr key, the ``/zk`` token and the deposit
    it reserved (the sidecar's offer is dropped: the node-signed one is the
    only one);
  - ``request_ok``: adds ``reserved_msats``, what the request in flight
    holds (the most it can be charged; its receipt carries the same value);
  - ``body_released``: the provider now has the complete request;
  - ``attestation``: re-signed with the node's key;
  - ``usage``: the verified usage, error status or flat image settlement of
    the request in flight; the node settles it and returns a signed receipt.
    The connection's first settlement releases the deposit and carries the
    session fee;
  - ``closed`` / ``error``: the sidecar's last frame, sent on as the
    connection's last frame with the deposit's signed outcome when the
    deposit was not released by a settlement (``_h2_deposit_verdict``).

  A request in flight when the connection ends is released if the provider
  never received it complete (less the abandon fee once the sidecar accepted
  it, unless the deposit is charged for it or the provider or the sidecar
  failed; less the session fee if the provider answered and closed first)
  and charged in full otherwise (the client withheld its disclosure). The
  node closes a connection with no request in flight for the offer's
  ``idle_timeout_s``. The rules are PROTOCOL-V3.md §12.10.

* ``GET /v1/confidential/zk?proof=<name>&sid=<sid>&zk_token=<token>``
  (``session_id=<sid>`` is accepted in place of ``sid``):
  a byte proxy (``twopc``: the two-party key schedule; ``zkchan``: the
  connection's long-lived proof channel, which carries π_NK, π_WIN and π_C3S;
  ``pi_nk``, ``pi_win``, ``pi_c3s``: one proof). Only the sid of a live
  connection on this process (announced by the sidecar's ``ready``), with
  the token the node added to that ``ready``, is admitted, so the node must
  run as a single worker process.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import stat
import sys
import tempfile
import time
from collections.abc import Callable
from typing import Any, TypeGuard

import websockets
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy.exc import SQLAlchemyError

from .confidential import (
    FRAMINGS,
    IMAGE_MAX_COUNT,
    PROVIDER_REFUSAL_STATUSES,
    REFUSAL_FRAMES,
    SIDECAR_IDLE_MARGIN_S,
    UNBILLED_ERROR_STATUSES,
    UPGRADE_REQUIRED,
    Billing,
    BillingError,
    OfferRefused,
    billed_rates,
    cached_sidecar_offer,
    canonical_json,
    charge_fee,
    charge_reservation,
    check_credential,
    check_request_offer,
    flat_cost,
    h2_block,
    h2_kinds,
    images_endpoint,
    node_pubkey_hex,
    pin_offer,
    pricing_fields,
    refresh_offer_for_request,
    release,
    reserve,
    reserve_deposit,
    reserve_image,
    settle,
    settle_cost,
    settle_flat,
    sidecar_framings,
    sidecar_headers,
    sidecar_idle_secs,
    sidecar_last_fetch_failed,
    sign_payload,
    to_ws_url,
    unpin_offer,
)
from .core import get_logger
from .core.lifecycle import RequestLifetime, request_lifetime
from .core.settings import settings
from .core.shutdown import node_stopping

logger = get_logger(__name__)

confidential_ws_router = APIRouter()

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
# The zk route is keyed by the protocol sid (a 32-byte hex digest).
_SID_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
# Protocol v3 only: ``pi_win`` proves the client's records (v2's pi_c2s and
# v1's pi_c1/pi_n/pi_c2/pi_c3 are gone).
_PROOF_RE = re.compile(r"^(twopc|zkchan|pi_nk|pi_c3s|pi_win)$")
# The proof/2PC channel carries mux frames of at most 1 MiB; the session
# channel carries TLS records (≤ 16.6 KiB each), which a client may batch, at
# most a whole declared body (8 MiB).
_WS_MAX_SIZE = 64 << 20
_SESSION_WS_MAX_SIZE = 12 << 20

# Limits: concurrent sessions per process (counted once the setup's
# reservation is held), time to the setup frame (clients send it as soon as
# the socket opens), a session's lifetime until the final body record is
# released (counted from the WebSocket accept), the window after that release
# for the response and the usage disclosure, and the largest request body a
# setup may declare. ``CU_TEST_MAX_SESSIONS`` lowers the session limit for
# the node gate's eviction cases (a test hook, as the sidecar's ``CU_TEST_*``;
# never set it in production).
MAX_SESSIONS = max(1, min(32, int(os.environ.get("CU_TEST_MAX_SESSIONS") or 32)))
SETUP_TIMEOUT_S = 10.0
SESSION_TIMEOUT_S = 600.0
POST_RELEASE_TIMEOUT_S = 600.0
MAX_BODY_LEN = 8 << 20
# The setup frame is parsed before any credential is checked: anything larger
# than a setup with a large Cashu token is refused unparsed. (uvicorn's
# ``--ws-max-size`` bounds what reaches the node at all.)
MAX_SETUP_TEXT = 256 << 10
# How long a session cut off at its time limit waits, after closing the
# sidecar connection, for the sidecar's last frames (a ``body_released`` or
# a usage already on its way), so the final charge sees its real state.
SIDECAR_DRAIN_S = 5.0
# Time after the session limit for the final settlement or abort to finish.
# The reservation's lease covers both phases plus this, whatever
# MAX_REQUEST_LIFETIME_SECONDS is: a lease that lapsed mid-session would let
# the stale-reservation sweeper release it, and the final charge would fail.
SETTLE_GRACE_S = 60.0
# Connections whose setup is not reserved yet (waiting for the frame, or the
# reservation in progress) are pending: they never take a session slot. The
# pool is large, each address (IPv6: its /64) holds at most a few
# (``settings.confidential_max_pending_per_ip``), and a full
# pool or address share evicts the oldest connection still waiting for its
# setup, so idle sockets cannot keep a credentialed setup out.
MAX_PENDING = 1024
# How long, summed over a request, the node may wait for the client to take the
# frames of its answer before a lost sidecar no longer returns the request's
# reservation (``_sidecar_failed_alone``).
CLIENT_SLOW_S = 5.0
# Concurrent /zk proxies per session (the sidecar's own limit) and per
# process. The per-session limit is enforced here too, so one session cannot
# hold the process-wide slots other sessions' proof channels need.
MAX_ZK_CONNS_PER_SESSION = 6
MAX_ZK_CONNS = MAX_SESSIONS * MAX_ZK_CONNS_PER_SESSION
# Longest a /zk proxy may stay open; it normally closes with its session.
_ZK_PROXY_CAP_S = SESSION_TIMEOUT_S + POST_RELEASE_TIMEOUT_S + SETTLE_GRACE_S
# The setup fields the sidecar is sent (``escrow`` is set by the node; for an
# image session also ``kind``, ``count`` and the node-rendered ``suffix``).
_SETUP_KINDS = ("chat", "images")
# Connections (protocol v3). What a setup must not name
# (it belongs to the requests), what of a ``request`` the sidecar is sent,
# how long past the sidecar's own idle limit the node waits before it ends an
# idle connection itself, and the sidecar's limit on a connection's age (a
# backstop for the connection's proof channels here).
_H2_SETUP_FORBIDDEN = (
    "kind",
    "model",
    "max_tokens",
    "len",
    "body_len",
    "suffix",
    "count",
    "variant",
    "session_fee_msat",
    "abandon_fee_msat",
)
_H2_REQUEST_FIELDS = ("type", "n", "kind", "model", "max_tokens", "body_len", "suffix")
# An image request: the sidecar gets the count and the suffix the node
# rendered from its own signed offer (never one the client sent).
_H2_IMAGE_REQUEST_FIELDS = ("type", "n", "model", "body_len")
H2_CONN_MAX_S = 3600.0
# Why a connection's deposit was released although no request of it reached
# the provider: the failure was the node's, the sidecar's or the provider's.
# The sidecar names its own in an ``error`` frame's ``fault``.
_H2_SIDECAR_FAULTS = {"upstream": "provider_unreachable", "node": "sidecar_failure"}

_active_sessions = 0
_active_zk = 0
# Pending connections, oldest first (pool-wide and per address bucket).
_pending: dict["SessionState", str] = {}
_pending_by_addr: dict[str, dict["SessionState", None]] = {}
# Protocol sids of this process's live sessions (from the sidecar's ``ready``
# until the session ends): only these may open a /zk proxy.
_live_sids: dict[str, "SessionState"] = {}
# Unused sessions per client address bucket: counted from the reservation
# until the sidecar reports a request's ``body_released`` (the provider has a
# complete request) or the session ends.
_unused_by_ip: dict[str, int] = {}
# Sessions holding a slot per client address bucket (used or not), and the
# slot holders themselves (the candidates for eviction).
_active_by_ip: dict[str, int] = {}
_slot_holders: dict["SessionState", None] = {}
# How long a setup waits for an evicted connection to let go of its sidecar
# session before it dials (the sidecar has its own session limit).
EVICT_WAIT_S = 5.0
# An unused connection past ``confidential_evict_unused_after_s`` is still
# not evicted while its setup or a request is under way (§8.4): a request is
# queued, being reserved or in flight; its handshake runs (the ClientHello
# was relayed, ``head_written`` not reached, for at most HANDSHAKE_GRACE_S);
# its 2PC or proof channel moved a byte in the last ZK_QUIET_S while the
# connection is younger than the sidecar's 2PC limit (TWOPC_LIMIT_S). The
# handshake and 2PC protections are bounded, so moving bytes cannot keep an
# unused connection out of reach. After ``head_written`` the connection is
# safe for HEAD_GRACE_S more: in framing "2" the client sends its first
# ``request`` only once it has read the provider's SETTINGS, and the
# provider credential has just been used for it.
HANDSHAKE_GRACE_S = 60.0
HEAD_GRACE_S = 15.0
ZK_QUIET_S = 15.0
TWOPC_LIMIT_S = 180.0
# Bounds on the setup steps that can be abandoned without a side effect, so
# that a setup ends in ``ready`` or a refusal in finite time: reading the
# sidecar's offer (its fetch has a per-phase HTTP timeout, not a total one),
# claiming a session slot (each eviction waits up to EVICT_WAIT_S, and a
# concurrent setup may take the freed slot first) and sending the setup to
# the sidecar (its dial has ``open_timeout``). The credential check and the
# deposit are not cut off: a Cashu redemption that has the wallet lock must
# finish; the wait for that lock is bounded (``WALLET_LOCK_TIMEOUT_S`` in
# ``confidential``) and the mint calls have their own deadlines.
SIDECAR_OFFER_WAIT_S = 5.0
SLOT_WAIT_S = 2 * EVICT_WAIT_S + 1.0
SIDECAR_SEND_S = 10.0
# Requests the node or the sidecar may refuse in a row on one connection
# (``request_refused``): each costs a credential check and a reservation
# attempt and holds nothing, so a client could repeat them for nothing. The
# next refusal ends the connection (``error`` 429); an accepted request
# starts the count again.
MAX_REFUSED_IN_A_ROW = 8


# The open lock file that marks this process as the node's only worker.
_worker_lock_fd: int | None = None


def _configured_workers(
    argv: list[str], env: dict[str, str], gunicorn: bool = False
) -> int:
    """The worker count named by the launcher's arguments or environment
    (uvicorn ``--workers``/``WEB_CONCURRENCY``, gunicorn ``-w``/``--workers``,
    also as ``-w4``/``-w=4`` and in ``GUNICORN_CMD_ARGS``)."""
    found = [env.get("WEB_CONCURRENCY", "")]
    gunicorn = (
        gunicorn
        or "gunicorn" in (argv[0] if argv else "")
        or "gunicorn" in env.get("SERVER_SOFTWARE", "")
    )
    args = argv[1:] + env.get("GUNICORN_CMD_ARGS", "").split()
    for i, arg in enumerate(args):
        if arg.startswith("--workers="):
            found.append(arg.split("=", 1)[1])
        elif arg == "--workers" or (arg == "-w" and gunicorn):
            found.append(args[i + 1] if i + 1 < len(args) else "")
        elif gunicorn and arg.startswith("-w"):
            found.append(arg[2:].removeprefix("="))
    counts = [int(v) for v in found if v.strip().isdigit()]
    return max(counts, default=1)


def _private_lock_dir() -> str:
    """A directory only this user can write, for the worker lock.

    A lock file in a shared temporary directory could be created first (or
    swapped for a symlink) by another local account: it could then keep the
    node from starting, or let a second process pass the guard."""
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    path = os.path.join(base, f"routstr-confidential-{os.getuid()}")
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise RuntimeError(
            f"{path} is not a private directory of this user (a directory, "
            "owned by it, mode 0700); remove it or point TMPDIR elsewhere"
        )
    return path


def claim_single_worker(database_url: str) -> None:
    """Fail closed unless this is the node's only worker process.

    Signed offers, live sessions and the /zk admission are per process, so a
    second worker would refuse other workers' offers and proof channels and
    double every limit. A launcher that names more than one worker is refused,
    and an exclusive lock (per sidecar and database) catches any other
    process of the same node on this host. Raises ``RuntimeError``.
    """
    global _worker_lock_fd
    workers = _configured_workers(
        sys.argv, dict(os.environ), gunicorn="gunicorn" in sys.modules
    )
    if workers > 1:
        raise RuntimeError(
            f"confidential mode needs a single worker process, but {workers} "
            "are configured (--workers / WEB_CONCURRENCY); run one worker or "
            "unset CONFIDENTIAL_SIDECAR_URL"
        )
    if _worker_lock_fd is not None:
        return
    try:
        import fcntl
    except ImportError:  # not POSIX: only the launcher check applies
        return
    key = f"{settings.confidential_sidecar_url}\n{database_url}".encode()
    path = os.path.join(
        _private_lock_dir(), f"{hashlib.sha256(key).hexdigest()[:16]}.lock"
    )
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise RuntimeError(f"cannot open the worker lock {path}: {e}") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise RuntimeError(
            "confidential mode needs a single worker process, but another "
            f"process of this node holds {path}; run one worker"
        ) from None
    _worker_lock_fd = fd


def _sidecar_ws_url(path: str, query: str) -> str:
    base = to_ws_url(settings.confidential_sidecar_url.rstrip("/"))
    return f"{base}{path}?{query}"


def _short(sid: str | None) -> str:
    return (sid or "")[:12]


class SessionState:
    def __init__(self) -> None:
        self.billing: Billing | None = None
        # The client's address bucket (``_address_bucket``).
        self.addr_key = "unknown"
        # Client address bucket counted in ``_unused_by_ip`` until the session
        # is used (its first ``body_released``).
        self.unused_ip: str | None = None
        # Pending (in ``_pending``) until the setup is reserved or fails; only
        # a connection still waiting for its setup frame may be evicted.
        self.awaiting_setup = True
        self.evicted = asyncio.Event()
        # Holds one of the MAX_SESSIONS slots.
        self.counted = False
        self.sid: str | None = None
        self.body_released = False
        # Loop time of ``body_released``: starts the post-release window.
        self.released_at: float | None = None
        # The sidecar accepted the setup (``ready``): from here on the node is
        # doing the session's 2PC work and an abandoned session keeps its fee.
        self.engaged = False
        # Set once the reservation is charged or released; ``lock`` makes
        # settlement and abort handling finalize it exactly once.
        self.finalized = False
        self.lock = asyncio.Lock()
        self.attestation_hash = ""
        # Set when the session ends: its /zk proxies close with it.
        self.ended = asyncio.Event()
        # Admits this session's /zk channels, together with the sid. Only the
        # client gets it (in ``ready``); unlike the sid it is in no receipt or
        # attestation, so a shared receipt or log line cannot open a channel.
        self.zk_token = secrets.token_hex(32)
        # Open /zk proxies of this session (``MAX_ZK_CONNS_PER_SESSION``).
        self.zk_open = 0
        # A connection carries requests, one at a time. The
        # fields above that describe a reservation (``billing``,
        # ``body_released``, ``released_at``, ``engaged``,
        # ``finalized``, ``attestation_hash``) then describe the request in
        # flight, and ``billing`` is ``None`` between requests.
        # The framing of the inner connection (``setup.http``): "2" or "1.1".
        self.framing = "2"
        # The signed offer the connection was opened on (kept remembered
        # while the connection lives), and its terms.
        self.offer_sig: str | None = None
        self.offer_terms: Any = None
        # Number of the last request forwarded to the sidecar, and how many
        # were settled with a receipt.
        self.h2_n = 0
        self.h2_settled = 0
        # ``request`` frames from the client pump, each with the future that
        # receives the frame to forward (``None``: refused).
        self.h2_requests: asyncio.Queue[tuple[Any, asyncio.Future[str | None]]] = (
            asyncio.Queue()
        )
        # Loop times: the request in flight was reserved; the connection
        # became idle (``head_written`` or the last settlement).
        self.h2_request_at = 0.0
        # The sidecar accepted it (``request_ok``, which the client is sent):
        # the client's time for its next step counts from here.
        self.h2_request_ok_at: float | None = None
        # How long sends to the client have waited for it since the request in
        # flight was reserved, and when a send still waiting began.
        self.h2_client_wait = 0.0
        self.h2_send_began: float | None = None
        # The node itself failed the sidecar's socket (its keepalive ran out, a
        # frame above the size limit); the sidecar did not end it.
        self.h2_sidecar_cut = False
        self.h2_idle_since: float | None = None
        # Where the idle time counts from: the last settlement, or for the
        # connection's first idle time the provider's first byte (the head
        # may have gone out later: ``head_written.since_answer_ms``).
        self.h2_idle_from: float | None = None
        # The sidecar's idle limit for the connection (the offer's ``h2`` block).
        self.h2_idle_secs = 300.0
        # The lifetime the request in flight's reservation lease was taken on.
        self.h2_lifetime: RequestLifetime | None = None
        # The lifetime the connection deposit's lease was taken on.
        self.h2_deposit_lifetime: RequestLifetime | None = None
        # A settlement of the request in flight, while it runs.
        self.h2_settling: asyncio.Future[None] | None = None
        # Set by the sidecar pump when the session's deadline moved
        # (``head_written``, ``body_released``, a settlement).
        self.h2_moved = asyncio.Event()
        # Seconds without a request in flight after which the node closes the
        # connection (the signed offer's ``h2.idle_timeout_s``).
        self.h2_idle_timeout = 120.0
        # The connection deposit: reserved at the setup, released when the
        # first request reaches settlement, charged if the connection ends
        # without one (``_h2_deposit_verdict``). ``None`` once finalized, or
        # when the offer asks for none.
        self.h2_deposit: Billing | None = None
        self.h2_deposit_msat = 0
        # The sidecar accepted the setup (``ready``): the node garbles from here.
        self.h2_ready = False
        # The sidecar's last frame was ``error`` or ``closed`` (an end it
        # explained), and the reason of a ``closed``.
        self.h2_terminal = False
        self.h2_closed_reason: str | None = None
        self.h2_last_frame: dict[str, Any] | None = None
        # A failure of the sidecar or the provider (``provider_unreachable``,
        # ``sidecar_failure``, ``provider_closed``): not the client's doing.
        # It decides a request still open (released in full) and the deposit.
        self.h2_fault: str | None = None
        # A settlement's billing write failed (or a usage came without an
        # attestation): the node's own failure.
        self.h2_node_failed = False
        # The node refused a request of this connection with a 5xx for a
        # failure of its own (``SetupError.node_fault``) and has accepted
        # none since (cleared by the next ``request_ok``).
        self.h2_refused_5xx = False
        # The outcome of a deposit released because the setup failed after
        # it was reserved (no slot, the sidecar unreachable).
        self.h2_setup_deposit: dict[str, Any] | None = None
        # The sidecar's socket ended (as opposed to the client's), and the
        # client pump ended (the client left or was cut off; it closes the
        # sidecar's socket on its way out).
        self.h2_sidecar_gone = False
        self.h2_client_gone = False
        # Why the node could not settle the request in flight
        # (``settlement_failed``, ``unattested``): its reservation is
        # finalized for that, also when only a later attempt succeeds.
        self.h2_failed: str | None = None
        # The node's own stop ends the connection (§12.10 row 14).
        self.h2_stopping = False
        # The node's own last frame after a failure of its own (a settlement
        # that could not be written): the session task sends it, with the
        # deposit's outcome, and ends the connection.
        self.h2_node_error: dict[str, Any] | None = None
        # The longest a framing-"2" connection lives (the offer's
        # ``h2.max_lifetime_s``): the backstop of its proof channels.
        self.h2_max_lifetime = H2_CONN_MAX_S
        # A newer setup needed this connection's slot (``_evict_for_slot``): an idle
        # used one, or an unused one past the minimum age (``_unused_victim``).
        self.h2_evicted = False
        # Loop times for the eviction of unused connections: the slot was
        # claimed (the connection's age); the client's first record before
        # ``head_written`` was relayed (the ClientHello: the handshake runs);
        # the connection's 2PC or proof channel last moved a byte.
        self.h2_slot_at: float | None = None
        self.h2_hello_at: float | None = None
        self.zk_active_at: float | None = None
        # A ``request`` is being validated and reserved (``_h2_reserve``).
        self.h2_reserving = False
        # The request in flight was finalized without a receipt: its signed
        # outcome goes on the connection's last frame (§12.10).
        self.h2_unsettled: dict[str, Any] | None = None
        # The deposit was charged for the request in flight (row 9): the
        # request's reservation is released in full.
        self.h2_deposit_for_request = False
        # An unused connection evicted under slot pressure: how many evictable
        # unused connections its address held then (``_evict_for_slot``; its
        # deposit is charged whatever the number).
        self.h2_evict_unused_at = 0
        # Requests refused in a row on this connection (``MAX_REFUSED_IN_A_ROW``).
        self.h2_refused = 0


class SetupError(Exception):
    # A refused ``request`` leaves the connection usable (``request_refused``)
    # unless it is a protocol violation (``fatal``).
    fatal = False
    # Refused on the credential the request named (``BillingError.credential``).
    credential = False
    # A failure of the node's own reservation path (``BillingError.node_fault``):
    # the only refusal of a request that returns the deposit (row 6).
    node_fault = False

    def __init__(self, status: int, reason: str, detail: Any = None) -> None:
        super().__init__(reason)
        self.status = status
        self.detail = detail if detail is not None else reason


class ProtocolError(SetupError):
    """A ``request`` that breaks the protocol (a wrong ``n``, a second request
    in flight): it ends the connection."""

    fatal = True


def _error_frame(status: int, reason: str, detail: Any = None) -> dict[str, Any]:
    return {
        "type": "error",
        "status": status,
        "reason": reason,
        "detail": detail if detail is not None else reason,
    }


async def _send_error(
    websocket: WebSocket, status: int, reason: str, detail: Any = None
) -> None:
    try:
        await websocket.send_text(json.dumps(_error_frame(status, reason, detail)))
    except Exception:
        pass


def _node_error(
    state: "SessionState",
    status: int,
    reason: str,
    detail: Any = None,
    *,
    node_fault: bool = True,
) -> None:
    """The node ends the connection: its ``error`` frame becomes the
    connection's last frame (sent by the session task, with the deposit's
    outcome). ``node_fault``: the node itself failed (``fault: "node"``);
    false when the node ends it for the client's doing."""
    frame = _error_frame(status, reason, detail)
    if node_fault:
        frame["fault"] = "node"
    state.h2_node_error = state.h2_node_error or frame
    state.h2_moved.set()


async def _upgrade_required(websocket: WebSocket) -> None:
    try:
        await websocket.send_text(json.dumps(UPGRADE_REQUIRED))
    except Exception:
        pass
    await _close(websocket, 1008, "upgrade_required")


async def _close(ws: Any, code: int = 1008, reason: str = "") -> None:
    try:
        await ws.close(code=code, reason=reason[:120])
    except Exception:
        pass


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_billing_fields(msg: dict[str, Any], what: str) -> None:
    """``offer_sig``, ``auth`` and the accepted fees of a setup or request."""
    offer_sig = msg.get("offer_sig")
    if not isinstance(offer_sig, str) or not _HEX_RE.fullmatch(offer_sig):
        raise SetupError(
            400, f"{what}.offer_sig must be the hex signature of the verified offer"
        )
    if not isinstance(msg.get("auth", ""), str):
        raise SetupError(400, f"{what}.auth must be a string")
    for name in ("session_fee_msat", "abandon_fee_msat"):
        fee = msg.get(name)
        if fee is not None and (not _is_int(fee) or fee < 0):
            raise SetupError(400, f"{what}.{name} must be a non-negative integer")


def validate_h2_setup(msg: Any) -> None:
    """Shape checks on a setup: the connection only (``v``, the framing), no
    request terms and no fees (both belong to its requests)."""
    if not isinstance(msg, dict) or msg.get("type") != "setup":
        raise SetupError(400, "the first frame must be setup")
    http = msg.get("http")
    if not isinstance(http, str) or http not in FRAMINGS:
        raise SetupError(400, 'setup.http must be "2" or "1.1"')
    named = [k for k in _H2_SETUP_FORBIDDEN if k in msg]
    if named:
        raise SetupError(
            400,
            f"a setup names no {', '.join(named)}: "
            "request terms belong to its requests",
        )
    nonce_c = msg.get("nonce_c")
    if not isinstance(nonce_c, str) or not _SID_RE.fullmatch(nonce_c):
        raise SetupError(400, "setup.nonce_c must be 64 hex characters")
    _validate_billing_fields(msg, "setup")
    if not isinstance(msg.get("armed", False), bool):
        raise SetupError(400, "setup.armed must be a boolean")


def validate_h2_request(msg: Any, max_tokens_cap: int, expected_n: int) -> None:
    """Shape and range checks on a ``request`` of a connection,
    before anything is reserved."""
    if not isinstance(msg, dict) or msg.get("type") != "request":
        raise SetupError(400, "not a request")
    n = msg.get("n")
    if not _is_int(n) or n != expected_n:
        raise ProtocolError(400, f"request.n must be {expected_n}")
    kind = msg.get("kind", "chat")
    if kind not in _SETUP_KINDS:
        raise SetupError(400, "request.kind must be chat or images")
    model = msg.get("model")
    if not isinstance(model, str) or not model:
        raise SetupError(400, "request.model must be a non-empty string")
    if kind == "images":
        variant = msg.get("variant")
        if not isinstance(variant, str) or not variant:
            raise SetupError(400, "request.variant must be a non-empty string")
        count = msg.get("count")
        if not _is_int(count) or not 1 <= count <= IMAGE_MAX_COUNT:
            raise SetupError(
                400, f"request.count must be an integer in [1, {IMAGE_MAX_COUNT}]"
            )
        if "max_tokens" in msg:
            raise SetupError(400, "an image request takes no max_tokens")
    else:
        max_tokens = msg.get("max_tokens")
        if not _is_int(max_tokens) or not 1 <= max_tokens <= max_tokens_cap:
            raise SetupError(
                400,
                f"request.max_tokens must be an integer in [1, {max_tokens_cap}]",
            )
        if "variant" in msg or "count" in msg:
            raise SetupError(400, "a chat request takes no variant or count")
    length = msg.get("body_len")
    if not _is_int(length) or not 1 <= length <= MAX_BODY_LEN:
        raise SetupError(
            400, f"request.body_len must be an integer in [1, {MAX_BODY_LEN}]"
        )
    if not isinstance(msg.get("suffix", ""), str):
        raise SetupError(400, "request.suffix must be a string")
    _validate_billing_fields(msg, "request")


def _session_lifetime() -> RequestLifetime:
    """The lifetime the session's reservation lease is derived from: both
    session phases plus the settlement grace, never shorter than the HTTP
    request lifetime."""
    seconds = max(
        float(settings.max_request_lifetime_seconds),
        SESSION_TIMEOUT_S + POST_RELEASE_TIMEOUT_S + SETTLE_GRACE_S,
    )
    return RequestLifetime(deadline=asyncio.get_running_loop().time() + seconds)


@confidential_ws_router.websocket("/v1/confidential/ws")
async def confidential_session_proxy(
    websocket: WebSocket, session_id: str = "", v: str = ""
) -> None:
    await websocket.accept()
    if v != "3":
        # A v2 (or unversioned) client: told to upgrade, in a frame it can
        # show, then closed (``PROTOCOL-V3.md`` §11).
        await _upgrade_required(websocket)
        return
    if not _UUID_RE.fullmatch(session_id or ""):
        await websocket.close(code=1008, reason="invalid session_id")
        return
    if not node_pubkey_hex():
        await websocket.close(code=1011, reason="node has no signing identity")
        return
    if node_stopping():
        await websocket.send_text(json.dumps(_stopping_frame()))
        await _close(websocket, 1012, "the node is stopping")
        return
    # The session slots and the unused limit are taken only once the setup is
    # reserved (``_claim_slot``); this early check just spares a reservation
    # that would be refused anyway.
    key = _address_bucket(client_address(websocket))
    limit = settings.confidential_max_unused_per_ip
    if limit > 0 and _unused_by_ip.get(key, 0) >= limit and _unused_victim(key) is None:
        await _send_error(
            websocket, 429, f"too many unused confidential sessions (limit {limit})"
        )
        await _close(websocket, 1013, "too many unused confidential sessions")
        return
    state = SessionState()
    refusal = _admit_pending(state, key)
    if refusal is not None:
        await _send_error(websocket, refusal[0], refusal[1])
        await _close(websocket, 1013, refusal[1])
        return
    lifetime = request_lifetime.set(_session_lifetime())
    try:
        await _run_session(websocket, session_id, state)
    finally:
        request_lifetime.reset(lifetime)
        _release_pending(state)
        _free_slot(state)
        _mark_used(state)
        _forget_sid(state)


def _address_bucket(addr: str) -> str:
    """The key of the per-address limits: an IPv4 address as is, an IPv6
    address by its /64 (one host or subscriber usually holds a whole /64)."""
    try:
        ip = ipaddress.ip_address(addr)
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                return str(ip.ipv4_mapped)
            return str(ipaddress.IPv6Network((ip.packed, 64), strict=False))
        return str(ip)
    except ValueError:
        return addr


def _oldest_waiting(pool: dict["SessionState", Any]) -> "SessionState | None":
    return next((s for s in pool if s.awaiting_setup), None)


def _admit_pending(state: "SessionState", key: str) -> tuple[int, str] | None:
    """Add a new connection to the pending pool, evicting the oldest one
    still waiting for its setup when the address's share or the pool is full.
    Returns ``(status, reason)`` when nothing can be evicted (every pending
    connection's setup is being reserved)."""
    bucket = _pending_by_addr.get(key, {})
    limit = settings.confidential_max_pending_per_ip
    if limit > 0 and len(bucket) >= limit:
        victim = _oldest_waiting(bucket)
        if victim is None:
            return 429, "too many pending confidential sessions from this address"
        _evict(victim)
    if len(_pending) >= MAX_PENDING:
        victim = _oldest_waiting(_pending)
        if victim is None:
            return 503, "too many pending confidential sessions"
        _evict(victim)
    state.addr_key = key
    _pending[state] = key
    _pending_by_addr.setdefault(key, {})[state] = None
    return None


def _evict(state: "SessionState") -> None:
    _release_pending(state)
    state.evicted.set()


def _release_pending(state: "SessionState") -> None:
    """The connection no longer counts as pending (idempotent)."""
    key = _pending.pop(state, None)
    if key is None:
        return
    bucket = _pending_by_addr.get(key)
    if bucket is not None:
        bucket.pop(state, None)
        if not bucket:
            del _pending_by_addr[key]


def _idle_used(addr_key: str | None) -> "SessionState | None":
    """The slot holder that has been idle longest after a settled request (no
    request in flight, not already being evicted), of ``addr_key`` or of any
    address. Its deposit was released by that settlement, so closing it costs
    its client nothing but a new handshake later."""
    best: SessionState | None = None
    for s in _slot_holders:
        if (
            s.h2_settled > 0
            and s.billing is None
            and not s.h2_evicted
            and not s.h2_reserving
            and s.h2_requests.empty()
            and s.h2_idle_since is not None
            and (addr_key is None or s.addr_key == addr_key)
            and (best is None or s.h2_idle_since < (best.h2_idle_since or 0.0))
        ):
            best = s
    return best


def _request_before_hello(s: "SessionState", now: float) -> bool:
    """A framing-"1.1" connection whose accepted request 1 has waited at
    least ``HEAD_GRACE_S`` for its ClientHello, counted from ``request_ok``
    (what the node and the sidecar take before it is not the client's time).
    (In that framing the request comes before the 2PC and the ClientHello.) Such a request does not make
    the connection busy: the 2PC rule below still protects a 2PC under way,
    and the ClientHello starts the handshake grace."""
    return (
        s.framing == "1.1"
        and s.h2_hello_at is None
        and not s.body_released
        and s.h2_request_ok_at is not None
        and now - s.h2_request_ok_at >= HEAD_GRACE_S
    )


def _unused_busy(s: "SessionState", now: float) -> bool:
    """An unused connection whose setup or first request is still under way:
    a ``request`` queued, being reserved or in flight (from its acceptance to
    its settlement), except a framing-"1.1" request 1 still without its
    ClientHello ``HEAD_GRACE_S`` after its acceptance (``_request_before_hello``);
    the handshake (``HANDSHAKE_GRACE_S`` after the ClientHello, until
    ``head_written``, and ``HEAD_GRACE_S`` after it, for the first
    ``request`` to arrive); the 2PC or proof channel moving bytes
    (``ZK_QUIET_S``, while younger than ``TWOPC_LIMIT_S``)."""
    if not s.h2_requests.empty() or s.h2_reserving:
        return True
    if s.billing is not None and not _request_before_hello(s, now):
        return True
    if s.h2_idle_since is not None and now - s.h2_idle_since < HEAD_GRACE_S:
        return True
    if (
        s.h2_hello_at is not None
        and s.h2_idle_since is None
        and now - s.h2_hello_at < HANDSHAKE_GRACE_S
    ):
        return True
    age = now - (s.h2_slot_at or now)
    return (
        s.zk_active_at is not None
        and age < TWOPC_LIMIT_S
        and now - s.zk_active_at < ZK_QUIET_S
    )


def _evict_min_age(s: "SessionState") -> int:
    """The minimum age of an unused connection before a newer setup may
    close it: the ``evict_unused_after_s`` of the signed offer it was opened
    on (0: never), else the setting."""
    value = getattr(s.offer_terms, "evict_unused_after_s", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return settings.confidential_evict_unused_after_s


def _evictable_unused(now: float) -> "list[SessionState]":
    """Unused slot holders (no settled request) that a newer setup may close:
    at least the minimum age old (``_evict_min_age``) and not busy
    (``_unused_busy``). Empty when the setting is 0."""
    if settings.confidential_evict_unused_after_s <= 0:
        return []
    out = []
    for s in _slot_holders:
        if s.h2_settled != 0 or s.h2_evicted or s.h2_slot_at is None:
            continue
        min_age = _evict_min_age(s)
        if min_age > 0 and now - s.h2_slot_at >= min_age and not _unused_busy(s, now):
            out.append(s)
    return out


def _oldest(group: "list[SessionState]") -> "SessionState":
    return min(group, key=lambda x: x.h2_slot_at or 0.0)


def _unused_victim(
    addr_key: str | None, asking: str | None = None
) -> "tuple[SessionState, int] | None":
    """The unused connection a setup closes, and how many evictable unused
    connections (``_evictable_unused``) its address holds.

    With ``addr_key``: that address's oldest. With ``addr_key`` None, for a
    setup from address ``asking`` when the node is full: the address holding
    the most goes first, and among the addresses holding as many, the one
    with the oldest connection; its oldest connection is closed. When
    ``asking`` holds at least as many as any address, its own oldest is
    closed. So a setup never closes a connection of an address that holds
    fewer than the asking address itself, and a lone unused connection is
    closed only when no address holds more than one."""
    now = asyncio.get_running_loop().time()
    by_addr: dict[str, list[SessionState]] = {}
    for s in _evictable_unused(now):
        if addr_key is None or s.addr_key == addr_key:
            by_addr.setdefault(s.addr_key, []).append(s)
    if not by_addr:
        return None
    most = max(len(g) for g in by_addr.values())
    own = by_addr.get(asking) if asking is not None else None
    if own is not None and len(own) >= most:
        return _oldest(own), len(own)
    groups = [(_oldest(g), len(g)) for g in by_addr.values() if len(g) == most]
    return min(groups, key=lambda vg: vg[0].h2_slot_at or 0.0)


def _victim(
    addr_key: str | None, asking: str | None = None
) -> "tuple[SessionState, int] | None":
    """Which connection a setup that finds no slot closes: the longest-idle
    used one first (it holds nothing, so closing it costs its client a new
    handshake later and no money; count 0), else an unused one past the
    minimum age (``_unused_victim``)."""
    used = _idle_used(addr_key)
    if used is not None:
        return used, 0
    return _unused_victim(addr_key, asking)


def _free_slot(state: "SessionState") -> None:
    """``state`` no longer holds a session slot (idempotent)."""
    global _active_sessions
    if not state.counted:
        return
    state.counted = False
    _active_sessions -= 1
    _slot_holders.pop(state, None)
    left = _active_by_ip.get(state.addr_key, 1) - 1
    if left > 0:
        _active_by_ip[state.addr_key] = left
    else:
        _active_by_ip.pop(state.addr_key, None)


def _evict_for_slot(victim: "SessionState", unused_at_address: int = 0) -> None:
    """Close a connection to make room (``closed``, reason ``evicted``; an
    unused one also ``unused: true``). Its slot, and its place under the
    address's unused limit, are free at once. An unused one's deposit is
    charged (§8.4, §12.10 row 13): it pays for the handshake the node did
    for a connection that carried no request. ``unused_at_address`` (the
    evictable unused connections its address held) goes on the signed
    deposit outcome."""
    victim.h2_evicted = True
    if victim.h2_settled == 0:
        victim.h2_evict_unused_at = unused_at_address
    _free_slot(victim)
    _mark_used(victim)
    victim.h2_moved.set()
    logger.info(
        "confidential ws: evicting a connection to make room",
        extra={
            "sid": _short(victim.sid),
            "settled": victim.h2_settled,
            "unused": victim.h2_settled == 0,
            "unused_at_address": unused_at_address,
        },
    )


async def _evict_idle(victim: "SessionState", unused_at_address: int = 0) -> None:
    """``_evict_for_slot`` and wait, briefly, for the victim to end its sidecar
    session (the sidecar has its own session limit)."""
    _evict_for_slot(victim, unused_at_address)
    await _await_evicted(victim)


async def _await_evicted(victim: "SessionState | None") -> None:
    if victim is None:
        return
    try:
        await asyncio.wait_for(victim.ended.wait(), EVICT_WAIT_S)
    except asyncio.TimeoutError:
        pass


# Claiming a slot (the checks, the choice of a victim, the eviction and the
# claim) runs one setup at a time, so that a setup that will be refused
# evicts nobody and one setup evicts at most one connection. One lock per
# event loop.
_slot_lock_for: tuple[Any, asyncio.Lock] | None = None


def _slot_lock() -> asyncio.Lock:
    global _slot_lock_for
    loop = asyncio.get_running_loop()
    if _slot_lock_for is None or _slot_lock_for[0] is not loop:
        _slot_lock_for = (loop, asyncio.Lock())
    return _slot_lock_for[1]


async def _claim_slot(state: "SessionState") -> "SessionState | None":
    """Count a reserved session against MAX_SESSIONS, the address's total
    and its unused limit, closing at most one connection to make room
    (§8.4). The victim must free every limit that is full:

    1. the address's unused limit full: the oldest evictable unused
       connection of that address;
    2. else the address's total (``confidential_max_active_per_ip``) full:
       the longest-idle used connection of that address, else its oldest
       evictable unused one;
    3. else the node full: the longest-idle used connection of any address,
       else an evictable unused one: of the address holding the most (ties:
       the oldest connection), or the asking address's own oldest when it
       holds at least as many as any (``_unused_victim``).

    Without a victim the setup is refused and nothing is closed. Nothing is
    closed either while the node's last attempt to reach the sidecar failed
    (the setup would fail at the dial and the victim would be lost for
    nothing). The slot is taken here, synchronously; the caller then waits
    for the victim (``_await_evicted``) and dials. Returns the victim.
    Raises ``SetupError``; the caller then releases the reservation (in
    full: the sidecar has not been dialed)."""
    global _active_sessions
    _release_pending(state)
    key = state.addr_key
    unused = settings.confidential_max_unused_per_ip
    per_addr = settings.confidential_max_active_per_ip
    victim: SessionState | None = None
    async with _slot_lock():
        if unused > 0 and _unused_by_ip.get(key, 0) >= unused:
            found = _unused_victim(key)
            if found is None:
                raise SetupError(
                    429, f"too many unused confidential sessions (limit {unused})"
                )
        elif per_addr > 0 and _active_by_ip.get(key, 0) >= per_addr:
            found = _victim(key)
            if found is None:
                raise SetupError(
                    429,
                    f"too many confidential connections from this address (limit {per_addr})",
                )
        elif _active_sessions >= MAX_SESSIONS:
            found = _victim(None, asking=key)
            if found is None:
                raise SetupError(503, "too many confidential sessions")
        else:
            found = None
        if found is not None:
            if sidecar_last_fetch_failed():
                raise SetupError(503, "confidential sidecar unavailable")
            victim, count = found
            _evict_for_slot(victim, count)
        # One victim frees every limit above (it is of this address, or the
        # node alone was full); a slot freed meanwhile only helps.
        if (
            (unused > 0 and _unused_by_ip.get(key, 0) >= unused)
            or (per_addr > 0 and _active_by_ip.get(key, 0) >= per_addr)
            or _active_sessions >= MAX_SESSIONS
        ):
            raise SetupError(503, "too many confidential sessions")
        _active_sessions += 1
        state.counted = True
        state.h2_slot_at = asyncio.get_running_loop().time()
        _slot_holders[state] = None
        _active_by_ip[key] = _active_by_ip.get(key, 0) + 1
        state.unused_ip = key
        _unused_by_ip[key] = _unused_by_ip.get(key, 0) + 1
    return victim


def _forget_sid(state: "SessionState") -> None:
    state.ended.set()
    if state.sid is not None and _live_sids.get(state.sid) is state:
        del _live_sids[state.sid]


def _mark_used(state: "SessionState") -> None:
    """The session no longer counts against its address's unused limit."""
    ip, state.unused_ip = state.unused_ip, None
    if ip is None:
        return
    left = _unused_by_ip.get(ip, 1) - 1
    if left > 0:
        _unused_by_ip[ip] = left
    else:
        _unused_by_ip.pop(ip, None)


def _own_addresses() -> set[str]:
    addrs = {"127.0.0.1", "::1"}
    try:
        host = socket.gethostname()
        addrs.update(socket.gethostbyname_ex(host)[2])
        for info in socket.getaddrinfo(host, None):
            addrs.add(str(info[4][0]))
    except OSError:
        pass
    return addrs


def client_address(websocket: WebSocket) -> str:
    """The client's address for the per-address limit.

    The peer itself, unless the peer is a trusted proxy
    (``confidential_trusted_proxies``); then the proxy's header
    (``confidential_client_ip_header``; for X-Forwarded-For its rightmost entry,
    which the proxy appended; entries to its left come from the client).
    """
    peer = websocket.client.host if websocket.client else ""
    trusted = set(settings.confidential_trusted_proxies)
    if "self" in trusted:
        trusted |= _own_addresses()
    if peer in trusted:
        name = settings.confidential_client_ip_header.strip().lower()
        lines = websocket.headers.getlist(name)
        if name == "x-forwarded-for":
            # Repeated lines form one list, in order (a proxy may add its own
            # line rather than append to the client's): the proxy's entry is
            # the last of all of them.
            value = ",".join(lines).split(",")[-1]
        else:
            # A single-value header: the line the proxy added is the last.
            value = lines[-1] if lines else ""
        value = value.strip()
        if value:
            return value
    return peer or "unknown"


async def _run_session(
    websocket: WebSocket, session_id: str, state: SessionState | None = None
) -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()
    state = state or SessionState()
    try:
        upstream = await _open_session(websocket, session_id, state)
        if upstream is None:
            return
        await _run_h2_session(websocket, upstream, state, started)
    finally:
        # The offer the connection was opened on is remembered until here.
        if state.offer_sig is not None:
            unpin_offer(state.offer_sig)
            state.offer_sig = None


async def _drain_sidecar(upstream: Any, sidecar_pump: Any, timeout: float) -> None:
    """Close the sidecar connection and let ``sidecar_pump`` forward the frames
    the sidecar sent before its close, for at most ``timeout`` seconds."""
    closing = asyncio.ensure_future(_close(upstream, 1000))
    await asyncio.wait({sidecar_pump}, timeout=timeout)
    if not closing.done():
        closing.cancel()


async def _open_session(
    websocket: WebSocket, session_id: str, state: SessionState
) -> Any:
    """Wait for ``setup``, validate it, reserve, then dial the sidecar.

    Returns the sidecar connection, or ``None`` after reporting an error.
    """
    try:
        receive = asyncio.ensure_future(websocket.receive())
        evicted = asyncio.ensure_future(state.evicted.wait())
        try:
            done, _ = await asyncio.wait(
                {receive, evicted},
                timeout=SETUP_TIMEOUT_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (receive, evicted):
                if not task.done():
                    task.cancel()
        if receive not in done:
            if evicted in done:
                # A newer connection needed the pending slot.
                raise SetupError(503, "too many pending confidential sessions")
            raise SetupError(408, "no setup frame received in time")
        message = receive.result()
        # From here on the connection's setup is being reserved: it stays
        # pending (bounding concurrent reservations) but is never evicted.
        state.awaiting_setup = False
        if message["type"] == "websocket.disconnect":
            return None
        text = message.get("text") or ""
        if len(text) > MAX_SETUP_TEXT or len(text.encode("utf-8")) > MAX_SETUP_TEXT:
            raise SetupError(413, f"setup frame larger than {MAX_SETUP_TEXT} bytes")
        try:
            msg = json.loads(text)
        except ValueError:
            # Not JSON, or JSON Python will not convert (an integer past
            # its digit limit raises a plain ValueError): a malformed setup.
            msg = None
        if isinstance(msg, dict) and msg.get("type") == "setup":
            v = msg.get("v")
            if isinstance(v, bool) or v != 3:
                # A v2-shaped setup on a socket that claimed v3.
                await _upgrade_required(websocket)
                return None
        try:
            side = await asyncio.wait_for(cached_sidecar_offer(), SIDECAR_OFFER_WAIT_S)
        except Exception as exc:
            logger.warning("confidential ws: sidecar offer unavailable: %r", exc)
            raise SetupError(503, "confidential sidecar unavailable") from exc
        return await _open_h2_session(session_id, state, msg, side)
    except (WebSocketDisconnect, RuntimeError):
        _release_pending(state)
        await _finalize(state)
        return None
    except (SetupError, OfferRefused) as exc:
        if isinstance(exc, OfferRefused):
            # The sidecar's offer is one this node must not serve (malformed,
            # another protocol): the node's failure, not the client's. The
            # cause stays in the log; it can name the sidecar's address.
            logger.warning("confidential ws: sidecar offer refused: %s", exc)
            if state.h2_deposit is not None:
                state.h2_setup_deposit = await _h2_finish_deposit(
                    state, charge=False, reason="not_started"
                )
            frame = _error_frame(503, "confidential sidecar unavailable")
            frame["fault"] = "node"
        else:
            logger.warning("confidential ws: rejecting session: %s", exc)
            frame = _error_frame(exc.status, str(exc), exc.detail)
        # The pending slot is free before the refusal is sent (a slow
        # client must not hold it); the caller's cleanup repeats this.
        _release_pending(state)
        await _finalize(state)
        # A deposit that was reserved and released again (the sidecar could
        # not be dialed): the refusal says so, signed.
        try:
            await websocket.send_text(_with_deposit(frame, state.h2_setup_deposit))
        except Exception:
            pass
        await _close(websocket, 1008, str(exc))
        return None


async def _dial_sidecar(session_id: str, setup: dict[str, Any]) -> Any:
    """Open the sidecar's session socket and send it ``setup``."""
    try:
        upstream = await websockets.connect(
            _sidecar_ws_url("/session", f"session_id={session_id}"),
            extra_headers=sidecar_headers(),
            max_size=_SESSION_WS_MAX_SIZE,
            open_timeout=10,
        )
    except Exception as exc:
        raise SetupError(502, "confidential sidecar unreachable") from exc
    try:
        await asyncio.wait_for(upstream.send(json.dumps(setup)), SIDECAR_SEND_S)
    except Exception as exc:
        await _close(upstream, 1011)
        raise SetupError(502, "confidential sidecar unreachable") from exc
    except asyncio.CancelledError:
        await asyncio.shield(_close(upstream, 1011))
        raise
    return upstream


async def _sidecar_to_client(
    websocket: WebSocket, upstream: Any, state: SessionState, close_client: bool = True
) -> None:
    """Relay the sidecar's frames to the client. ``close_client`` False leaves
    the client's socket open when the sidecar's ends (the session task
    still has its last frames to send).

    Once a send to the client fails, the client is gone: the sidecar's socket
    is closed and nothing more is sent, but the frames the sidecar wrote
    before it saw that close are still read, since they decide the money (a
    ``body_released``: the provider has the request; a ``usage``: it was
    disclosed). The session task bounds that wait."""
    gone = False
    closing: asyncio.Future[None] | None = None
    loop = asyncio.get_running_loop()
    try:
        async for frame in upstream:
            outgoing: str | bytes | None = frame
            if isinstance(frame, str):
                outgoing = await _on_sidecar_text(frame, websocket, state)
            if gone or outgoing is None:
                continue
            state.h2_send_began = loop.time()
            try:
                if isinstance(outgoing, bytes):
                    await websocket.send_bytes(outgoing)
                else:
                    await websocket.send_text(outgoing)
            except (WebSocketDisconnect, RuntimeError):
                gone = True
                state.h2_client_gone = True
                state.h2_moved.set()
                # Not awaited here: the close waits for the sidecar's side,
                # whose frames this loop still has to read.
                closing = asyncio.ensure_future(_close(upstream, 1000))
            finally:
                state.h2_client_wait += loop.time() - state.h2_send_began
                state.h2_send_began = None
        # The sidecar's socket ended (not the client's).
        state.h2_sidecar_gone = not gone
    except websockets.ConnectionClosed as exc:
        # Only the sidecar's socket raises this: it ended without a close.
        state.h2_sidecar_gone = not gone
        _note_sidecar_end(state, exc)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if closing is not None and not closing.done():
            closing.cancel()
        if close_client:
            await _close(websocket, 1000)


async def _on_sidecar_text(
    frame: str, websocket: WebSocket, state: SessionState
) -> str | None:
    try:
        msg = json.loads(frame)
    except ValueError:
        return frame
    kind = msg.get("type") if isinstance(msg, dict) else None
    if kind == "ready":
        sid = msg.get("sid")
        state.sid = sid if isinstance(sid, str) else None
        state.engaged = True
        if state.sid is not None and _SID_RE.fullmatch(state.sid):
            # Registered before the client sees ``ready``, so its /zk
            # connections (opened with this sid) are admitted.
            _live_sids.setdefault(state.sid, state)
        msg.pop("offer", None)
        state.h2_ready = True
        # What the setup reserved (the signed offer's deposit).
        msg["deposit_msat"] = state.h2_deposit_msat
        msg["zk_token"] = state.zk_token
        msg["pubkey"] = node_pubkey_hex()
        msg["sig_scheme"] = "schnorr-secp256k1"
        return json.dumps(msg)
    if kind == "head_written":
        # The connection is open (framing "2": idle; "1.1": request 1 goes
        # on). It stays "unused" until a request reaches the provider.
        now = asyncio.get_running_loop().time()
        state.h2_idle_since = now
        # A provider's idle timer may run from its handshake: a client that
        # held ``release_head`` back must not make it fire before the
        # node's own (PROTOCOL-V3.md §8.2, §12.10 row 5). Without the
        # sidecar's figure, from when the connection took its slot.
        since = msg.get("since_answer_ms")
        if (
            isinstance(since, int)
            and not isinstance(since, bool)
            and 0 <= since <= 600_000
        ):
            state.h2_idle_from = now - since / 1000
        else:
            state.h2_idle_from = (
                state.h2_slot_at if state.h2_slot_at is not None else now
            )
        state.h2_moved.set()
        return frame
    if kind in ("error", "closed"):
        state.h2_terminal = True
        if kind == "closed":
            reason = msg.get("reason")
            state.h2_closed_reason = reason if isinstance(reason, str) else "closed"
            if (
                reason == "upstream_closed"
                and state.billing is None
                and not state.h2_reserving
                and state.h2_requests.empty()
                and msg.get("after_client_frames") is not True
            ):
                # The provider closed an idle connection: not the client's
                # doing. (After control frames of the client on a connection
                # that carried no request, it may be: the sidecar says so.)
                # Not while a request of the client waits or is reserved:
                # the session loop keeps no idle deadline then, and a
                # reservation the client made slow (a Cashu token whose mint
                # answers late) would let the provider's idle close come
                # first.
                state.h2_fault = state.h2_fault or "provider_closed"
        else:
            fault = _H2_SIDECAR_FAULTS.get(str(msg.get("fault")))
            if fault is not None:
                state.h2_fault = state.h2_fault or fault
        # Held back: the session task sends it as the connection's last
        # frame, with the deposit's outcome.
        state.h2_last_frame = msg
        state.h2_moved.set()
        return None
    if kind == "request_refused":
        # The sidecar does not serve the request's terms: the reservation is
        # released in full, the client is told, the connection stays.
        if state.billing is None or msg.get("n") != state.h2_n:
            return None
        await asyncio.shield(_h2_request_refused(state))
        return frame
    if kind in ("request_ok", "body_released", "attestation", "usage"):
        n = msg["a"].get("n") if isinstance(msg.get("a"), dict) else msg.get("n")
        if state.billing is None or n != state.h2_n:
            # Not about the request in flight: nothing to bill or sign.
            logger.warning(
                "confidential ws: dropping a frame for another request",
                extra={"sid": _short(state.sid), "frame": kind},
            )
            return None
        if kind == "request_ok":
            # The sidecar accepted the request: from here an abandoned
            # request keeps its fee, as a v2 session does after ``ready``.
            state.engaged = True
            state.h2_request_ok_at = asyncio.get_running_loop().time()
            state.h2_refused = 0
            # A request got through after a refusal of the node's own: the
            # connection is the client's to use or lose again.
            state.h2_refused_5xx = False
            # What the request holds, said before the client releases it:
            # the most it can be charged (an upstream 5xx or a withheld
            # disclosure costs exactly this). The receipt repeats it.
            msg["reserved_msats"] = state.billing.reserved_msats
            return json.dumps(msg)
    if kind == "upstream_closed_early":
        # The provider closed before the final body record was released. Its
        # bytes alone settle nothing: N cannot read them, and they may be no
        # answer to the request at all (a TLS alert for a record the client
        # corrupted, the provider's reaction to a control frame). Only a
        # proven answer settles the request: a refusal (``disclose_reset``)
        # or an error head (``disclose_head``) the client discloses within
        # the sidecar's grace, settled as any disclosure. Without one the
        # sidecar's ``error`` follows and the request is an abandoned one
        # (§12.10 row 9), whatever ``response_bytes`` and ``client_caused``
        # say; both are logged only.
        n = msg.get("response_bytes")
        logger.info(
            "confidential ws: provider closed before the request was complete",
            extra={
                "sid": _short(state.sid),
                "response_bytes": n if _is_int(n) else None,
                "client_caused": msg.get("client_caused") is True,
            },
        )
        return frame
    if kind == "body_released":
        state.body_released = True
        if state.released_at is None:
            state.released_at = asyncio.get_running_loop().time()
        # The connection carried a complete request: it is in use.
        _mark_used(state)
        state.h2_moved.set()
        return frame
    if kind == "attestation" and msg.get("a") is not None:
        a = msg["a"]
        if state.sid is None or not isinstance(a, dict) or a.get("sid") != state.sid:
            # The node signs only an attestation of this session.
            logger.warning(
                "confidential ws: dropping an attestation for another sid",
                extra={"sid": _short(state.sid)},
            )
            return None
        a_json = canonical_json(msg["a"])
        state.attestation_hash = hashlib.sha256(a_json).hexdigest()
        msg["a_json"] = a_json.decode("utf-8")
        msg["sidecar_sig"] = msg.get("sig")
        msg["sig"] = sign_payload(msg["a"])
        msg["sig_scheme"] = "schnorr-secp256k1"
        return json.dumps(msg)
    if kind == "usage":
        if state.sid is None or msg.get("sid") != state.sid:
            logger.warning(
                "confidential ws: ignoring usage for another sid",
                extra={"sid": _short(state.sid)},
            )
            return None
        # The request this usage settles: the check below is about it, not
        # about a next request the client may have had reserved by the time
        # this task resumes.
        settled_billing = state.billing
        # Shielded: a client disconnect must not cancel settlement halfway.
        settling = asyncio.ensure_future(_settle(msg, websocket, state))
        # The connection's end waits for it: a settlement that outlives the
        # pump (a cut while its database write is retried) must decide the
        # deposit and send its receipt before the end judges the deposit.
        state.h2_settling = settling
        await asyncio.shield(settling)
        if (
            settled_billing is not None
            and state.billing is settled_billing
            and state.h2_node_error is None
        ):
            # No receipt was signed and nothing was said: the connection
            # ends, and ``_finalize`` sees what is left.
            _node_error(state, 500, "settlement failed")
        return None
    return frame


def _fee(billing: Billing, name: str) -> int:
    """``session_fee_msat`` or ``abandon_fee_msat`` of the frozen offer, ≤ reserved."""
    fee = getattr(billing, name, 0) or 0
    if name == "abandon_fee_msat":
        fee = max(fee, getattr(billing, "session_fee_msat", 0) or 0)
    return max(0, min(fee, billing.reserved_msats))


async def _release_keeping_fee(billing: Billing, name: str) -> tuple[int, int | None]:
    """Release the reservation but keep one fee: (cost, balance)."""
    fee = _fee(billing, name)
    if fee == 0:
        return 0, await release(billing)
    return fee, await charge_fee(billing, fee)


def _pinned(billing: Any) -> str:
    """The model id the request's suffix pinned (the provider's)."""
    return getattr(billing, "pinned_model", None) or billing.model_id


def _settlement_kind(
    billing: Billing, usage: dict[str, Any], model: Any, released: bool
) -> str:
    """How a disclosed usage event finalizes the reservation: ``reservation``
    (charged in full), ``flat`` (images), ``session_fee`` / ``abandon_fee``
    (that fee kept, the rest released) or ``usage`` (the frozen rates).

    ``model`` is the usage frame's top-level model (a flat image settlement
    carries it there rather than in ``usage``); ``released``: the request's
    ``body_released`` arrived (the provider had all of it)."""
    images = getattr(billing, "kind", "chat") == "images"
    if usage.get("flat") is True:
        reported = usage.get("model", model)
        if not images or (reported is not None and reported != _pinned(billing)):
            # A flat settlement on a chat session (or for another model) is a
            # protocol breach: the request reached the provider unpriced.
            return "reservation"
        return "flat"
    if usage.get("refused") in REFUSAL_FRAMES:
        # The provider refused the stream without processing it (RFC 9113
        # §8.7: RST_STREAM(REFUSED_STREAM), or a GOAWAY below the stream),
        # proven by π_WIN over its own frames (`disclose_reset`): settled as
        # a 429, the session fee if still due and nothing else.
        return "session_fee"
    error_status = usage.get("error_status")
    if _is_int(error_status):
        if error_status in UNBILLED_ERROR_STATUSES:
            # The provider answered before doing inference. Its own state
            # (rate limit, capacity) costs the client the session fee only;
            # a request it rejected costs the abandon fee, since the node
            # did the session's 2PC for a request that could not run.
            if error_status in PROVIDER_REFUSAL_STATUSES:
                return "session_fee"
            return "abandon_fee"
        if not released:
            # A 5xx before the body was written in full (the provider answered
            # the head, often closing): it never had a complete request, so no
            # inference ran. Priced as a request it rejected.
            return "abandon_fee"
        # 500/502/504 …: work may have been billed upstream.
        return "reservation"
    if images:
        # Image sessions settle flat or on an error head, never on token
        # usage: anything else is a protocol breach.
        return "reservation"
    return "usage"


def _planned_settlement(
    billing: Billing, usage: dict[str, Any], model: Any, released: bool
) -> tuple[int, str]:
    """What ``_apply_settlement`` charges, and the reservation's durable
    status once it is written (``charged`` or ``released``)."""
    kind = _settlement_kind(billing, usage, model, released)
    if kind == "reservation":
        return billing.reserved_msats, "charged"
    if kind in ("session_fee", "abandon_fee"):
        cost = _fee(billing, f"{kind}_msat")
    elif kind == "flat":
        cost = flat_cost(billing)
    else:
        cost = settle_cost(billing, usage)
    return cost, "charged" if cost > 0 else "released"


async def _apply_settlement(
    billing: Billing,
    usage: dict[str, Any],
    model: Any = None,
    reported_model: Any = None,
    released: bool = True,
) -> tuple[int, int | None]:
    """Finalize the reservation for a disclosed usage event: (cost, balance).

    ``reported_model`` is the model the provider's usage event named when it
    differs from the pinned one (sent by newer sidecars; older ones put the
    provider's spelling in ``model``); the rest as ``_settlement_kind``."""
    kind = _settlement_kind(billing, usage, model, released)
    if kind == "reservation":
        return billing.reserved_msats, await charge_reservation(billing)
    if kind in ("session_fee", "abandon_fee"):
        return await _release_keeping_fee(billing, f"{kind}_msat")
    if kind == "flat":
        settled = await settle_flat(billing)
        return int(settled["cost_msats"]), settled["balance_msats"]
    # π_WIN proved the request names the pinned model, so a usage event that
    # spells it differently (an alias, a canonical id, a case change) is
    # still that request: it is settled at the pinned model's frozen rates.
    reported = reported_model if reported_model is not None else usage.get("model")
    if reported != _pinned(billing):
        logger.warning(
            "confidential ws: provider reported another model than the pinned "
            "one; settling at the pinned model's rates",
            extra={
                "model": billing.model_id,
                "pinned_model": _pinned(billing),
                "reported_model": str(reported)[:200],
            },
        )
    settled = await settle(billing, usage)
    return int(settled["cost_msats"]), settled["balance_msats"]


# Pauses before retrying a settlement whose database write failed.
SETTLE_RETRY_DELAYS = (0.2, 1.0, 3.0)


async def _key_balance(billing: Any) -> int | None:
    """The credential's balance, or ``None`` when the key is gone or the
    database cannot be read."""
    from .core.db import ApiKey, create_session

    try:
        async with create_session() as session:
            key = await session.get(ApiKey, billing.key_hash)
            return None if key is None else int(key.balance)
    except Exception:
        return None


async def _apply_settlement_retrying(
    billing: Billing,
    usage: dict[str, Any],
    model: Any = None,
    reported_model: Any = None,
    released: bool = True,
) -> tuple[int, int | None]:
    """``_apply_settlement``, retried on a failure of the node's own (a busy or
    dropped database). The usage is already verified, so a retry repeats only
    the billing write; the reservation's claim is atomic with the charge, so a
    write that did commit is never charged twice. A write that committed
    before its error (the reservation row is in the state this settlement
    writes) is the settlement, made: its planned cost is what was charged."""
    planned, status = _planned_settlement(billing, usage, model, released)
    for delay in (*SETTLE_RETRY_DELAYS, None):
        try:
            return await _apply_settlement(
                billing, usage, model, reported_model, released
            )
        except Exception:
            if await _reservation_status(billing) == status:
                logger.warning(
                    "confidential ws: settlement committed before its error",
                    exc_info=True,
                    extra={"model": billing.model_id, "cost_msats": planned},
                )
                return planned, await _key_balance(billing)
            if delay is None:
                raise
            logger.warning(
                "confidential ws: settlement failed, retrying",
                exc_info=True,
                extra={"model": billing.model_id, "retry_in_s": delay},
            )
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def _settle(
    msg: dict[str, Any], websocket: WebSocket, state: SessionState
) -> None:
    billing = state.billing
    if billing is None:
        return
    raw = msg.get("usage")
    usage: dict[str, Any] = raw if isinstance(raw, dict) else {}
    if not state.attestation_hash:
        # The sidecar attests before it accepts a disclosure, so this is a
        # fault on the node's side, and no receipt could be bound to the
        # session. Fail closed: charge nothing, sign nothing.
        logger.error(
            "confidential ws: usage without an attestation",
            extra={"sid": _short(state.sid)},
        )
        await _refuse_unattested(websocket, state)
        return
    async with state.lock:
        if state.finalized:
            return
        try:
            cost, balance = await _apply_settlement_retrying(
                billing,
                usage,
                msg.get("model"),
                msg.get("reported_model"),
                state.body_released,
            )
        except Exception:
            logger.exception(
                "confidential ws: settlement failed",
                extra={"sid": _short(state.sid), "model": billing.model_id},
            )
            state.h2_failed = "settlement_failed"
            outcome = await _finalize_unsettled(state)
            state.h2_node_failed = True
            _node_error(
                state,
                500,
                "settlement failed",
                {"error": {"type": "settlement_failed", "outcome": outcome}},
            )
            return
        state.finalized = True
    receipt: dict[str, Any] = {
        "v": 1,
        "sid": state.sid,
        "model": billing.model_id,
        "usage": usage,
        "cost_msats": cost,
        "reserved_msats": billing.reserved_msats,
        "balance_msats": balance,
        **pricing_fields(
            getattr(billing, "session_fee_msat", 0),
            getattr(billing, "abandon_fee_msat", 0),
            getattr(billing, "rate_surcharge_pct", 0.0),
        ),
        "notary_pubkey": node_pubkey_hex(),
        "attestation_hash": state.attestation_hash,
        "time": int(time.time()),
    }
    if getattr(billing, "kind", "chat") == "images":
        receipt.update(
            kind="images",
            variant=billing.variant,
            count=billing.count,
            msat_per_image=billing.msat_per_image,
        )
    else:
        receipt["rates"] = billed_rates(billing, usage)
        if _pinned(billing) != billing.model_id:
            # The id the suffix pinned (the offer's `upstream_models`).
            receipt["upstream_model"] = _pinned(billing)
    receipt["http"] = state.framing
    receipt["n"] = state.h2_n
    log_extra: dict[str, Any] = {"n": state.h2_n, "http": state.framing}
    if state.h2_deposit is not None:
        # The connection's first settled request: the deposit goes back,
        # and this receipt says so.
        back = await _h2_finish_deposit(state, charge=False, reason="request_settled")
        if back is None:
            # The request is charged, the deposit could not be released: no
            # receipt (it would have to report the release). The connection
            # ends with the node's error; its end tries the release again and
            # reports the deposit's outcome, signed (row 6).
            state.h2_node_failed = True
            # Settled in the database, but no receipt: the last frame says
            # what the request was charged, signed.
            state.h2_unsettled = _unsettled_outcome(
                state, billing, cost, balance, "settled_without_receipt"
            )
            _node_error(
                state,
                500,
                "settlement failed",
                {
                    "error": {
                        "type": "settlement_failed",
                        "outcome": f"charged_usage:{cost}",
                    }
                },
            )
            return
        receipt["deposit_released_msat"] = back["msat"]
    # Idle again before the client can see the receipt and send the next
    # request.
    _h2_request_done(state)
    try:
        await websocket.send_text(
            json.dumps(
                {
                    "type": "receipt",
                    "receipt": receipt,
                    "receipt_json": canonical_json(receipt).decode("utf-8"),
                    "sig": sign_payload(receipt),
                    "sig_scheme": "schnorr-secp256k1",
                }
            )
        )
    except Exception:
        pass
    logger.info(
        "confidential ws: settled",
        extra={
            "sid": _short(state.sid),
            "model": billing.model_id,
            "cost_msats": cost,
            **log_extra,
        },
    )


async def _refuse_unattested(websocket: WebSocket, state: SessionState) -> None:
    """A usage disclosed without an attestation: release the reservation in
    full and tell the client the request was not settled."""
    state.h2_node_failed = True
    async with state.lock:
        if state.finalized or state.billing is None:
            return
        state.h2_failed = "unattested"
        outcome = await _finalize_unsettled(state)
    _node_error(
        state,
        502,
        "usage without an attestation",
        {"error": {"type": "settlement_failed", "outcome": outcome}},
    )


def _unsettled_outcome(
    state: SessionState, billing: Billing, cost: int, balance: int | None, reason: str
) -> dict[str, Any]:
    """The node's statement of a request finalized without a receipt, signed
    on the connection's last frame (``request_outcome``, §12.10)."""
    return {
        "v": 1,
        "sid": state.sid,
        "http": state.framing,
        "n": state.h2_n,
        "outcome": "charged" if cost > 0 else "released",
        "reason": reason,
        "cost_msats": cost,
        "reserved_msats": billing.reserved_msats,
        "balance_msats": balance,
        "time": int(time.time()),
    }


def _note_sidecar_end(state: SessionState, exc: websockets.ConnectionClosed) -> None:
    """Whether this node ended the sidecar's socket itself: it sent the close
    first (a keepalive that ran out, a frame above the size limit)."""
    if exc.sent is not None and not exc.rcvd_then_sent:
        state.h2_sidecar_cut = True


def _sidecar_failed_alone(state: SessionState) -> bool:
    """The sidecar failed under the request in flight (its own ``fault:
    "node"``, or its socket ended), and nothing the client did can have brought
    that about. A client that stops reading stalls the relay: the sidecar's
    answers to the node's keepalive then wait behind its frames, or the sidecar
    gives up on the socket, and either looks like a lost sidecar. Counting that
    as one would let a client take most of an answer and pay nothing, so such a
    request keeps its ordinary outcome."""
    if state.h2_fault != "sidecar_failure" or state.h2_failed is not None:
        return False
    waited = state.h2_client_wait
    if state.h2_send_began is not None:
        waited += asyncio.get_running_loop().time() - state.h2_send_began
    return not state.h2_sidecar_cut and waited < CLIENT_SLOW_S


async def _finalize_unsettled(state: SessionState) -> str | None:
    """Charge (body released) or release the reservation; caller holds the
    lock. Records the signed outcome for the last frame (``h2_unsettled``).
    When its own write fails too, the connection's end calls it again:
    ``state.h2_failed`` still says why the request was not settled."""
    billing = state.billing
    if billing is None or state.finalized:
        return None
    # Decided before the write, so a write that commits and then raises is
    # recognised by the reservation row it leaves.
    cost, outcome = 0, "released"
    if state.h2_failed == "unattested":
        # The node's failure: nothing of the request is kept.
        reason = "unattested"
    elif state.h2_stopping and state.h2_failed is None:
        # The node stops before a settlement began: nothing the client did,
        # so nothing is kept, though the provider may have the request.
        reason = "node_stopping"
    elif state.body_released and _sidecar_failed_alone(state):
        # The provider may have the request, but the sidecar died under it
        # with the client there and taking its frames: the node's side bears
        # what the provider bills.
        reason = "sidecar_failure"
    elif state.body_released:
        # The upstream got the complete request but no usage was settled.
        cost, outcome = billing.reserved_msats, "charged_reservation"
        reason = state.h2_failed or "request_received"
    elif state.h2_failed is not None:
        # The settlement of a disclosed answer (an error head, a refusal)
        # before the body was released failed in the node's database:
        # the node's failure, so nothing of the request is kept.
        reason = state.h2_failed
    elif state.h2_fault in _H2_SIDECAR_FAULTS.values():
        # The provider could not be reached or the sidecar failed while
        # the request was open: not the client's doing, nothing is kept.
        reason = state.h2_fault or "sidecar_failure"
    elif state.engaged and _fee(billing, "abandon_fee_msat") > 0:
        # π_WIN never verified, so the upstream never received a complete
        # request, but the sidecar ran the session (armed and never used,
        # aborted, client gone): the abandon fee is charged, the rest of
        # the reservation is released.
        cost = _fee(billing, "abandon_fee_msat")
        outcome = f"charged_abandon_fee:{cost}"
        reason = "evicted" if state.h2_evicted else "request_abandoned"
    # An evicted connection's request in flight (a framing-"1.1" request 1
    # still without its ClientHello, ``_request_before_hello``) is paid by
    # the deposit charged for it (row 13); with no deposit held (an offer
    # with ``connection_deposit_msat`` 0) it keeps the abandon fee above,
    # like any request its client left: closing its own connection with a
    # newer setup must not make a request cheaper than leaving it.
    # Otherwise π_WIN never verified: the upstream never received a complete
    # request. Released in full: the sidecar never accepted it, the deposit is
    # charged for it (row 9, or ``evicted``), or the offer has no abandon fee.
    elif state.h2_deposit_for_request:
        reason = "evicted" if state.h2_evicted else "request_abandoned"
    elif state.engaged:
        reason = "request_abandoned"
    else:
        reason = "not_started"
    balance: int | None
    try:
        if outcome == "charged_reservation":
            balance = await charge_reservation(billing)
        elif cost > 0:
            balance = await charge_fee(billing, cost)
        else:
            balance = await release(billing)
    except Exception:
        wanted = "released" if outcome == "released" else "charged"
        if await _reservation_status(billing) == wanted:
            # The write committed before its error: the request is final.
            logger.warning(
                "confidential ws: reservation finalized before its error",
                exc_info=True,
                extra={"sid": _short(state.sid), "cost_msats": cost},
            )
            balance = await _key_balance(billing)
        else:
            logger.exception(
                "confidential ws: could not finalize the reservation",
                extra={"sid": _short(state.sid)},
            )
            return None
    state.finalized = True
    state.h2_unsettled = _unsettled_outcome(state, billing, cost, balance, reason)
    return outcome


async def _finalize(state: SessionState) -> None:
    """A session that ended without settlement."""
    if state.billing is None:
        return
    async with state.lock:
        outcome = await _finalize_unsettled(state)
    if outcome is not None:
        logger.info(
            "confidential ws: session aborted",
            extra={"sid": _short(state.sid), "outcome": outcome},
        )


# ---------------------------------------------------------------------------
# connections and their requests (protocol v3, both framings)
# ---------------------------------------------------------------------------


def _h2_deposit_lifetime(idle_s: float) -> RequestLifetime:
    """The lifetime the deposit's reservation lease is derived from: the
    longest a connection can hold it (the setup phase, one idle period, a
    first request's two phases) plus the settlement grace."""
    seconds = max(
        float(settings.max_request_lifetime_seconds),
        2 * SESSION_TIMEOUT_S + idle_s + POST_RELEASE_TIMEOUT_S + SETTLE_GRACE_S,
    )
    return RequestLifetime(deadline=asyncio.get_running_loop().time() + seconds)


async def _open_h2_session(
    session_id: str, state: SessionState, msg: Any, side: dict[str, Any]
) -> Any:
    """The setup of a connection: check the offer signature and the
    credential, reserve the connection deposit, dial the sidecar. Raises
    ``SetupError``; the deposit is then released (nothing was garbled)."""
    validate_h2_setup(msg)
    framing = msg["http"]
    if framing not in sidecar_framings(side):
        raise SetupError(400, f'this node does not serve framing "{framing}" now')
    block = h2_block(side) if framing == "2" else None
    auth = msg.get("auth", "") or ""
    # An unchanged offer stays good on a node nobody fetched an offer from
    # lately: the setup, like a request, is judged against what the node
    # would sign now (an old offer is good for SIGNED_OFFER_TTL_S after the
    # node last served it, and the end of a connection does not renew that).
    try:
        await asyncio.wait_for(
            refresh_offer_for_request(msg["offer_sig"]), SIDECAR_OFFER_WAIT_S
        )
    except asyncio.TimeoutError:
        logger.warning("confidential ws: the current offer took too long")
    # The offer the connection is opened on stays remembered while it lives;
    # its deposit and idle timeout are the connection's.
    terms = pin_offer(msg["offer_sig"])
    if terms is not None:
        state.offer_sig = msg["offer_sig"]
        state.offer_terms = terms
        state.h2_idle_timeout = float(terms.idle_timeout_s)
    state.framing = framing
    # The deposit's lease covers the connection up to its first settlement.
    state.h2_deposit_lifetime = _h2_deposit_lifetime(state.h2_idle_timeout)
    request_lifetime.set(state.h2_deposit_lifetime)
    try:
        await check_credential(auth, msg["offer_sig"])
        deposit = await reserve_deposit(auth, msg["offer_sig"])
    except BillingError as exc:
        raise SetupError(exc.status, str(exc), exc.detail) from exc
    except Exception as exc:
        logger.exception("confidential ws: credential check failed")
        raise SetupError(500, "credential check failed") from exc
    state.h2_deposit = deposit
    state.h2_deposit_msat = deposit.reserved_msats if deposit is not None else 0
    # ``h2_block`` gives a block only with a usable idle limit (at least
    # ``MIN_SIDECAR_IDLE_S``).
    idle = sidecar_idle_secs(block) if block is not None else None
    if idle is not None:
        state.h2_idle_secs = float(idle)
    life = block.get("max_lifetime_s") if block is not None else None
    if _is_int(life) and life > 0:
        state.h2_max_lifetime = float(life)
    # The sidecar binds the sid to this value: the deposit's reservation id,
    # or a fresh random id when the offer asks for no deposit.
    escrow = (
        deposit.snapshot.release_id if deposit is not None else secrets.token_hex(16)
    )
    setup = {
        "type": "setup",
        "v": 3,
        "http": framing,
        "nonce_c": msg["nonce_c"],
        "armed": msg.get("armed", False),
        "escrow": f"conn-{escrow}",
    }
    try:
        try:
            # The claim decides and takes the slot without waiting on anything
            # but the slot lock, so a timeout here closed nobody.
            victim = await asyncio.wait_for(_claim_slot(state), SLOT_WAIT_S)
        except asyncio.TimeoutError as exc:
            raise SetupError(503, "too many confidential sessions") from exc
        # The slot is this setup's. The victim lets go of its sidecar session
        # (bounded by EVICT_WAIT_S, never cut off) before the setup dials.
        # What can still fail after an eviction: the dial itself (the
        # sidecar went down since the node last reached it, or it has not
        # yet freed the victim's session after EVICT_WAIT_S). The victim
        # then stays closed.
        await _await_evicted(victim)
        upstream = await _dial_sidecar(session_id, setup)
    except SetupError:
        # No slot, or the sidecar is unreachable: the node's side, and no
        # circuit was garbled.
        state.h2_setup_deposit = await _h2_finish_deposit(
            state, charge=False, reason="not_started"
        )
        raise
    except BaseException:
        # Cancelled while it waited (or a bug): nothing was garbled, and
        # nobody else finishes this deposit before the stale-reservation
        # sweep. Shielded, so a second cancel cannot cut the write short.
        await asyncio.shield(
            _h2_finish_deposit(state, charge=False, reason="not_started")
        )
        raise
    if deposit is not None:
        logger.info(
            "confidential ws: connection deposit reserved",
            extra={"deposit_msat": state.h2_deposit_msat},
        )
    return upstream


def _h2_deposit_verdict(state: SessionState, ended: str) -> tuple[bool, str]:
    """Whether the deposit of a connection that is ending is charged, and why.

    Released, first match: a request of the connection reached settlement
    (``request_settled``); the node itself stops (``node_stopping``, row
    14); the sidecar or the provider failed, or the
    sidecar's socket was lost (``state.h2_fault``: rows 3, 4, 5); a
    settlement's billing write failed (``node_failure``); the sidecar never
    accepted the setup (``not_started``); the node refused a request with a
    5xx for a failure of its own reservation path (``SetupError.node_fault``,
    never a refusal of what the request names) and accepted none since
    (``node_failure``); a request reached the
    provider (``request_received``). Charged otherwise:
    the node garbled a key schedule for a connection that carried no request
    (``ended`` says how it ended: ``unused``, ``idle``, ``setup_timeout``; a
    connection whose requests were all refused is ``unused``), or whose
    request was abandoned before the provider had it
    (``request_abandoned``), or that a newer setup closed under slot pressure
    while it was unused (``evicted``: ``_unused_victim``; a used connection
    that is evicted had a settlement and holds no deposit)."""
    if state.h2_settled > 0:
        return False, "request_settled"
    if state.h2_stopping:
        return False, "node_stopping"
    if state.h2_fault is not None:
        return False, state.h2_fault
    if state.h2_node_failed:
        return False, "node_failure"
    if not state.h2_ready:
        return False, "not_started"
    if state.h2_refused_5xx:
        return False, "node_failure"
    if state.billing is not None:
        if state.finalized:
            # Finalized without a receipt: only a failed settlement does that.
            return False, "node_failure"
        if state.body_released:
            return False, "request_received"
    if ended == "evicted":
        # Row 13, before rows 9 to 12: closed for a newer setup while it held
        # a slot unused past the minimum age (§8.4). Always charged: the
        # deposit pays for the handshake the node did for it.
        return True, "evicted"
    if state.billing is not None:
        return True, "request_abandoned"
    return True, ended


async def _reservation_status(billing: Any) -> str | None:
    """The durable state of a reservation (``active``, ``charged``,
    ``released``), or ``None`` when it cannot be read."""
    from .core.db import ReservationRelease, create_session

    release_id = getattr(getattr(billing, "snapshot", None), "release_id", None)
    if not isinstance(release_id, str):
        return None
    try:
        async with create_session() as session:
            row = await session.get(ReservationRelease, release_id)
            return None if row is None else str(row.status)
    except Exception:
        return None


async def _h2_finish_deposit(
    state: SessionState,
    charge: bool,
    reason: str,
    decide: Callable[[], tuple[bool, str]] | None = None,
) -> dict[str, Any] | None:
    """Charge or release the connection deposit, once. Returns the outcome
    for the client (``{"msat", "outcome", "reason", …}``), or ``None`` when
    no deposit was held or it could not be finalized.

    ``decide``, when given, replaces ``charge`` and ``reason`` and runs under
    ``state.lock``: a settlement holds that lock while it writes, so a
    verdict read before it could see a request as abandoned that the
    settlement is finishing, and charge the deposit beside the request."""
    async with state.lock:
        deposit = state.h2_deposit
        if deposit is None:
            return None
        if decide is not None:
            charge, reason = decide()
        balance: int | None = None
        for attempt, delay in enumerate((*SETTLE_RETRY_DELAYS, None)):
            try:
                if charge:
                    balance = await charge_reservation(deposit)
                else:
                    balance = await release(deposit)
                break
            except Exception:
                logger.warning(
                    "confidential ws: could not finalize the connection deposit",
                    exc_info=True,
                    extra={
                        "sid": _short(state.sid),
                        "charge": charge,
                        "attempt": attempt,
                    },
                )
                if delay is None:
                    # A write that did commit before its error leaves the
                    # reservation row in the wanted state (a retry then finds
                    # nothing to claim): the deposit is final after all.
                    if await _reservation_status(deposit) == (
                        "charged" if charge else "released"
                    ):
                        break
                    # Kept: the deposit is still the connection's, and a later
                    # attempt (the connection's end) tries again. Failing that,
                    # its lease ends with this task and the stale-reservation
                    # sweeper releases it.
                    return None
                await asyncio.sleep(delay)
        # Cleared only once the database agreed.
        state.h2_deposit = None
    outcome = "charged" if charge else "released"
    logger.info(
        f"confidential ws: connection deposit {outcome}",
        extra={
            "sid": _short(state.sid),
            "deposit_msat": deposit.reserved_msats,
            "reason": reason,
        },
    )
    return {
        "sid": state.sid,
        "msat": deposit.reserved_msats,
        "outcome": outcome,
        "reason": reason,
        "cost_msats": deposit.reserved_msats if charge else 0,
        "balance_msats": balance,
        "time": int(time.time()),
    }


def _evicted_frame(state: SessionState) -> dict[str, Any]:
    """The last frame of a connection a newer setup closed: ``unused`` when
    it had no settled request (its deposit is then charged, §8.4)."""
    frame: dict[str, Any] = {"type": "closed", "reason": "evicted"}
    if state.h2_settled == 0:
        frame["unused"] = True
    return frame


def _with_deposit(
    frame: dict[str, Any],
    deposit: dict[str, Any] | None,
    request: dict[str, Any] | None = None,
) -> str:
    """``frame`` (the connection's last: ``closed`` or ``error``) as text,
    carrying the deposit's outcome and the outcome of a request finalized
    without a receipt (§12.10), each signed like a receipt."""
    if deposit is not None:
        frame = {
            **frame,
            "deposit": deposit,
            "deposit_json": canonical_json(deposit).decode("utf-8"),
            "deposit_sig": sign_payload(deposit),
            "sig_scheme": "schnorr-secp256k1",
        }
    if request is not None:
        frame = {
            **frame,
            "request_outcome": request,
            "request_outcome_json": canonical_json(request).decode("utf-8"),
            "request_outcome_sig": sign_payload(request),
            "sig_scheme": "schnorr-secp256k1",
        }
    return json.dumps(frame)


async def _h2_request_refused(state: SessionState) -> None:
    """The sidecar refused the request in flight before any of its records
    existed: release its reservation in full and free its number."""
    state.engaged = False
    await _finalize(state)
    if state.billing is not None and not state.finalized:
        # The release failed in the node's database. Forgetting the billing
        # here would leave the reservation held with no owner until its
        # lease ran out: keep it on the connection, whose end releases it
        # again, and end the connection as the node's failure.
        state.h2_node_failed = True
        _node_error(state, 500, "could not release the refused request")
        return
    # A refusal is told by ``request_refused`` itself, not by an outcome.
    state.h2_unsettled = None
    state.billing = None
    state.body_released = False
    state.released_at = None
    state.finalized = False
    state.h2_failed = None
    state.attestation_hash = ""
    state.h2_lifetime = None
    state.h2_n -= 1
    state.h2_refused += 1
    if state.h2_refused > MAX_REFUSED_IN_A_ROW:
        # The client's doing, not the node's: no ``fault``.
        _node_error(
            state,
            429,
            f"more than {MAX_REFUSED_IN_A_ROW} refused requests in a row",
            node_fault=False,
        )
    # The idle time still counts from ``head_written`` or the last
    # settlement: refused requests must not keep an unused connection (and
    # its session slot) alive past the deposit's lease.
    state.h2_moved.set()


def _h2_request_done(state: SessionState) -> None:
    """The request in flight is finalized with a receipt: idle again."""
    state.billing = None
    state.body_released = False
    state.released_at = None
    state.engaged = False
    state.finalized = False
    state.h2_failed = None
    state.attestation_hash = ""
    state.h2_lifetime = None
    state.h2_settled += 1
    state.h2_idle_since = state.h2_idle_from = asyncio.get_running_loop().time()
    state.h2_moved.set()


def _h2_deadline(state: SessionState, started: float) -> float:
    """Loop time at which a connection is cut off. With a request
    in flight, v2's limits counted from the request; before the connection
    head is written, v2's setup-phase limit; idle (no request in flight since
    ``head_written`` or the last settlement), the offer's ``idle_timeout_s``,
    which is never longer than the sidecar's own idle limit. While the
    connection deposit is held, never past its lease less the settlement
    grace: the reservation of the first request runs outside these limits
    (a Cashu redemption runs to its end), and a lease that ran out before
    the connection's end would leave the deposit to the stale-reservation
    sweeper, which only releases."""
    deadline = _h2_phase_deadline(state, started)
    if state.h2_deposit is not None and state.h2_deposit_lifetime is not None:
        deadline = min(deadline, state.h2_deposit_lifetime.deadline - SETTLE_GRACE_S)
    return deadline


def _h2_phase_deadline(state: SessionState, started: float) -> float:
    if state.h2_idle_since is None:
        # The connection head is not written yet (armed time included; in
        # framing "1.1" request 1 is already accepted).
        return started + SESSION_TIMEOUT_S
    if state.billing is not None:
        if state.released_at is None:
            return state.h2_request_at + SESSION_TIMEOUT_S
        deadline = state.released_at + POST_RELEASE_TIMEOUT_S
        if state.h2_lifetime is not None:
            deadline = min(deadline, state.h2_lifetime.deadline - SETTLE_GRACE_S)
        return deadline
    # The sidecar's limit is at least ``MIN_SIDECAR_IDLE_S`` (``h2_block``),
    # so the margin is never shrunk. Counted from ``h2_idle_from``: the first
    # idle time from the provider's first byte, not from the head.
    idle_from = (
        state.h2_idle_from if state.h2_idle_from is not None else state.h2_idle_since
    )
    return idle_from + min(
        state.h2_idle_timeout,
        state.h2_idle_secs - SIDECAR_IDLE_MARGIN_S,
    )


async def _h2_reserve(msg: Any, state: SessionState) -> str:
    """Validate a ``request``, freeze its offer's rates and reserve, exactly
    as a v2 setup does. Returns the frame for the sidecar (no credential, no
    offer signature, no fees). Raises ``SetupError``; nothing is held then."""
    if state.billing is not None:
        raise ProtocolError(
            409, "a request is already in flight (requests are sequential)"
        )
    if state.framing == "1.1" and state.h2_n >= 1:
        raise ProtocolError(409, 'a framing "1.1" connection carries one request')
    if state.framing == "2" and state.h2_idle_since is None:
        raise ProtocolError(409, 'a framing "2" request comes after head_written')
    try:
        side = await asyncio.wait_for(cached_sidecar_offer(), SIDECAR_OFFER_WAIT_S)
        cap = int(side.get("max_tokens_cap", 4096))
    except Exception as exc:
        logger.warning("confidential ws: sidecar offer unavailable: %s", exc)
        unavailable = SetupError(503, "confidential sidecar unavailable")
        unavailable.node_fault = True
        raise unavailable from exc
    validate_h2_request(msg, cap, state.h2_n + 1)
    images = msg.get("kind") == "images"
    if images:
        served = images_endpoint(side) is not None
        if served and state.framing == "2":
            block = h2_block(side)
            served = block is not None and "images" in h2_kinds(block, True)
        if not served:
            raise SetupError(
                400, "this connection serves no confidential image requests"
            )
    if state.offer_terms is not None:
        try:
            # Judged against what the node would sign now, also on a node
            # nobody fetched an offer from lately.
            await asyncio.wait_for(
                refresh_offer_for_request(msg["offer_sig"]), SIDECAR_OFFER_WAIT_S
            )
        except asyncio.TimeoutError:
            logger.warning("confidential ws: the current offer took too long")
        try:
            check_request_offer(msg["offer_sig"], state.offer_terms)
        except BillingError as exc:
            raise SetupError(exc.status, str(exc), exc.detail) from exc
    # The session fee pays for the handshake: due until the connection's
    # first settlement.
    fee_due = state.h2_settled == 0
    # The reservation's lease runs from this request, not from the connection.
    lifetime = _session_lifetime()
    request_lifetime.set(lifetime)
    try:
        if images:
            billing = await reserve_image(
                msg.get("auth", "") or "",
                msg["model"],
                msg["variant"],
                msg["count"],
                msg["offer_sig"],
                accepted_fee_msat=msg.get("session_fee_msat"),
                accepted_abandon_fee_msat=msg.get("abandon_fee_msat"),
                session_fee_due=fee_due,
            )
        else:
            billing = await reserve(
                msg.get("auth", "") or "",
                msg["model"],
                msg["max_tokens"],
                msg["offer_sig"],
                accepted_fee_msat=msg.get("session_fee_msat"),
                accepted_abandon_fee_msat=msg.get("abandon_fee_msat"),
                session_fee_due=fee_due,
            )
    except BillingError as exc:
        refused = SetupError(exc.status, str(exc), exc.detail)
        refused.credential = exc.credential
        refused.node_fault = exc.node_fault
        raise refused from exc
    except SQLAlchemyError as exc:
        # The node's database (a session that could not be opened, a write
        # that failed): the node's own failure, whatever the request named.
        logger.exception("confidential ws: reservation hit a database error")
        failed = SetupError(503, "reservation failed")
        failed.node_fault = True
        raise failed from exc
    except Exception as exc:
        # Not one of the reservation path's own failures (those are
        # ``BillingError`` with ``node_fault``): the request's content may
        # have brought it about, so it returns no deposit.
        logger.exception("confidential ws: reservation failed")
        raise SetupError(500, "reservation failed") from exc
    state.billing = billing
    state.finalized = False
    state.h2_failed = None
    state.body_released = False
    state.released_at = None
    state.engaged = False
    state.attestation_hash = ""
    state.h2_n = msg["n"]
    state.h2_unsettled = None
    state.h2_deposit_for_request = False
    state.h2_request_at = asyncio.get_running_loop().time()
    state.h2_request_ok_at = None
    state.h2_client_wait = 0.0
    state.h2_lifetime = lifetime
    logger.info(
        "confidential ws: request reserved",
        extra={
            "sid": _short(state.sid),
            "n": state.h2_n,
            "kind": getattr(billing, "kind", "chat"),
            "model": billing.model_id,
            "reserved_msats": billing.reserved_msats,
        },
    )
    if images:
        return json.dumps(
            {
                **{k: msg[k] for k in _H2_IMAGE_REQUEST_FIELDS if k in msg},
                "kind": "images",
                "count": billing.count,
                "suffix": billing.suffix,
            }
        )
    # The sidecar renders (and π_WIN binds) the suffix with the id the
    # provider is sent; the client named the public id.
    forward = {k: msg[k] for k in _H2_REQUEST_FIELDS if k in msg}
    forward["model"] = _pinned(billing)
    return json.dumps(forward)


async def _h2_client_to_sidecar(
    websocket: WebSocket, upstream: Any, state: SessionState
) -> None:
    """The client pump of a connection: everything is relayed, except that a
    ``request`` frame goes to the session task (which reserves) and only its
    credential-free copy reaches the sidecar. Nothing later is forwarded
    until that is decided, so the request's records follow its ``request``."""
    loop = asyncio.get_running_loop()
    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                if state.h2_hello_at is None and state.h2_idle_since is None:
                    # The ClientHello: the handshake runs until ``head_written``.
                    state.h2_hello_at = loop.time()
                await upstream.send(message["bytes"])
                continue
            text = message.get("text")
            if text is None:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                msg = None
            except ValueError:
                # Valid JSON the node cannot convert (an integer past
                # Python's digit limit): the client's malformed frame. The
                # client ends the connection, as when it leaves; it must not
                # escape this pump and read as the sidecar's socket failing.
                await _send_error(websocket, 400, "malformed frame")
                break
            kind = msg.get("type") if isinstance(msg, dict) else None
            if kind == "setup":
                await _send_error(websocket, 400, "duplicate setup")
                await _close(websocket, 1008, "duplicate setup")
                break
            if kind == "request":
                if len(text) > MAX_SETUP_TEXT:
                    await _send_error(websocket, 413, "request frame too large")
                    break
                reply: asyncio.Future[str | None] = loop.create_future()
                state.h2_requests.put_nowait((msg, reply))
                forward = await reply
                if forward is None:
                    break
                if forward:
                    await upstream.send(forward)
                # An empty string: the node refused the request and told the
                # client; the connection goes on.
                continue
            await upstream.send(text)
        # The client left (or the node ended the connection). Said before
        # the sidecar's socket is closed below: its end from here on is this
        # pump's doing, not a failure of the sidecar.
        state.h2_client_gone = True
    except (WebSocketDisconnect, RuntimeError):
        state.h2_client_gone = True
    except websockets.ConnectionClosed as exc:
        # The sidecar's socket ended under a frame being forwarded to it.
        state.h2_sidecar_gone = True
        _note_sidecar_end(state, exc)
    finally:
        await _close(upstream, 1000)


async def _run_h2_session(
    websocket: WebSocket, upstream: Any, state: SessionState, started: float
) -> None:
    """Relay a connection (either framing). Reservations are made here, in the
    session's own task (the reservation's lease is renewed while its owner
    task lives), one per ``request``."""
    loop = asyncio.get_running_loop()
    client_pump = asyncio.create_task(_h2_client_to_sidecar(websocket, upstream, state))
    sidecar_pump = asyncio.create_task(
        _sidecar_to_client(websocket, upstream, state, close_client=False)
    )
    next_request: asyncio.Future[Any] | None = None
    moved: asyncio.Future[Any] | None = None
    cut = False
    # How a connection that carried no request ended (the deposit's reason),
    # and the node's own last frame, when it is the one ending the connection.
    ended = "unused"
    last: dict[str, Any] | None = None
    try:
        while True:
            if node_stopping():
                last = state.h2_node_error or _stopping_frame()
                cut = True
                break
            if next_request is None:
                next_request = asyncio.ensure_future(state.h2_requests.get())
            if moved is None:
                moved = asyncio.ensure_future(state.h2_moved.wait())
            remaining = _h2_deadline(state, started) - loop.time()
            done, _ = await asyncio.wait(
                {client_pump, sidecar_pump, next_request, moved},
                timeout=max(remaining, 0.0),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if client_pump in done or sidecar_pump in done:
                if not state.h2_client_gone and not sidecar_pump.done():
                    # The client pump ended on the sidecar's socket (a frame
                    # it could not forward): hear the sidecar pump out first,
                    # so a last ``closed`` or ``error`` still counts and the
                    # verdict does not depend on which pump finished first.
                    await asyncio.wait({sidecar_pump}, timeout=SIDECAR_DRAIN_S)
                if _sidecar_lost(state):
                    # The sidecar's socket ended with no ``error`` or
                    # ``closed`` while the client was still there. (A pump
                    # that ended because the client's socket did is the
                    # client leaving, not a failure of the sidecar.)
                    state.h2_fault = state.h2_fault or "sidecar_failure"
                    last = _error_frame(502, "confidential sidecar connection lost")
                    last["fault"] = "node"
                break
            if moved in done:
                # The deadline moved: wait again on the new one.
                state.h2_moved.clear()
                moved = None
                if state.h2_node_error is not None:
                    # The node's own failure: end the sidecar's session too.
                    last = state.h2_node_error
                    cut = True
                    break
                if state.h2_terminal:
                    # The sidecar's last word: the session is over.
                    break
                if state.h2_client_gone:
                    # A send to the client failed: the sidecar pump still
                    # reads what the sidecar wrote before the close.
                    break
                if state.h2_evicted and (
                    state.billing is None
                    or (state.h2_settled == 0 and not state.body_released)
                ):
                    # A newer setup took this connection's slot: an idle used
                    # one, or an unused one past the minimum age (its deposit
                    # is charged; a stalled first request is released).
                    ended = "evicted"
                    last = _evicted_frame(state)
                    cut = True
                    break
            if next_request in done:
                msg, reply = next_request.result()
                next_request = None
                if state.h2_evicted:
                    # A newer setup took the slot: the connection ends as
                    # evicted, the request is never reserved.
                    reply.set_result(None)
                    ended = "evicted"
                    last = _evicted_frame(state)
                    cut = True
                    break
                state.h2_reserving = True
                try:
                    forward = await _h2_reserve(msg, state)
                except SetupError as exc:
                    state.h2_reserving = False
                    logger.warning("confidential ws: rejecting request: %s", exc)
                    if exc.status >= 500 and exc.node_fault and not exc.credential:
                        # The node's own failure (its database, the sidecar
                        # offer it could not fetch, its pricing mode): a
                        # connection that then ends without a settlement,
                        # before another request was accepted, gets its
                        # deposit back. A refusal about what the request
                        # names (its model, parameters, offer, or credential:
                        # a Cashu token whose mint does not answer, the wallet
                        # lock its redemption waited for) never does, whatever
                        # its status: the client chose those and could
                        # otherwise end any connection deposit-free.
                        state.h2_refused_5xx = True
                    state.h2_refused += 1
                    if not exc.fatal and state.h2_refused > MAX_REFUSED_IN_A_ROW:
                        exc = ProtocolError(
                            429,
                            f"more than {MAX_REFUSED_IN_A_ROW} refused requests in a row",
                        )
                    if exc.fatal:
                        last = _error_frame(exc.status, str(exc), exc.detail)
                        reply.set_result(None)
                        cut = True
                        break
                    # Refused before any of its records were sent (the client
                    # waits for ``request_ok``): nothing is held, the
                    # connection stays, and the request's number is free.
                    refused = {
                        "type": "request_refused",
                        "n": msg.get("n") if isinstance(msg, dict) else None,
                        "status": exc.status,
                        "reason": str(exc),
                        # Whether this refusal marks the connection for
                        # §12.10 row 6 (the node's own failure): the client
                        # holds the deposit's outcome to it.
                        "node_fault": bool(
                            exc.status >= 500 and exc.node_fault and not exc.credential
                        ),
                    }
                    if exc.detail is not None:
                        refused["detail"] = exc.detail
                    try:
                        await websocket.send_text(json.dumps(refused))
                    except Exception:
                        reply.set_result(None)
                        break
                    # (The idle time is not restarted: it counts from
                    # ``head_written`` or the last settlement.)
                    reply.set_result("")
                    continue
                state.h2_reserving = False
                reply.set_result(forward)
                continue
            if loop.time() >= _h2_deadline(state, started):
                if state.billing is None and state.h2_idle_since is not None:
                    # No request in flight for ``idle_timeout_s``: an orderly
                    # end. Nothing is held, except the deposit of a
                    # connection that never carried a request.
                    logger.info(
                        "confidential ws: connection idle, closing",
                        extra={"sid": _short(state.sid), "requests": state.h2_n},
                    )
                    ended = "idle"
                    last = {"type": "closed", "reason": "idle"}
                else:
                    logger.warning(
                        "confidential ws: session time limit reached",
                        extra={"sid": _short(state.sid), "n": state.h2_n},
                    )
                    ended = "setup_timeout"
                    last = _error_frame(408, "session time limit reached")
                cut = True
                break
        if cut:
            # As for v2's time limit: end the sidecar session, then hear its
            # last frames before the money decision.
            client_pump.cancel()
            await _drain_sidecar(upstream, sidecar_pump, SIDECAR_DRAIN_S)
        elif not state.h2_terminal:
            remaining = _h2_deadline(state, started) - loop.time()
            await asyncio.wait({sidecar_pump}, timeout=min(10.0, max(remaining, 0)))
            if last is None and _sidecar_lost(state):
                # The sidecar's socket was found gone only now.
                state.h2_fault = state.h2_fault or "sidecar_failure"
                last = _error_frame(502, "confidential sidecar connection lost")
                last["fault"] = "node"
    finally:
        for task in (client_pump, sidecar_pump, next_request, moved):
            if task is not None and not task.done():
                task.cancel()
        settling = state.h2_settling
        if settling is not None and not settling.done():
            # A settlement still writing (it outlived the pump's cancel):
            # it releases the deposit and signs the receipt itself; judging
            # the deposit before it ends would read the request as
            # abandoned or received.
            await asyncio.wait({settling}, timeout=SETTLE_GRACE_S)
        if (
            node_stopping()
            and state.h2_ready
            and (
                state.h2_deposit is not None
                or (state.billing is not None and not state.finalized)
            )
        ):
            # Row 14, decided here once for both: the deposit and a request
            # whose settlement has not begun go back, also one the provider
            # already has.
            state.h2_stopping = True
            last = state.h2_node_error or _stopping_frame()
        deposit = await _h2_end_deposit(state, ended)
        # The connection's last frame: the node's own, else the sidecar's
        # (``error`` or ``closed``), with the deposit's outcome.
        if last is None:
            last = state.h2_last_frame
        if last is None:
            # Neither side had a last word (the client left): an orderly end,
            # with the deposit's outcome when there is one (§12.9).
            last = {"type": "closed", "reason": "ended"}
        # The money first: the client may be gone, and telling it must not
        # stand between a reservation and its end.
        await _finalize(state)
        if last is not None:
            try:
                await websocket.send_text(
                    _with_deposit(last, deposit, state.h2_unsettled)
                )
            except Exception:
                pass
        await _close(upstream, 1000)
        await _close(websocket, 1000)
        logger.info(
            "confidential ws: connection ended",
            extra={
                "sid": _short(state.sid),
                "http": state.framing,
                "requests": state.h2_n,
                "settled": state.h2_settled,
            },
        )


def _stopping_frame() -> dict[str, Any]:
    frame = _error_frame(503, "the node is stopping")
    frame["fault"] = "node"
    return frame


async def end_connections() -> None:
    """The node is stopping: every connection ends now, while its client can
    still be sent the signed outcomes. Returns when all have."""
    while _slot_holders:
        for state in _slot_holders:
            state.h2_moved.set()
        await asyncio.sleep(0.05)


def _sidecar_lost(state: SessionState) -> bool:
    """The sidecar's socket ended without a last frame while the client was
    still connected and the node had not ended the connection itself."""
    return (
        state.h2_sidecar_gone
        and not state.h2_client_gone
        and not state.h2_terminal
        and state.h2_node_error is None
        and not state.h2_evicted
    )


async def _h2_end_deposit(state: SessionState, ended: str) -> dict[str, Any] | None:
    """The connection is ending: charge or release a deposit still held
    (``_h2_deposit_verdict``) and return its outcome. When it is charged for
    a request the client abandoned, that request's reservation is released in
    full: the deposit is the price of the unused handshake, and the abandon
    fee would be the same price a second time."""
    if state.h2_deposit is None:
        return None
    # The verdict is read under the lock (``decide``), after any settlement
    # that was writing has finished.
    out = await _h2_finish_deposit(
        state, False, "", decide=lambda: _h2_deposit_verdict(state, ended)
    )
    charge = out is not None and out["outcome"] == "charged"
    reason = out["reason"] if out is not None else ""
    if charge and out is not None and state.billing is not None:
        # Only a deposit the database charged pays for the request: one that
        # could not be charged leaves the request to its own outcome (the
        # abandon fee when the sidecar ran it).
        state.engaged = False
        state.h2_deposit_for_request = True
    if out is not None and reason == "evicted":
        # Why: the evictable unused connections its address held (signed
        # with the outcome).
        out["evicted"] = {"unused_at_address": state.h2_evict_unused_at}
    return out


# ---------------------------------------------------------------------------
# /zk
# ---------------------------------------------------------------------------


@confidential_ws_router.websocket("/v1/confidential/zk")
async def confidential_zk_proxy(
    websocket: WebSocket,
    proof: str = "",
    sid: str = "",
    session_id: str = "",
    zk_token: str = "",
) -> None:
    global _active_zk
    await websocket.accept()
    # The connection's sid: ``sid`` (PROTOCOL-V3.md §12.2); ``session_id`` is
    # the older name of the same parameter, read when ``sid`` is absent.
    session_id = sid or session_id
    if not _SID_RE.fullmatch(session_id or "") or not _PROOF_RE.fullmatch(proof or ""):
        await websocket.close(code=1008, reason="invalid sid or proof")
        return
    # Only a session that passed setup (credential checked, reservation held)
    # on this node may open proof channels; anything else never reaches the
    # sidecar.
    state = _live_sids.get(session_id)
    if state is None or not hmac.compare_digest(
        zk_token.encode(), state.zk_token.encode()
    ):
        await websocket.close(code=1008, reason="unknown session")
        return
    if state.zk_open >= MAX_ZK_CONNS_PER_SESSION or _active_zk >= MAX_ZK_CONNS:
        await _close(websocket, 1013, "too many proof connections")
        return
    _active_zk += 1
    state.zk_open += 1
    try:
        cap = _ZK_PROXY_CAP_S + state.h2_max_lifetime
        await _zk_proxy(websocket, proof, session_id, state.ended, cap, state)
    finally:
        _active_zk -= 1
        state.zk_open -= 1


async def _zk_proxy(
    websocket: WebSocket,
    proof: str,
    session_id: str,
    ended: asyncio.Event,
    cap: float = _ZK_PROXY_CAP_S,
    state: "SessionState | None" = None,
) -> None:
    loop = asyncio.get_running_loop()

    def moved() -> None:
        # The connection's 2PC or proof channel is at work (``_unused_busy``).
        if state is not None:
            state.zk_active_at = loop.time()

    try:
        # No keepalive pings on this loopback hop: while the client's link is
        # slower than the sidecar's (the 2PC sends tens of MB), this proxy stops
        # reading from the sidecar, its pongs queue unread and a ping timeout
        # would kill a healthy session.
        upstream = await websockets.connect(
            _sidecar_ws_url("/zk", f"proof={proof}&sid={session_id}"),
            extra_headers=sidecar_headers(),
            max_size=_WS_MAX_SIZE,
            open_timeout=10,
            ping_interval=None,
        )
    except Exception:
        await websocket.close(code=1011, reason="sidecar unreachable")
        return

    async def client_to_sidecar() -> None:
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                data = message.get("bytes")
                moved()
                await upstream.send(
                    data if data is not None else message.get("text", "")
                )
        except (WebSocketDisconnect, RuntimeError, websockets.ConnectionClosed):
            pass
        finally:
            await _close(upstream, 1000)

    async def sidecar_to_client() -> None:
        try:
            async for frame in upstream:
                moved()
                if isinstance(frame, bytes):
                    await websocket.send_bytes(frame)
                else:
                    await websocket.send_text(frame)
        except (websockets.ConnectionClosed, RuntimeError):
            pass
        finally:
            try:
                await websocket.close()
            except Exception:
                pass

    # Both directions must finish: the proof protocol's final flush would be
    # lost if one side were cancelled on the other's completion.
    tasks = {
        asyncio.create_task(client_to_sidecar()),
        asyncio.create_task(sidecar_to_client()),
    }
    # A pre-warmed session keeps its 2PC and proof channels open until it is
    # claimed, and π_C3S runs after the response: a channel lives as long as
    # its session. When the session ends (settled, released or timed out) its
    # proxies are closed too; the cap is only a backstop past both phases.
    both = asyncio.create_task(asyncio.wait(tasks))
    session_end = asyncio.create_task(ended.wait())
    await asyncio.wait(
        {both, session_end},
        timeout=cap,
        return_when=asyncio.FIRST_COMPLETED,
    )
    for task in (*tasks, both, session_end):
        if not task.done():
            task.cancel()
    await _close(upstream, 1000)
    await _close(websocket, 1000)


__all__ = ["confidential_ws_router"]
