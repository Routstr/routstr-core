"""Protocol v3 connections, node side (PROTOCOL-V3.md §3, §8, §12).

A connection is one two-party handshake; it carries requests: many, one
after another, on framing ``"2"``, exactly one on framing ``"1.1"``. The
setup reserves the connection deposit; each ``request`` is validated,
reserved and settled on its own. These tests hold the node to the money rules
of §12.10: when the deposit is released or charged, that the session fee is
due once per connection, and what a refused request leaves behind.

``test_confidential.py`` has the harness (a scripted sidecar and a ledger
that stands in for the node's billing) and the rules of a single request.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import routstr.confidential as conf
import routstr.confidential_ws as cws
from routstr.core.settings import settings

# ruff: noqa: F811  (the imported fixtures are requested by name)
from .test_confidential import (  # noqa: F401
    _HEAD,
    FEES,
    H2,
    IMAGE_PRICE,
    IMAGE_SUFFIX,
    RATES,
    SID,
    SIDE_OFFER,
    SIG,
    _app,
    _attest,
    _closed,
    _Conn,
    _connect,
    _ConnectRecorder,
    _current_sig,
    _error_usage,
    _flat_usage,
    _fresh_module_state,
    _IdleClient,
    _image_request,
    _Ledger,
    _QueueSidecar,
    _ready,
    _refused_setup,
    _released,
    _request,
    _request_ok,
    _run_request,
    _settled,
    _setup,
    _Up,
    _usage,
    _use_sidecar,
    _verify_schnorr,
    billing_db,
    fee_settings,
    node_identity,
)

DEP = 700
_FEE = {"session_fee_msat": FEES[0], "abandon_fee_msat": FEES[1]}


def _deposit(frame: dict[str, Any]) -> tuple[Any, Any, Any]:
    """(outcome, reason, msat) of the deposit a last frame reports."""
    dep = frame.get("deposit") or {}
    return dep.get("outcome"), dep.get("reason"), dep.get("msat")


# ---------------------------------------------------------------------------
# offer
# ---------------------------------------------------------------------------


async def _offer(monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any]) -> Any:
    async def sidecar_offer() -> dict[str, Any]:
        return {
            "v": 3,
            "twopc": "split-public-3",
            "upstream_host": "api.venice.ai",
            "head_template": "POST /api/v1/chat/completions HTTP/1.1\r\n\r\n",
            "key_length": 42,
            "max_tokens_cap": 4096,
            **extra,
        }

    monkeypatch.setattr(settings, "http_url", "https://node.example.com")
    cand = conf.Candidate(object(), _Up("https://api.venice.ai/api/v1"))
    monkeypatch.setattr(conf, "cached_sidecar_offer", sidecar_offer)
    monkeypatch.setattr(conf, "offered_models", lambda side: {"m": cand})
    monkeypatch.setattr(conf, "price_entry", lambda mid, c: dict(RATES))
    return await conf.build_offer()


async def test_offer_is_a_v3_offer(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    _secret, pub_hex = node_identity
    offer = await _offer(monkeypatch, {"http": ["2", "1.1"], "h2": H2})
    signed = json.loads(offer["sig_payload"])
    for o in (offer, signed):
        # Exactly this version (no list), the sidecar's framings in its
        # order, its h2 block and key-schedule protocol.
        assert o["v"] == 3 and o["twopc"] == "split-public-3"
        assert o["http"] == ["2", "1.1"] and o["h2"] == H2
        # Connection terms are top-level: they hold for both framings.
        assert o["connection_deposit_msat"] == 1000 and o["idle_timeout_s"] == 120
        assert "connection_deposit_msat" not in o["h2"]
        # The minimum age before an unused connection may be evicted.
        assert o["evict_unused_after_s"] == settings.confidential_evict_unused_after_s
    assert _verify_schnorr(offer["sig_payload"], offer["sig"], pub_hex)
    terms = conf.signed_offer_terms(offer["sig"])
    assert terms is not None and terms.http == ("2", "1.1") and terms.h2 == H2
    assert terms.connection_deposit_msat == 1000 and terms.idle_timeout_s == 120
    assert terms.evict_unused_after_s == settings.confidential_evict_unused_after_s
    assert '"evict_unused_after_s"' in terms.connection


async def test_offer_publishes_the_eviction_age(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    for value in (0, 45):
        monkeypatch.setattr(settings, "confidential_evict_unused_after_s", value)
        offer = await _offer(monkeypatch, {})
        assert json.loads(offer["sig_payload"])["evict_unused_after_s"] == value


@pytest.mark.parametrize("extra", [{}, {"http": ["1.1"]}, {"http": ["1.1"], "h2": H2}])
async def test_offer_without_framing_2_has_no_h2_block(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], extra: dict
) -> None:
    """A sidecar that serves (or currently serves) only HTTP/1.1: the offer
    lists that framing, still with a deposit and an idle timeout."""
    offer = await _offer(monkeypatch, extra)
    assert offer["http"] == ["1.1"] and "h2" not in offer
    assert offer["v"] == 3 and offer["connection_deposit_msat"] == 1000
    assert "h2" not in json.loads(offer["sig_payload"])


async def test_the_node_logs_a_change_of_the_framings_it_serves(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    warned: list[str] = []
    monkeypatch.setattr(conf.logger, "warning", lambda msg, *a, **k: warned.append(msg))
    both = {"http": ["2", "1.1"], "h2": dict(H2)}
    await _offer(monkeypatch, both)
    await _offer(monkeypatch, both)
    assert not any("framings" in w for w in warned)
    await _offer(monkeypatch, {"http": ["1.1"]})
    await _offer(monkeypatch, both)
    changes = [w for w in warned if "framings" in w]
    assert len(changes) == 2
    assert "['2', '1.1']" in changes[0] and "['1.1']" in changes[0]
    assert changes[1].index("['1.1']") < changes[1].index("['2', '1.1']")


@pytest.mark.parametrize(
    "extra",
    [
        {"http": []},
        {"http": "2"},
        {"http": ["2"]},  # "2" needs the h2 block
        {"http": ["2", "2"], "h2": H2},
        {"http": ["1.1", "3"]},
        {"http": [2], "h2": H2},
    ],
)
async def test_offer_refuses_a_malformed_framing_list(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], extra: dict
) -> None:
    with pytest.raises(conf.OfferRefused):
        await _offer(monkeypatch, extra)


def test_connection_deposit_default_and_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unset: the largest of the abandon fee, the session fee and 1000 msat.
    Set: that value (0 = no deposit), at least the node's minimum request."""
    monkeypatch.setattr(settings, "min_request_msat", 1)
    assert conf.connection_deposit_msat() == 1000
    monkeypatch.setattr(settings, "confidential_session_fee_msat", 3000)
    assert conf.connection_deposit_msat() == 3000
    monkeypatch.setattr(settings, "confidential_abandon_fee_msat", 5000)
    assert conf.connection_deposit_msat() == 5000
    # An abandon fee below the session fee counts as the session fee.
    monkeypatch.setattr(settings, "confidential_abandon_fee_msat", 100)
    assert conf.connection_deposit_msat() == 3000
    monkeypatch.setattr(settings, "confidential_session_fee_msat", 200)
    assert conf.connection_deposit_msat() == 1000
    monkeypatch.setattr(settings, "confidential_connection_deposit_msat", 2500)
    assert conf.connection_deposit_msat() == 2500
    monkeypatch.setattr(settings, "min_request_msat", 4000)
    assert conf.connection_deposit_msat() == 4000
    monkeypatch.setattr(settings, "confidential_connection_deposit_msat", 0)
    assert conf.connection_deposit_msat() == 0


def test_idle_timeout_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    side = {"http": ["2", "1.1"], "h2": H2}
    monkeypatch.setattr(settings, "confidential_idle_timeout_s", 90)
    assert conf.idle_timeout_s(side) == 90
    # Below the sidecar's own idle limit while it serves framing "2", by a
    # margin: the sidecar's idle time starts earlier, and a request the node
    # accepts at its last moment must still reach the sidecar in time…
    monkeypatch.setattr(settings, "confidential_idle_timeout_s", 900)
    assert conf.idle_timeout_s(side) == 300 - conf.SIDECAR_IDLE_MARGIN_S
    assert conf.idle_timeout_s({**side, "h2": {**H2, "idle_secs": 45}}) == 35
    monkeypatch.setattr(settings, "confidential_idle_timeout_s", 300)
    assert conf.idle_timeout_s(side) == 290
    monkeypatch.setattr(settings, "confidential_idle_timeout_s", 900)
    # …and unbounded by it otherwise; never below 10 s.
    assert conf.idle_timeout_s({"http": ["1.1"], "h2": H2}) == 900
    monkeypatch.setattr(settings, "confidential_idle_timeout_s", 3)
    assert conf.idle_timeout_s(side) == 10
    # The smallest sidecar limit served keeps the whole margin: 20 s gives 10.
    monkeypatch.setattr(settings, "confidential_idle_timeout_s", 900)
    assert conf.idle_timeout_s({**side, "h2": {**H2, "idle_secs": 20}}) == 10
    # A block naming no limit is the sidecar's default.
    no_limit = {k: v for k, v in H2.items() if k != "idle_secs"}
    assert conf.idle_timeout_s({**side, "h2": no_limit}) == (
        conf.DEFAULT_SIDECAR_IDLE_S - conf.SIDECAR_IDLE_MARGIN_S
    )


@pytest.mark.parametrize("idle", [19, 10, 0, -1, "300", 20.5, None, True])
async def test_framing_2_is_not_offered_from_a_sidecar_idle_limit_below_20(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], idle: Any
) -> None:
    """The node's idle time is at most ``h2.idle_secs - 10`` and at least 10
    s, which needs ``h2.idle_secs >= 20``. Below that (or not an integer) the
    node does not offer framing "2" from the sidecar offer, and logs it,
    rather than shrink the margin; its idle time is then never above the
    sidecar's limit less the margin, as it never offers that framing."""
    warned: list[str] = []
    monkeypatch.setattr(conf.logger, "warning", lambda msg, *a, **k: warned.append(msg))
    monkeypatch.setattr(conf, "_WARNED", set())
    side = {"http": ["2", "1.1"], "h2": {**H2, "idle_secs": idle}}
    offer = await _offer(monkeypatch, side)
    assert offer["http"] == ["1.1"] and "h2" not in offer
    assert "h2" not in json.loads(offer["sig_payload"])
    assert any("idle_secs" in w for w in warned)
    assert conf.h2_block(side) is None
    assert conf.sidecar_framings(side) == ["1.1"]
    # A setup asking for framing "2" from it is refused (``_open_h2_session``
    # checks ``sidecar_framings``); one that serves only "2" serves nothing.
    with pytest.raises(conf.OfferRefused):
        conf.sidecar_framings({"http": ["2"], "h2": {**H2, "idle_secs": idle}})


async def test_framing_2_is_offered_from_a_sidecar_idle_limit_of_20(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    monkeypatch.setattr(settings, "confidential_idle_timeout_s", 900)
    offer = await _offer(
        monkeypatch, {"http": ["2", "1.1"], "h2": {**H2, "idle_secs": 20}}
    )
    assert offer["http"] == ["2", "1.1"] and offer["h2"]["idle_secs"] == 20
    assert offer["idle_timeout_s"] == 20 - conf.SIDECAR_IDLE_MARGIN_S


async def test_offer_lists_images_on_framing_2_only_with_an_images_block(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    side_h2 = {**H2, "kinds": ["chat", "images"]}
    # The sidecar serves images on framing "2", the node prices none: chat
    # only, and the block is the one a chat-only sidecar gives.
    offer = await _offer(monkeypatch, {"http": ["2", "1.1"], "h2": side_h2})
    assert "kinds" not in offer["h2"] and "images" not in offer
    # With priced image variants the signed block lists both kinds.
    block = {"head_template": "POST /api/v1/image/generate HTTP/1.1\r\n\r\n"}
    monkeypatch.setattr(conf, "images_offer_block", lambda side, pct: block)
    offer = await _offer(monkeypatch, {"http": ["2", "1.1"], "h2": side_h2})
    assert offer["h2"]["kinds"] == ["chat", "images"] and offer["images"] == block
    assert json.loads(offer["sig_payload"])["h2"]["kinds"] == ["chat", "images"]
    # A sidecar that keeps images on framing "1.1": the node does not add them.
    offer = await _offer(monkeypatch, {"http": ["2", "1.1"], "h2": H2})
    assert "kinds" not in offer["h2"] and offer["images"] == block
    assert conf.h2_kinds({"kinds": ["images"]}, True) == ["chat"]
    assert conf.h2_kinds({"kinds": "chat,images"}, True) == ["chat"]


def test_images_are_served_only_where_a_framing_carries_them() -> None:
    """A sidecar with framing "2" alone and no images in its ``h2.kinds``
    serves none: they are neither offered nor listed."""
    from .test_confidential import _IMAGES_EP

    side = {"endpoints": {"images": _IMAGES_EP}, "h2": H2}
    with_images = {**H2, "kinds": ["chat", "images"]}
    assert conf.images_endpoint({**side, "http": ["2"]}) is None
    assert conf.images_offer_block({**side, "http": ["2"]}, 0) is None
    assert conf.priced_image_models({**side, "http": ["2"]}, 0) == {}
    assert conf.images_endpoint({**side, "http": ["2"], "h2": with_images})
    assert conf.images_endpoint({**side, "http": ["2", "1.1"]})
    assert conf.images_endpoint({**side, "http": ["1.1"]})
    # "2" too short-lived to serve leaves "1.1".
    assert conf.images_endpoint(
        {**side, "http": ["2", "1.1"], "h2": {**H2, "idle_secs": 5}}
    )
    assert conf.images_endpoint({**side, "http": "2"}) is None


def test_offer_endpoint_takes_the_version_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clients ask for ``/v1/confidential/offer?v=3`` (§11); the node ignores
    the query."""

    async def build() -> dict[str, Any]:
        return {"v": 3}

    monkeypatch.setattr(conf, "build_offer", build)
    app = FastAPI()
    app.include_router(conf.confidential_router)
    client = TestClient(app)
    for query in ("", "?v=3", "?v=2", "?v=x&other=1"):
        resp = client.get(f"/v1/confidential/offer{query}")
        assert resp.status_code == 200 and resp.json() == {"v": 3}


def test_nostr_listing_carries_the_confidential_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§11: clients filter on the listing's ``confidential`` tag before they
    fetch offers. A node without a sidecar announces none."""
    from routstr.nostr import listing

    key = "11" * 32
    monkeypatch.setattr(settings, "confidential_sidecar_url", "")
    assert listing._confidential_version() is None
    plain = listing.create_listing_event(key, "id", ["https://node.example"])
    assert not [t for t in plain["tags"] if t[0] == "confidential"]
    monkeypatch.setattr(settings, "confidential_sidecar_url", "http://127.0.0.1:7444")
    assert listing._confidential_version() == 3
    event = listing.create_listing_event(
        key, "id", ["https://node.example"], confidential=3
    )
    assert ["confidential", "3"] in event["tags"]
    # A node that turns the mode on (or moves to another version) re-announces.
    assert not listing.events_semantically_equal(plain, event)
    older = listing.create_listing_event(
        key, "id", ["https://node.example"], confidential=2
    )
    assert not listing.events_semantically_equal(older, event)
    assert listing.events_semantically_equal(event, dict(event))


# ---------------------------------------------------------------------------
# the offer a connection was opened on
# ---------------------------------------------------------------------------


def test_connection_fields_leave_out_what_belongs_to_a_request() -> None:
    offer = {
        "v": 3,
        "twopc": "split-public-3",
        "upstream_host": "h",
        "head_template": "t",
        "chat": {"cap_keys": ["max_tokens"]},
        "h2": H2,
        "connection_deposit_msat": 5,
        "idle_timeout_s": 120,
        "images": {"head_template": "i", "price_list": {"m": [1]}},
        "http": ["2", "1.1"],
        "price_list": {"m": RATES},
        "session_fee_msat": 7,
    }
    base = conf.connection_fields(offer)
    change: dict[str, Any]
    # Prices, fees and the framing list are per request.
    for change in (
        {"price_list": {}},
        {"session_fee_msat": 9},
        {"abandon_fee_msat": 9},
        {"http": ["1.1"]},
        {"images": {"head_template": "i", "price_list": {}}},
    ):
        assert conf.connection_fields({**offer, **change}) == base
    for change in (
        {"v": 4},
        {"twopc": "x"},
        {"upstream_host": "g"},
        {"head_template": "u"},
        {"chat": {}},
        {"h2": {**H2, "max_requests": 5}},
        {"connection_deposit_msat": 6},
        {"idle_timeout_s": 60},
        {"images": {"head_template": "j", "price_list": {"m": [1]}}},
    ):
        assert conf.connection_fields({**offer, **change}) != base


def _terms(connection: str, http: tuple[str, ...] = ("2", "1.1")) -> conf.OfferTerms:
    return conf.OfferTerms({}, http=http, connection=connection)


def test_check_request_offer() -> None:
    opened = _terms("A")
    conf._remember_offer("aa", opened)
    conf._remember_offer("bb", _terms("A"))  # a newer offer, same connection terms
    conf._remember_offer("cc", _terms("B"))
    conf._remember_offer("dd", _terms("A", ("1.1",)))  # "2" was withdrawn
    conf.check_request_offer("aa", opened)
    conf.check_request_offer("bb", opened)
    conf.check_request_offer("dd", opened)
    for sig, kind in (("cc", "offer_changed"), ("ee", "offer_expired")):
        with pytest.raises(conf.BillingError) as err:
            conf.check_request_offer(sig, opened)
        assert err.value.status == 409
        assert err.value.detail["error"]["type"] == kind


def test_a_request_cannot_keep_old_prices_past_the_offer_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The offer a connection was opened on stays remembered for the
    connection-level comparison, but a request may name it (and get its
    rates) only while the node still serves it, or for SIGNED_OFFER_TTL_S
    after it stopped: then ``offer_expired``, the client refetches, and a
    price-only change keeps the connection."""
    now = {"t": 1000.0}
    monkeypatch.setattr(conf.time, "monotonic", lambda: now["t"])
    opened = _terms("A")
    conf._remember_offer("aa", opened)
    assert conf.pin_offer("aa") is opened
    conf.check_request_offer("aa", opened)
    now["t"] += conf.SIGNED_OFFER_TTL_S + 1
    with pytest.raises(conf.BillingError) as err:
        conf.check_request_offer("aa", opened)
    assert err.value.detail["error"]["type"] == "offer_expired"
    # The node serves a re-priced offer (same connection terms): accepted.
    conf._remember_offer("bb", _terms("A"))
    conf.check_request_offer("bb", opened)
    # Served again (unchanged), the old one is fresh again.
    conf._remember_offer("aa", _terms("A"))
    conf.check_request_offer("aa", opened)
    conf.unpin_offer("aa")


def test_ending_connections_does_not_extend_an_old_offers_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ten minutes an old offer's prices stay good count from when the
    node last served it. A connection ending on it must not restart them:
    otherwise a client opening one connection on the old offer every few
    minutes would keep its prices for ever."""
    now = {"t": 1000.0}
    monkeypatch.setattr(conf.time, "monotonic", lambda: now["t"])
    old = _terms("A")
    conf._remember_offer("aa", old)
    conf._remember_offer("bb", _terms("A"))  # re-priced: "aa" is served no more
    for _ in range(3):
        now["t"] += conf.SIGNED_OFFER_TTL_S / 2 - 1
        terms = conf.pin_offer("aa")
        if terms is None:
            break
        conf.unpin_offer("aa")
    now["t"] += 1
    assert conf.signed_offer_terms("aa") is None
    with pytest.raises(conf.BillingError) as err:
        conf.check_request_offer("aa", old)
    assert err.value.detail["error"]["type"] == "offer_expired"
    # A live connection keeps the offer remembered for the connection-level
    # comparison, and the offer is forgotten once that connection ends.
    conf._remember_offer("cc", _terms("A"))
    assert conf.pin_offer("cc") is not None
    conf._remember_offer("dd", _terms("A"))
    now["t"] += conf.SIGNED_OFFER_TTL_S + 1
    assert conf.signed_offer_terms("cc") is not None
    conf.unpin_offer("cc")
    assert conf.signed_offer_terms("cc") is None


def test_a_security_relevant_offer_change_retires_live_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the node serves an offer that differs in what secures the
    connection (here the pinned chat suffix), a connection opened on the old
    one takes no further request, even naming its own offer; a change of the
    deposit or the idle timeout, or framing "2" withdrawn, does not retire it."""
    base = {
        "v": 3,
        "twopc": "split-public-3",
        "upstream_host": "api.venice.ai",
        "head_template": "POST /x HTTP/1.1\r\n\r\n",
        "chat": {"cap_keys": ["max_tokens"]},
        "h2": {"probe_path": "/api/v1/models"},
        "connection_deposit_msat": 1000,
        "idle_timeout_s": 120,
    }
    opened = _terms(conf.connection_fields(base))
    conf._remember_offer("aa", opened)
    for current, retired in (
        (base, False),
        ({**base, "idle_timeout_s": 60, "connection_deposit_msat": 2000}, False),
        ({k: v for k, v in base.items() if k != "h2"}, False),
        ({**base, "chat": {"cap_keys": ["max_completion_tokens"]}}, True),
        ({**base, "head_template": "POST /y HTTP/1.1\r\n\r\n"}, True),
        ({**base, "h2": {"probe_path": "/other"}}, True),
    ):
        monkeypatch.setitem(conf._LAST_OFFER, "offer", {**current, "sig": "zz"})
        if retired:
            with pytest.raises(conf.BillingError) as err:
                conf.check_request_offer("aa", opened)
            assert err.value.detail["error"]["type"] == "offer_changed"
        else:
            conf.check_request_offer("aa", opened)


def test_a_withdrawn_framing_ends_no_live_connection() -> None:
    """Once framing "2" is withdrawn, the node's offer lists only "1.1" and
    has no ``h2`` block: a live "2" connection may name that offer. An offer
    with another ``h2`` block is still a change of the connection."""
    h2: dict[str, Any] = {"probe_path": "/api/v1/models"}
    base: dict[str, Any] = {
        "v": 3,
        "twopc": "split-public-3",
        "upstream_host": "api.venice.ai",
        "h2": h2,
        "connection_deposit_msat": 1000,
        "idle_timeout_s": 120,
    }
    withdrawn = {k: v for k, v in base.items() if k != "h2"}
    opened = conf.OfferTerms(
        {}, h2=h2, http=("2", "1.1"), connection=conf.connection_fields(base)
    )
    conf._remember_offer("aa", opened)
    conf._remember_offer(
        "bb",
        conf.OfferTerms(
            {}, http=("1.1",), connection=conf.connection_fields(withdrawn)
        ),
    )
    other_h2: dict[str, Any] = {"probe_path": "/other"}
    other = {**base, "h2": other_h2}
    conf._remember_offer(
        "cc",
        conf.OfferTerms(
            {},
            h2=other_h2,
            http=("2", "1.1"),
            connection=conf.connection_fields(other),
        ),
    )
    conf.check_request_offer("bb", opened)
    with pytest.raises(conf.BillingError) as err:
        conf.check_request_offer("cc", opened)
    assert err.value.detail["error"]["type"] == "offer_changed"


async def _quiet_node_offer(
    monkeypatch: pytest.MonkeyPatch, now: dict[str, float], **extra: Any
) -> tuple[str, conf.OfferTerms]:
    """Build the node's offer at the time ``now`` (as a fetch would) and
    pin it as a connection's: (sig, terms)."""
    monkeypatch.setattr(conf.time, "monotonic", lambda: now["t"])
    offer = await _offer(monkeypatch, extra)
    terms = conf.pin_offer(offer["sig"])
    assert terms is not None
    return offer["sig"], terms


async def test_an_unchanged_offer_stays_served_on_a_quiet_node(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Nobody fetched the offer for 11 minutes, and it has not changed: a
    request naming it is accepted (the node builds its current offer, which
    is the same one)."""
    now = {"t": 1000.0}
    sig, opened = await _quiet_node_offer(monkeypatch, now)
    now["t"] += 11 * 60
    await conf.refresh_offer_for_request(sig)
    conf.check_request_offer(sig, opened)
    conf.unpin_offer(sig)


async def test_a_changed_offer_keeps_its_prices_for_the_offer_ttl_only(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    now = {"t": 1000.0}
    sig, opened = await _quiet_node_offer(monkeypatch, now)
    # The node re-prices: the old offer was last served when it was built.
    monkeypatch.setattr(
        conf, "price_entry", lambda mid, c: {**RATES, "out": RATES["out"] * 2}
    )
    now["t"] += 5 * 60
    await conf.refresh_offer_for_request(sig)
    assert conf._LAST_OFFER["offer"]["sig"] != sig
    conf.check_request_offer(sig, opened)
    now["t"] += 6 * 60
    await conf.refresh_offer_for_request(sig)
    with pytest.raises(conf.BillingError) as err:
        conf.check_request_offer(sig, opened)
    assert err.value.detail["error"]["type"] == "offer_expired"
    # The re-priced offer has the same connection terms: accepted.
    conf.check_request_offer(conf._LAST_OFFER["offer"]["sig"], opened)
    conf.unpin_offer(sig)


async def test_a_security_relevant_change_retires_connections_without_a_fetch(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    now = {"t": 1000.0}
    sig, opened = await _quiet_node_offer(
        monkeypatch, now, chat={"cap_keys": ["max_tokens"]}
    )
    side = await conf.cached_sidecar_offer()

    async def changed() -> dict[str, Any]:
        # The sidecar's pinned suffix changed; nobody fetched the offer.
        return {**side, "chat": {"cap_keys": ["max_completion_tokens"]}}

    monkeypatch.setattr(conf, "cached_sidecar_offer", changed)
    now["t"] += conf.OFFER_REFRESH_S + 1
    await conf.refresh_offer_for_request(sig)
    with pytest.raises(conf.BillingError) as err:
        conf.check_request_offer(sig, opened)
    assert err.value.detail["error"]["type"] == "offer_changed"
    conf.unpin_offer(sig)


def test_a_request_on_a_quiet_node_is_judged_against_its_current_offer(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The connection's offer was last served 11 minutes ago: the node builds
    its current offer before it judges the request (here: the same one)."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    terms = _terms("A")
    conf._remember_offer(SIG, terms)
    built: list[str] = []

    async def build_offer() -> dict[str, Any]:
        built.append("offer")
        conf._remember_offer(SIG, terms)
        return {"sig": SIG}

    monkeypatch.setattr(conf, "build_offer", build_offer)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conf._SIGNED_OFFERS[SIG] = (time.monotonic() - 11 * 60, terms)
        conn.send(_request())
        assert conn.recv1()["type"] == "request_ok"
    assert built == ["offer"] and len(ledger.reserved) == 1


def test_a_setup_on_a_quiet_node_is_judged_against_its_current_offer(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The offer a setup names was last served 11 minutes ago and is still
    the node's offer: the node builds its current offer first, so the setup
    is not refused as expired."""
    _Ledger(monkeypatch, deposit=DEP)
    terms = _terms("A")
    conf._SIGNED_OFFERS[SIG] = (time.monotonic() - 11 * 60, terms)
    built: list[str] = []

    async def build_offer() -> dict[str, Any]:
        built.append("offer")
        conf._remember_offer(SIG, terms)
        return {"sig": SIG}

    monkeypatch.setattr(conf, "build_offer", build_offer)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        assert conf._PINNED_OFFERS[SIG][1] is terms
    assert built == ["offer"]


def test_an_offer_stays_remembered_while_a_connection_is_open_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = {"t": 1000.0}
    monkeypatch.setattr(conf.time, "monotonic", lambda: now["t"])
    terms = _terms("A")
    conf._remember_offer("aa", terms)
    assert conf.pin_offer("zz") is None  # an offer this node does not know
    assert conf.pin_offer("aa") is terms and conf.pin_offer("aa") is terms
    now["t"] += conf.SIGNED_OFFER_TTL_S * 3
    assert conf.signed_offer_terms("aa") is terms
    conf.unpin_offer("aa")
    assert conf.signed_offer_terms("aa") is terms  # the second connection
    conf.unpin_offer("aa")
    # Then it is remembered as if no connection had held it: the node last
    # served it more than SIGNED_OFFER_TTL_S ago, so it is gone.
    assert conf.signed_offer_terms("aa") is None
    conf.unpin_offer("aa")  # idempotent
    # Served again, it is good for the usual time from then on.
    conf._remember_offer("aa", terms)
    assert conf.pin_offer("aa") is terms
    conf.unpin_offer("aa")
    now["t"] += conf.SIGNED_OFFER_TTL_S - 1
    assert conf.signed_offer_terms("aa") is terms
    now["t"] += 2
    assert conf.signed_offer_terms("aa") is None


def _real_offers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three offers this node signed: ``SIG`` (the connection's), ``new``
    (other prices, same connection terms), ``moved`` (another deposit)."""
    conf._remember_offer(SIG, _terms("A"))
    conf._remember_offer("ce" * 64, _terms("A"))
    conf._remember_offer("cf" * 64, _terms("B"))


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_a_request_naming_a_changed_offer_is_refused_and_the_connection_stays(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    _real_offers(monkeypatch)
    with _Conn(monkeypatch, http=http) as conn:
        conn.open()
        conn.send(_request(offer_sig="cf" * 64))
        refused = conn.recv1()
        assert refused["type"] == "request_refused" and refused["status"] == 409
        assert refused["n"] == 1
        assert refused["detail"]["error"]["type"] == "offer_changed"
        conn.send(_request(offer_sig="0d" * 64))  # one the node never signed
        expired = conn.recv1()
        assert expired["type"] == "request_refused"
        assert expired["detail"]["error"]["type"] == "offer_expired"
        # A newer offer with the same connection terms, or the old one: fine.
        conn.send(_request(offer_sig="ce" * 64))
        assert conn.recv1()["type"] == "request_ok"
    assert [r["offer_sig"] for r in ledger.reserved] == ["ce" * 64]
    assert conn.holder["requests"][0]["n"] == 1
    # The connection's offer is no longer pinned once it ended.
    assert conf._PINNED_OFFERS == {}


def test_the_connection_takes_its_idle_timeout_from_its_offer(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    _Ledger(monkeypatch)
    conf._remember_offer(SIG, conf.OfferTerms({}, idle_timeout_s=33))
    seen: dict[str, Any] = {}
    real = cws._run_h2_session

    async def spy(ws: Any, upstream: Any, state: Any, started: float) -> None:
        seen["idle"] = state.h2_idle_timeout
        seen["pinned"] = SIG in conf._PINNED_OFFERS
        await real(ws, upstream, state, started)

    monkeypatch.setattr(cws, "_run_h2_session", spy)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
    assert seen == {"idle": 33.0, "pinned": True}
    assert conf._PINNED_OFFERS == {}


def test_a_refused_setup_unpins_its_offer(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    _Ledger(monkeypatch, conf.BillingError("no funds", 402))
    conf._remember_offer(SIG, _terms("A"))
    _refused_setup(monkeypatch, _setup())
    assert conf._PINNED_OFFERS == {}


# ---------------------------------------------------------------------------
# requests on a connection
# ---------------------------------------------------------------------------


def test_requests_on_one_framing_2_connection(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Three requests, one handshake: each reserved and settled on its own;
    the first settlement returns the deposit and carries the session fee."""
    _secret, pub_hex = node_identity
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    receipts = []
    with _Conn(monkeypatch, lambda n: _settled(n, "2"), "2") as conn:
        ready = conn.open()
        assert ready["deposit_msat"] == DEP
        for n in (1, 2, 3):
            # Another credential and offer signature per request is allowed.
            conn.send(_request(n, auth=f"sk-{n}", **_FEE))
            ok = conn.recv1()
            assert ok["type"] == "request_ok" and ok["stream"] == 2 * n + 1
            msg = conn.until("receipt")
            assert _verify_schnorr(msg["receipt_json"], msg["sig"], pub_hex)
            receipts.append(msg["receipt"])
        assert cws._live_sids[SID].billing is None  # idle holds nothing
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "settle:rel-1",
        "release:dep",
        "reserve",
        "settle:rel-2",
        "reserve",
        "settle:rel-3",
    ]
    assert [r["auth"] for r in ledger.reserved] == ["sk-1", "sk-2", "sk-3"]
    # The session fee is due until the connection's first settlement.
    assert [r["session_fee_due"] for r in ledger.reserved] == [True, False, False]
    assert [r["n"] for r in receipts] == [1, 2, 3]
    assert [r["cost_msats"] for r in receipts] == [2012, 12, 12]
    assert [r.get("session_fee_msat", 0) for r in receipts] == [2000, 0, 0]
    assert [r.get("deposit_released_msat") for r in receipts] == [DEP, None, None]
    assert all(r["http"] == "2" and r["sid"] == SID for r in receipts)
    assert all(r["abandon_fee_msat"] == 5000 for r in receipts)
    # The sidecar saw no credential, offer signature or fee.
    assert conn.holder["requests"] == [
        {
            "type": "request",
            "n": n,
            "kind": "chat",
            "model": "test-model",
            "max_tokens": 12,
            "body_len": 150,
        }
        for n in (1, 2, 3)
    ]


def test_a_framing_11_connection_carries_one_request(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Request 1 comes before the ClientHello; after its settlement the
    sidecar closes the connection (``done``), with nothing left to say about
    the deposit."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    with _Conn(monkeypatch, lambda n: _settled(n, "1.1"), "1.1") as conn:
        ready = conn.open(_setup("1.1", armed=True))
        assert ready["deposit_msat"] == DEP and "head_len" not in ready
        conn.send(_request(**_FEE))
        ok = conn.recv1()
        assert ok["type"] == "request_ok" and ok["head_len"] == 228
        receipt = conn.until("receipt")["receipt"]
        assert conn.recv1() == {"type": "closed", "reason": "done"}
        assert conn.closed()
    assert receipt["http"] == "1.1" and receipt["n"] == 1
    assert receipt["deposit_released_msat"] == DEP and receipt["cost_msats"] == 2012
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "settle:rel-1",
        "release:dep",
    ]


def test_a_second_request_on_framing_11_ends_the_connection(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch)
    script = lambda n: _settled(n, "1.1")[:-1]  # noqa: E731  (stays open)
    with _Conn(monkeypatch, script, "1.1") as conn:
        conn.open()
        conn.send(_request())
        conn.until("receipt")
        conn.send(_request(2))
        err = conn.recv1()
        assert err["type"] == "error" and err["status"] == 409
        assert "one request" in err["reason"]
        assert conn.closed()
    assert ledger.calls == ["check", "reserve", "settle:rel-1"]


def test_records_and_control_frames_are_relayed(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    _Ledger(monkeypatch)
    control: list[dict[str, Any]] = [
        {"type": "settings_seen", "header_table_size": None},
        {"type": "ctl", "frame": "settings_ack"},
        {"type": "release", "n": 1, "upto": 2},
        {"type": "disclose", "n": 1, "r": "00", "tail_lens": [5]},
    ]
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.send(control[0])
        conn.send(_request())
        conn.recv1()
        conn.ws.send_bytes(b"\x17\x03\x03\x00\x01x")
        for msg in control[1:]:
            conn.send(msg)
        # The sidecar has everything before the client leaves.
        for _ in range(100):
            if len(conn.holder["other"]) == 5:
                break
            time.sleep(0.02)
    assert conn.holder["other"] == [
        control[0],
        b"\x17\x03\x03\x00\x01x",
        *control[1:],
    ]


# ---------------------------------------------------------------------------
# refused requests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_a_request_the_node_refuses_leaves_the_connection_and_its_number(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """402 for request 1 (the balance covers the deposit, not the
    reservation), then the same request again after a top-up: one
    connection, nothing held for the refusal."""
    detail = {"error": {"type": "insufficient_quota", "code": "insufficient_balance"}}
    ledger = _Ledger(
        monkeypatch,
        deposit=DEP,
        fees=FEES,
        reserve_errors={1: conf.BillingError("Insufficient balance", 402, detail)},
    )
    with _Conn(monkeypatch, lambda n: _settled(n, http), http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        assert conn.recv1() == {
            "type": "request_refused",
            "n": 1,
            "status": 402,
            "reason": "Insufficient balance",
            "node_fault": False,
            "detail": detail,
        }
        assert conn.holder["requests"] == []  # never reached the sidecar
        conn.send(_request(**_FEE))
        receipt = conn.until("receipt")["receipt"]
    assert receipt["n"] == 1 and receipt["deposit_released_msat"] == DEP
    # The session fee was still due: the refused request settled nothing.
    assert [r["session_fee_due"] for r in ledger.reserved] == [True, True]
    assert receipt["cost_msats"] == 2012
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "reserve",
        "settle:rel-2",
        "release:dep",
    ]
    assert [r["n"] for r in conn.holder["requests"]] == [1]


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"model": ""}, "request.model"),
        ({"max_tokens": 0}, "request.max_tokens"),
        ({"max_tokens": 4097}, "request.max_tokens"),
        ({"max_tokens": "12"}, "request.max_tokens"),
        ({"max_tokens": True}, "request.max_tokens"),
        ({"body_len": 0}, "request.body_len"),
        ({"body_len": (8 << 20) + 1}, "request.body_len"),
        ({"kind": "video"}, "request.kind"),
        ({"offer_sig": "xyz"}, "request.offer_sig"),
        ({"auth": 5}, "request.auth"),
        ({"suffix": 5}, "request.suffix"),
        ({"session_fee_msat": -1}, "session_fee_msat"),
        ({"variant": "webp"}, "no variant or count"),
    ],
)
def test_a_malformed_request_is_refused_before_any_reservation(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    change: dict[str, Any],
    reason: str,
) -> None:
    ledger = _Ledger(monkeypatch)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.send(_request(**change))
        refused = conn.recv1()
        assert refused["type"] == "request_refused" and refused["status"] == 400
        assert reason in refused["reason"]
        conn.send(_request())  # the connection is as it was
        assert conn.recv1()["type"] == "request_ok"
    assert ledger.calls == ["check", "reserve", "release:rel-1"]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_a_request_the_sidecar_refuses_is_released_in_full(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """The node reserved, the sidecar does not serve the terms: the whole
    reservation goes back (no abandon fee) and the number is free again."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    refusal = {
        "type": "request_refused",
        "n": 1,
        "status": 400,
        "reason": "model not allowed",
    }
    answers = iter([[refusal], _settled(1, http)])
    with _Conn(monkeypatch, lambda n: next(answers), http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        assert conn.recv1() == refusal
        assert cws._live_sids[SID].billing is None
        conn.send(_request(**_FEE))
        receipt = conn.until("receipt")["receipt"]
    assert receipt["n"] == 1 and receipt["cost_msats"] == 2012
    assert [r["n"] for r in conn.holder["requests"]] == [1, 1]
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "release:rel-1",
        "reserve",
        "settle:rel-2",
        "release:dep",
    ]


def test_a_sidecar_refusal_whose_release_fails_is_not_forgotten(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The release of a refused request fails in the node's database: the
    reservation stays the connection's, the node ends the connection (its
    failure: the deposit goes back) and the end releases the request."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    real = cws.release
    failed: list[str] = []

    async def release(billing: Any) -> int | None:
        if billing.snapshot.release_id == "rel-1" and not failed:
            failed.append("rel-1")
            raise RuntimeError("database is locked")
        return await real(billing)

    monkeypatch.setattr(cws, "release", release)
    refusal = {"type": "request_refused", "n": 1, "status": 400, "reason": "no"}
    with _Conn(monkeypatch, lambda n: [refusal], "2") as conn:
        conn.open()
        state = cws._live_sids[SID]
        conn.send(_request(**_FEE))
        assert conn.recv1() == refusal
        assert state.h2_node_error is not None and state.billing is not None
        last = conn.until("error")
    assert last["status"] == 500 and last["fault"] == "node"
    assert _deposit(last) == ("released", "node_failure", DEP)
    assert last["request_outcome"]["outcome"] == "released"
    assert failed == ["rel-1"]
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "release:dep",
        "release:rel-1",
    ]


def test_a_request_refusal_for_another_request_is_dropped(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch)
    stray = {"type": "request_refused", "n": 7, "status": 400, "reason": "x"}
    with _Conn(monkeypatch, lambda n: [stray, _request_ok(n, "2")], "2") as conn:
        conn.open()
        conn.send(_request())
        assert conn.recv1()["type"] == "request_ok"
    assert ledger.calls == ["check", "reserve", "release:rel-1"]


# ---------------------------------------------------------------------------
# protocol errors end the connection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [0, 2, "1", None, True])
def test_a_wrong_request_number_ends_the_connection(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], n: Any
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.send(_request(n))
        err = conn.recv1()
        assert err["type"] == "error" and err["status"] == 400
        assert "request.n must be 1" in err["reason"]
        # Only a protocol error: the deposit is charged (§12.10 row 12).
        assert _deposit(err) == ("charged", "unused", DEP)
        assert conn.closed()
    assert ledger.calls == ["check", "deposit", "charge:dep"]


def test_a_second_request_while_one_is_in_flight_ends_the_connection(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch, fees=FEES)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        assert conn.recv1()["type"] == "request_ok"
        conn.send(_request(2, **_FEE))
        err = conn.recv1()
        assert err["type"] == "error" and err["status"] == 409
        assert "already in flight" in err["reason"]
    # The open request was accepted and dropped: its abandon fee.
    assert ledger.calls == ["check", "reserve", "fee:rel-1:5000"]


def test_a_framing_2_request_before_the_head_is_written_ends_the_connection(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    with _Conn(monkeypatch, http="2", on_setup=[_ready("2")]) as conn:
        conn.send(_setup("2"))
        assert conn.recv1()["type"] == "ready"
        conn.send(_request())
        err = conn.recv1()
        assert err["type"] == "error" and "head_written" in err["reason"]
        assert _deposit(err) == ("charged", "unused", DEP)
    assert ledger.calls == ["check", "deposit", "charge:dep"]
    assert conn.holder["requests"] == []


def test_a_framing_11_request_comes_before_the_head(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """In framing "1.1" the same moment is the right one: the head names the
    request."""
    ledger = _Ledger(monkeypatch)
    with _Conn(monkeypatch, http="1.1") as conn:
        conn.open()
        conn.send(_request())
        assert conn.recv1()["type"] == "request_ok"
    assert ledger.calls == ["check", "reserve", "release:rel-1"]


def test_duplicate_setup_ends_the_connection(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.send(_setup("2"))
        err = conn.recv1()
        assert err["type"] == "error" and err["reason"] == "duplicate setup"
    assert ledger.calls == ["check"]


def test_frames_for_another_request_are_dropped(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The node bills and signs only for the request in flight."""
    ledger = _Ledger(monkeypatch)
    stale = [_released(1), _attest(1, "2"), _usage(1, "2")]
    answers = {1: _settled(1, "2"), 2: [_request_ok(2, "2"), *stale]}
    with _Conn(monkeypatch, lambda n: answers[n], "2") as conn:
        conn.open()
        conn.send(_request())
        conn.until("receipt")
        conn.send(_request(2))
        assert conn.recv1()["type"] == "request_ok"
        state = cws._live_sids[SID]
        for _ in range(50):  # let the stale frames arrive
            time.sleep(0.01)
        assert state.body_released is False and state.attestation_hash == ""
    assert ledger.calls == [
        "check",
        "reserve",
        "settle:rel-1",
        "reserve",
        "release:rel-2",
    ]


def test_an_oversized_request_frame_ends_the_connection(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.send(_request(auth="x" * (cws.MAX_SETUP_TEXT + 1)))
        err = conn.recv1()
        assert err["type"] == "error" and err["status"] == 413
    assert ledger.calls == ["check"]


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


def test_setup_for_a_framing_the_sidecar_does_not_serve_is_refused(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """E.g. while the sidecar has withdrawn framing "2"."""
    side = {**SIDE_OFFER, "http": ["1.1"]}
    ledger = _Ledger(monkeypatch, side=side)
    holder, err = _refused_setup(monkeypatch, _setup("2"))
    assert err["status"] == 400 and 'framing "2"' in err["reason"]
    assert ledger.calls == [] and "setup" not in holder


def test_a_setup_on_a_malformed_sidecar_offer_is_the_nodes_failure(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The sidecar's offer names a malformed framing list: the setup ends
    with the node's 503, nothing reserved, the sidecar never dialed."""
    ledger = _Ledger(monkeypatch, deposit=DEP, side={**SIDE_OFFER, "http": "2"})
    holder, err = _refused_setup(monkeypatch, _setup("2"))
    assert err["type"] == "error" and err["status"] == 503
    assert err["fault"] == "node" and "deposit" not in err
    assert ledger.calls == [] and "setup" not in holder


def test_setup_without_funds_never_reaches_the_sidecar(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    refusal = conf.BillingError("Insufficient balance", 402, {"error": "x"})
    ledger = _Ledger(monkeypatch, credential_error=refusal, deposit=DEP)
    holder, err = _refused_setup(monkeypatch, _setup("2"))
    assert err["status"] == 402 and err["detail"] == {"error": "x"}
    # §12.10 row 1: never reserved, nothing to report.
    assert "deposit" not in err
    assert ledger.calls == ["check"] and ledger.deposits == []
    assert "setup" not in holder


def test_a_setup_that_cannot_pay_the_deposit_never_reaches_the_sidecar(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    detail = {
        "error": {"type": "connection_deposit_unfunded", "connection_deposit_msat": DEP}
    }
    refusal = conf.BillingError("the balance does not cover", 402, detail)
    ledger = _Ledger(monkeypatch, deposit_error=refusal)
    holder, err = _refused_setup(monkeypatch, _setup("1.1"))
    assert err["status"] == 402 and err["detail"] == detail
    assert "deposit" not in err
    assert ledger.calls == ["check"] and "setup" not in holder


# ---------------------------------------------------------------------------
# the connection deposit (§12.10)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_a_connection_dropped_without_a_request_loses_its_deposit(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """Row 12: the client left."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    with _Conn(monkeypatch, http=http) as conn:
        assert conn.open()["deposit_msat"] == DEP
    assert ledger.calls == ["check", "deposit", "charge:dep"]
    assert ledger.deposits == [("sk-client-key", SIG)]


def test_a_client_that_leaves_while_the_sidecar_is_sending_is_not_a_sidecar_failure(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The sidecar's pump ends because the client's socket did: that must not
    read as "the sidecar's socket ended" (which releases the deposit)."""
    ledger = _Ledger(monkeypatch, deposit=DEP)

    class _GoneClient(_IdleClient):
        async def send_text(self, text: str) -> None:
            raise RuntimeError("the client is gone")

    async def run() -> cws.SessionState:
        state = cws.SessionState()
        state.framing = "2"
        state.sid = SID
        state.h2_deposit = await cws.reserve_deposit("sk-client-key", SIG)
        sidecar = _QueueSidecar([_ready("2"), _HEAD], [])
        loop = asyncio.get_running_loop()
        await cws._run_h2_session(_GoneClient(), sidecar, state, loop.time())  # type: ignore[arg-type]
        return state

    state = asyncio.run(run())
    assert state.h2_fault is None and state.h2_sidecar_gone is False
    assert ledger.calls == ["deposit", "charge:dep"]


_RECORD = b"\x17\x03\x03\x00\x01x"


class _DepartingClient(_IdleClient):
    """Sends request 1 and one ``release``, then its socket is gone: every
    send to it fails, as starlette raises it over uvicorn. ``notices`` False:
    the disconnect is only seen by a failed send, never by ``receive``."""

    def __init__(self, notices: bool = True) -> None:
        super().__init__()
        self.notices = notices
        self.gone = False
        self.sends_after_leaving = 0
        self.frames = [json.dumps({"type": "release"}), json.dumps(_request(1))]

    async def receive(self) -> dict[str, Any]:
        await asyncio.sleep(0.05)
        if self.frames:
            return {"type": "websocket.receive", "text": self.frames.pop()}
        self.gone = True
        if not self.notices:
            await asyncio.Event().wait()
        return {"type": "websocket.disconnect", "code": 1006, "reason": ""}

    def _check(self) -> None:
        if self.gone:
            self.sends_after_leaving += 1
            raise WebSocketDisconnect(1006)

    async def send_text(self, text: str) -> None:
        self._check()
        await super().send_text(text)

    async def send_bytes(self, data: bytes) -> None:
        self._check()


class _LateSidecar(_QueueSidecar):
    """Answers request 1 with ``answer``; ``late`` is what it wrote after the
    client left and before it saw the node's close. ``wakes``: the first of
    those frames comes without a close (it is what tells the node that the
    client left). ``hangs``: it never ends its side of the socket."""

    def __init__(
        self,
        answer: list[dict[str, Any]],
        late: list[Any],
        wakes: bool = False,
        hangs: bool = False,
    ) -> None:
        super().__init__([_ready("2"), _HEAD], [])
        self.answer, self.late, self.hangs = answer, late, hangs
        self.wakes = wakes

    def _put(self, frame: Any) -> None:
        self.queue.put_nowait(frame if isinstance(frame, bytes) else json.dumps(frame))  # type: ignore[arg-type]

    async def _wake(self) -> None:
        await asyncio.sleep(0.15)
        self._put(self.late.pop(0))

    async def send(self, data: Any) -> None:
        kind = json.loads(data)["type"]
        if kind == "request":
            for f in self.answer:
                self._put(f)
        elif self.wakes:
            self.waking = asyncio.ensure_future(self._wake())

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if not self.closed:
            self.closed = True
            await asyncio.sleep(0.05)
            for f in self.late:
                self._put(f)
            if not self.hangs:
                self.queue.put_nowait(None)


@pytest.mark.parametrize("notices", [True, False])
@pytest.mark.parametrize(
    "answer,late,calls",
    [
        # The provider got the whole request: its reservation is charged.
        (
            [_request_ok(1, "2")],
            [_RECORD, _released(1)],
            ["release:dep", "charge:rel-1"],
        ),
        # The client disclosed before it left: its usage is what it pays.
        (
            [_request_ok(1, "2"), _released(1)],
            [_attest(1, "2"), _usage(1, "2")],
            ["settle:rel-1", "release:dep"],
        ),
        # Nothing late: an abandoned request, as before.
        ([_request_ok(1, "2")], [_RECORD], ["charge:dep", "release:rel-1"]),
    ],
)
async def test_the_sidecars_frames_count_after_the_client_left(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    answer: list[dict[str, Any]],
    late: list[Any],
    calls: list[str],
    notices: bool,
) -> None:
    """A send to a client that left fails; the frames the sidecar wrote before
    it saw the node's close still decide the money, whichever pump noticed the
    departure. Nothing more is sent, and each reservation is finalized once."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    state = cws.SessionState()
    state.framing, state.sid = "2", SID
    state.h2_deposit = await cws.reserve_deposit("sk-client-key", SIG)
    client = _DepartingClient(notices)
    sidecar = _LateSidecar(answer, list(late), wakes=not notices)
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(
        cws._run_h2_session(client, sidecar, state, started),  # type: ignore[arg-type]
        30,
    )
    assert ledger.calls == ["deposit", "reserve", *calls]
    assert state.h2_client_gone and state.h2_fault is None
    # The frame that failed, then only the connection's last frame and (after
    # a settlement) the receipt are tried, on a socket that is gone.
    assert client.sends_after_leaving <= 3
    assert sidecar.closed


@pytest.mark.parametrize("notices", [True, False])
async def test_a_sidecar_that_never_closes_does_not_hold_a_departed_client(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], notices: bool
) -> None:
    """The wait for the sidecar's last frames after the client left is the
    one there always was (10 s, less when the connection's own limit comes
    first), and what arrived within it counts."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    monkeypatch.setattr(cws, "SESSION_TIMEOUT_S", 3.0)
    monkeypatch.setattr(cws, "POST_RELEASE_TIMEOUT_S", 3.0)
    state = cws.SessionState()
    state.framing, state.sid = "2", SID
    state.h2_deposit = await cws.reserve_deposit("sk-client-key", SIG)
    sidecar = _LateSidecar(
        [_request_ok(1, "2")],
        [_RECORD, _released(1)],
        wakes=not notices,
        hangs=True,
    )
    loop = asyncio.get_running_loop()
    await asyncio.wait_for(
        cws._run_h2_session(
            _DepartingClient(notices),  # type: ignore[arg-type]
            sidecar,
            state,
            loop.time(),
        ),
        60,
    )
    assert ledger.calls == ["deposit", "reserve", "release:dep", "charge:rel-1"]
    await asyncio.sleep(0.1)  # the cancelled pump runs to its end
    assert not [
        t for t in asyncio.all_tasks() if "_sidecar_to_client" in repr(t.get_coro())
    ]


def test_upstream_lost_is_relayed_and_changes_no_money(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The sidecar's notice that the provider's connection was cut reaches the
    client as it is; an answer disclosed after it still settles (§12.9)."""
    ledger = _Ledger(monkeypatch)
    notice = {"type": "upstream_lost", "n": 1}
    _, got = _run_request(
        monkeypatch,
        [_request_ok(1, "2"), _released(1), notice, _attest(1, "2"), _usage(1, "2")],
        5,
        http="2",
    )
    assert got[2] == notice
    assert [m["type"] for m in got[3:]] == ["attestation", "receipt"]
    assert "settle:rel-1" in ledger.calls


async def test_which_socket_ended_decides_between_unused_and_sidecar_failure(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The client pump closes the sidecar's socket on its way out, and the
    sidecar pump may see that end first: the client's departure is recorded
    before the close, so it never reads as the sidecar's failure. A sidecar
    socket that ends under a frame the client sent is the sidecar's."""

    class _Upstream(_QueueSidecar):
        def __init__(self, die_on_send: bool) -> None:
            super().__init__([_ready("2"), _HEAD], [])
            self.die_on_send = die_on_send

        async def send(self, data: Any) -> None:
            if self.die_on_send:
                self.queue.put_nowait(None)  # the socket ends, no last frame
                raise cws.websockets.ConnectionClosedError(None, None)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            if not self.closed:
                self.closed = True
                self.queue.put_nowait(None)
                await asyncio.sleep(0.2)  # the close handshake outlasts the pump

    class _Client(_IdleClient):
        def __init__(self, frame: dict[str, Any]) -> None:
            super().__init__()
            self.frames = [frame]

        async def receive(self) -> dict[str, Any]:
            await asyncio.sleep(0.05)
            if self.frames:
                return self.frames.pop()
            await asyncio.Event().wait()
            return {}

    async def run(frame: dict[str, Any], die_on_send: bool) -> tuple[Any, list[str]]:
        ledger = _Ledger(monkeypatch, deposit=DEP)
        state = cws.SessionState()
        state.framing, state.sid = "2", SID
        state.h2_deposit = await cws.reserve_deposit("sk-client-key", SIG)
        client = _Client(frame)
        loop = asyncio.get_running_loop()
        await cws._run_h2_session(client, _Upstream(die_on_send), state, loop.time())  # type: ignore[arg-type]
        return state, ledger.calls

    # The client disconnects: the deposit is charged.
    state, calls = await run({"type": "websocket.disconnect"}, False)
    assert state.h2_client_gone and state.h2_fault is None
    assert calls == ["deposit", "charge:dep"]
    # The sidecar dies while the client is there: released.
    text = json.dumps({"type": "settings_seen", "header_table_size": None})
    state, calls = await run({"type": "websocket.receive", "text": text}, True)
    assert not state.h2_client_gone and state.h2_fault == "sidecar_failure"
    assert calls == ["deposit", "release:dep"]


@pytest.mark.parametrize(
    "last,reason",
    [
        # Row 3: the provider unreachable, h2 not selected, "2" withdrawn.
        ({"type": "error", "reason": "x", "fault": "upstream"}, "provider_unreachable"),
        (
            {
                "type": "error",
                "reason": "x",
                "fault": "upstream",
                "code": "h2_withdrawn",
            },
            "provider_unreachable",
        ),
        # Row 4: the sidecar failed.
        (
            {"type": "error", "reason": "internal error", "fault": "node"},
            "sidecar_failure",
        ),
        # Row 5: the provider closed the open, idle connection.
        ({"type": "closed", "reason": "upstream_closed"}, "provider_closed"),
    ],
)
def test_the_deposit_is_released_when_the_client_could_not_have_used_the_connection(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    last: dict[str, Any],
    reason: str,
) -> None:
    _secret, pub_hex = node_identity
    ledger = _Ledger(monkeypatch, deposit=DEP)
    with _Conn(monkeypatch, http="2", on_setup=[_ready("2"), _HEAD, last]) as conn:
        conn.open()
        frame = conn.recv1()
        assert conn.closed()
    # The sidecar's last frame, with the deposit's outcome signed.
    assert {k: frame[k] for k in last} == last
    assert _deposit(frame) == ("released", reason, DEP)
    dep = frame["deposit"]
    assert dep["sid"] == SID and dep["cost_msats"] == 0
    assert dep["balance_msats"] == 97000 and isinstance(dep["time"], int)
    assert set(dep) == {
        "sid",
        "msat",
        "outcome",
        "reason",
        "cost_msats",
        "balance_msats",
        "time",
    }
    assert json.loads(frame["deposit_json"]) == dep
    assert _verify_schnorr(frame["deposit_json"], frame["deposit_sig"], pub_hex)
    assert frame["sig_scheme"] == "schnorr-secp256k1"
    assert ledger.calls == ["check", "deposit", "release:dep"]


@pytest.mark.parametrize(
    "last,reason",
    [
        # Row 12: a failed handshake or π_NK, a protocol error, the provider
        # closing during the handshake (no fault named by the sidecar).
        ({"type": "error", "reason": "proof pi_nk failed"}, "unused"),
        ({"type": "error", "reason": "x", "code": "h2_table_size"}, "unused"),
        ({"type": "closed", "reason": "idle"}, "unused"),
        ({"type": "closed", "reason": "max_lifetime"}, "unused"),
    ],
)
def test_the_deposit_is_charged_when_an_unused_connection_ends(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    last: dict[str, Any],
    reason: str,
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    with _Conn(monkeypatch, http="2", on_setup=[_ready("2"), _HEAD, last]) as conn:
        conn.open()
        frame = conn.recv1()
    assert frame["type"] == last["type"]
    assert _deposit(frame) == ("charged", reason, DEP)
    assert frame["deposit"]["cost_msats"] == DEP
    assert ledger.calls == ["check", "deposit", "charge:dep"]


def test_the_deposit_is_released_when_the_sidecar_refuses_the_setup(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Row 2: no ``ready``, so nothing was garbled."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    refusal = {"type": "error", "reason": "too many sessions"}
    with _Conn(monkeypatch, http="2", on_setup=[refusal]) as conn:
        conn.send(_setup("2"))
        frame = conn.recv1()
    assert frame["type"] == "error"
    assert _deposit(frame) == ("released", "not_started", DEP)
    assert frame["deposit"]["sid"] is None
    assert ledger.calls == ["check", "deposit", "release:dep"]


def test_the_deposit_is_released_when_the_sidecar_socket_ends_unexplained(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Row 4: neither ``error`` nor ``closed``."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    on_setup = [_ready("2"), _HEAD, {"hang_up": True}]
    with _Conn(monkeypatch, http="2", on_setup=on_setup) as conn:
        conn.open()
        frame = conn.recv1()
    assert frame["type"] == "error" and frame["status"] == 502
    assert frame["fault"] == "node"
    assert _deposit(frame) == ("released", "sidecar_failure", DEP)
    assert ledger.calls == ["check", "deposit", "release:dep"]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_deposit_when_the_node_fails_a_request(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """Row 6: a request refused with a 5xx for a failure of the node's own
    reservation path; the connection stays, and if it then ends unused the
    deposit goes back."""
    ledger = _Ledger(
        monkeypatch,
        deposit=DEP,
        reserve_errors={
            1: conf.BillingError("reservation failed", 500, node_fault=True)
        },
    )
    with _Conn(monkeypatch, http=http) as conn:
        conn.open()
        conn.send(_request())
        refused = conn.recv1()
        assert refused["type"] == "request_refused" and refused["status"] == 500
        assert refused["reason"] == "reservation failed"
        # Told to the client, who holds the deposit's outcome to it.
        assert refused["node_fault"] is True
    assert ledger.calls == ["check", "deposit", "reserve", "release:dep"]


# Refusals a request can bring about through what it names: none of them
# returns the deposit, whatever its status.
_REQUEST_CAUSED = {
    "unforeseen": RuntimeError("raised while reading the request"),
    "unreservable-model": conf.BillingError("model 'm' cannot be reserved now", 503),
    "credential": conf.BillingError(
        "the credential could not be checked", 500, credential=True
    ),
    "credential-and-fault": conf.BillingError(
        "x", 503, credential=True, node_fault=True
    ),
    "not-served": conf.BillingError("model 'x' is not served confidentially"),
}


@pytest.mark.parametrize("http", ["1.1", "2"])
@pytest.mark.parametrize("cause", sorted(_REQUEST_CAUSED))
def test_a_refusal_the_request_brings_about_does_not_return_the_deposit(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    http: str,
    cause: str,
) -> None:
    """Row 6 needs a failure of the node's own reservation path. A refusal
    the request caused (its model, parameters, credential), or an exception
    the node did not foresee, which the request's content may have raised,
    leaves the connection unused: its deposit is charged (row 12)."""
    ledger = _Ledger(
        monkeypatch, deposit=DEP, reserve_errors={1: _REQUEST_CAUSED[cause]}
    )
    with _Conn(monkeypatch, http=http) as conn:
        conn.open()
        conn.send(_request())
        refused = conn.recv1()
        assert refused["type"] == "request_refused"
        assert refused["node_fault"] is False
    assert ledger.calls == ["check", "deposit", "reserve", "charge:dep"]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_a_database_error_under_a_reservation_is_the_nodes_failure(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    http: str,
) -> None:
    """The node's database failing under a request (a session it could not
    open, a write that failed) is the node's own failure, whatever the
    request named: row 6, and the refusal says so (``node_fault``)."""
    from sqlalchemy.exc import OperationalError

    ledger = _Ledger(
        monkeypatch,
        deposit=DEP,
        reserve_errors={1: OperationalError("select", {}, Exception("locked"))},
    )
    with _Conn(monkeypatch, http=http) as conn:
        conn.open()
        conn.send(_request())
        refused = conn.recv1()
        assert refused["type"] == "request_refused" and refused["status"] == 503
        assert refused["node_fault"] is True
    assert ledger.calls == ["check", "deposit", "reserve", "release:dep"]


async def test_a_database_error_under_the_credential_check_is_the_nodes_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_validate_bearer``: a database error is the node's (503, ``node_fault``),
    not a refusal of the credential."""
    from sqlalchemy.exc import OperationalError

    from routstr import auth

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise OperationalError("select", {}, Exception("locked"))

    monkeypatch.setattr(auth, "validate_bearer_key", broken)
    with pytest.raises(conf.BillingError) as err:
        await conf._validate_bearer("sk-" + "ab" * 32, None)
    assert err.value.status == 503 and err.value.node_fault and not err.value.credential


def test_a_sidecar_offer_the_node_cannot_fetch_for_a_request_is_its_own_failure(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The sidecar offer a request is checked against is unavailable: the
    node's failure, nothing the request named (row 6)."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    conf._remember_offer(SIG, conf.OfferTerms({}, idle_timeout_s=1))

    async def side() -> dict[str, Any]:
        raise RuntimeError("sidecar down")

    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        monkeypatch.setattr(cws, "cached_sidecar_offer", side)
        conn.send(_request())
        refused = conn.recv1()
        assert refused["type"] == "request_refused" and refused["status"] == 503
        assert refused["node_fault"] is True
        closed = conn.recv1()
    assert closed["type"] == "closed" and closed["reason"] == "idle"
    assert _deposit(closed) == ("released", "node_failure", DEP)
    assert ledger.calls == ["check", "deposit", "release:dep"]


def test_deposit_when_only_refused_requests_were_sent(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Row 12: a 4xx refusal by itself costs nothing, and the deposit follows
    how the connection ends."""
    ledger = _Ledger(
        monkeypatch,
        deposit=DEP,
        reserve_errors={1: conf.BillingError("model 'x' is not served confidentially")},
    )
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.send(_request(model="x"))
        assert conn.recv1()["type"] == "request_refused"
    assert ledger.calls == ["check", "deposit", "reserve", "charge:dep"]


_NODE_5XX = {1: conf.BillingError("reservation failed", 503, node_fault=True)}
_WALLET_BUSY = {1: conf.BillingError("wallet busy", 503, credential=True)}


@pytest.mark.parametrize("http", ["1.1", "2"])
@pytest.mark.parametrize(
    "ending,reason",
    [
        ({"type": "error", "reason": "connect failed", "fault": "upstream"}, None),
        ({"type": "error", "reason": "sidecar failed", "fault": "node"}, None),
        ({"hang_up": True}, "sidecar_failure"),
    ],
)
def test_a_sidecar_fault_after_a_node_refusal_releases_the_open_request(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    http: str,
    ending: dict[str, Any],
    reason: str | None,
) -> None:
    """A 5xx refusal of the node, then an accepted request that the sidecar's
    fault or its lost socket ends: the fault decides the request (released in
    full, no abandon fee) and the deposit's reason (rows 3, 4)."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES, reserve_errors=_NODE_5XX)
    with _Conn(monkeypatch, lambda n: [_request_ok(n, http), ending], http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        refused = conn.recv1()
        assert refused["type"] == "request_refused" and refused["status"] == 503
        conn.send(_request(**_FEE))
        assert conn.recv1()["type"] == "request_ok"
        err = conn.until("error")
    fault = ending.get("fault")
    expected = reason or (
        "provider_unreachable" if fault == "upstream" else "sidecar_failure"
    )
    assert _deposit(err) == ("released", expected, DEP)
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "reserve",
        "release:dep",
        "release:rel-2",
    ]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_an_accepted_request_after_a_node_refusal_puts_the_deposit_at_risk_again(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """Row 6 holds only while no request was accepted after the node's 5xx
    refusal: a client that abandons the next, accepted request loses the
    deposit (row 9), as without the refusal."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES, reserve_errors=_NODE_5XX)
    with _Conn(monkeypatch, lambda n: [_request_ok(n, http)], http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        assert conn.recv1()["status"] == 503
        conn.send(_request(**_FEE))
        assert conn.recv1()["type"] == "request_ok"
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "reserve",
        "charge:dep",
        "release:rel-2",
    ]


def test_a_connection_left_idle_after_a_node_refusal_gets_its_deposit_back(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Row 6: the node's 5xx refusal, then nothing until the idle limit."""
    ledger = _Ledger(monkeypatch, deposit=DEP, reserve_errors=_NODE_5XX)
    conf._remember_offer(SIG, conf.OfferTerms({}, idle_timeout_s=1))
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.send(_request())
        assert conn.recv1()["status"] == 503
        closed = conn.recv1()
    assert closed["type"] == "closed" and closed["reason"] == "idle"
    assert _deposit(closed) == ("released", "node_failure", DEP)
    assert ledger.calls == ["check", "deposit", "reserve", "release:dep"]


def test_a_5xx_about_the_requests_credential_does_not_return_the_deposit(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The request named a credential the node could not take right now (a
    Cashu token: the wallet lock was busy, its mint did not answer). That
    5xx is the credential's, which the client chose: the connection ends as
    unused and its deposit is charged (row 12, not row 6)."""
    ledger = _Ledger(monkeypatch, deposit=DEP, reserve_errors=_WALLET_BUSY)
    conf._remember_offer(SIG, conf.OfferTerms({}, idle_timeout_s=1))
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.send(_request())
        assert conn.recv1()["status"] == 503
        closed = conn.recv1()
    assert closed["type"] == "closed" and closed["reason"] == "idle"
    assert _deposit(closed) == ("charged", "idle", DEP)
    assert ledger.calls == ["check", "deposit", "reserve", "charge:dep"]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_deposit_when_a_settlement_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """Row 6: the node's last frame says what failed and returns the deposit."""
    ledger = _Ledger(monkeypatch, deposit=DEP, settle_error=RuntimeError("db down"))
    monkeypatch.setattr(cws, "SETTLE_RETRY_DELAYS", (0, 0, 0))
    frames = [f for f in _settled(1, http) if f["type"] != "closed"]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request())
        err = conn.until("error")
        assert conn.closed()
    assert err["status"] == 500 and err["fault"] == "node"
    assert err["detail"]["error"]["outcome"] == "charged_reservation"
    assert _deposit(err) == ("released", "node_failure", DEP)
    assert ledger.calls[-2:] == ["charge:rel-1", "release:dep"]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_a_settlement_that_committed_before_its_error_is_receipted(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """The settlement's write commits and then raises (after the commit, while
    the session is refreshed). Its retries find the reservation already
    claimed; the row says ``charged``, the state the settlement wanted, so the
    request is settled after all: the normal receipt at the verified usage,
    and the deposit goes back with it, never ``node_failure``."""
    _secret, pub_hex = node_identity
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    monkeypatch.setattr(cws, "SETTLE_RETRY_DELAYS", (0, 0, 0))
    committed: list[str] = []

    async def settle(billing: Any, usage: dict[str, Any]) -> dict[str, Any]:
        ledger.calls.append(f"settle:{billing.snapshot.release_id}")
        if not committed:
            committed.append(billing.snapshot.release_id)
            raise RuntimeError("refresh failed after the commit")
        raise conf.BillingError("reservation could not be charged", 500)

    async def status(billing: Any) -> str | None:
        return "charged" if billing.snapshot.release_id in committed else "active"

    async def balance(billing: Any) -> int | None:
        return 88000

    monkeypatch.setattr(cws, "settle", settle)
    monkeypatch.setattr(cws, "_reservation_status", status)
    monkeypatch.setattr(cws, "_key_balance", balance)
    monkeypatch.setattr(cws, "settle_cost", lambda b, u: 12 + b.session_fee_msat)
    frames = _settled(1, http)
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        msg = conn.until("receipt")
        last = conn.recv1() if http == "1.1" else None
    assert _verify_schnorr(msg["receipt_json"], msg["sig"], pub_hex)
    receipt = msg["receipt"]
    assert receipt["cost_msats"] == 12 + FEES[0]
    assert receipt["balance_msats"] == 88000
    assert receipt["deposit_released_msat"] == DEP
    if last is not None:
        assert last == {"type": "closed", "reason": "done"}
    assert "charge:rel-1" not in ledger.calls
    assert ledger.calls[-1] == "release:dep"


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_deposit_when_the_first_request_was_received_and_never_settled(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """Row 7: the provider had the request; its reservation is charged, so
    the deposit is not charged on top."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [_request_ok(1, http), _released(1)]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        conn.until("body_released")
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "release:dep",
        "charge:rel-1",
    ]


@pytest.mark.parametrize("http", ["1.1", "2"])
@pytest.mark.parametrize(
    "end",
    [
        {"hang_up": True},
        {"type": "error", "reason": "internal error", "fault": "node"},
    ],
)
def test_a_request_the_sidecar_died_under_costs_nothing(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    http: str,
    end: dict[str, Any],
) -> None:
    """The provider had the request, then the sidecar failed with the client
    there: the client cannot have caused it, so the reservation goes back."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [_request_ok(1, http), _released(1), end]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        last = conn.until("error")
    out = last["request_outcome"]
    assert (out["outcome"], out["reason"], out["cost_msats"]) == (
        "released",
        "sidecar_failure",
        0,
    )
    assert _deposit(last) == ("released", "sidecar_failure", DEP)
    assert ledger.calls[-2:] == ["release:dep", "release:rel-1"]


async def test_a_client_that_stops_reading_cannot_make_its_answer_free(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """A stalled client also ends the sidecar's socket: the node's keepalive
    runs out behind the frames the client does not take, or the sidecar gives
    up. Neither returns the reservation of a request the provider has."""
    from websockets.frames import Close

    ran_out = cws.websockets.ConnectionClosedError(
        None, Close(1011, "keepalive ping timeout"), None
    )
    assert ran_out.sent is not None

    class _Sidecar(_QueueSidecar):
        def __init__(self, exc: Exception | None) -> None:
            chunk = {"type": "x"}
            super().__init__([_ready("2"), _HEAD, chunk, chunk], [])
            self.exc = exc

        async def __anext__(self) -> str:
            if self.queue.empty():
                if self.exc is not None:
                    raise self.exc
                raise StopAsyncIteration
            return await super().__anext__()

    class _Slow(_IdleClient):
        def __init__(self, delay: float) -> None:
            super().__init__()
            self.delay = delay

        async def send_text(self, text: str) -> None:
            if json.loads(text)["type"] == "x":
                await asyncio.sleep(self.delay)
            await super().send_text(text)

    async def run(exc: Exception | None, delay: float) -> tuple[Any, str]:
        ledger = _Ledger(monkeypatch)
        state = cws.SessionState()
        state.framing, state.sid, state.h2_n = "2", SID, 1
        state.billing = await cws.reserve(
            "sk-x", "test-model", 16, SIG, session_fee_due=True
        )
        state.engaged = state.body_released = True
        loop = asyncio.get_running_loop()
        state.released_at = state.h2_request_at = loop.time()
        client = _Slow(delay)
        await cws._run_h2_session(client, _Sidecar(exc), state, loop.time())  # type: ignore[arg-type]
        return client.sent[-1]["request_outcome"]["reason"], ledger.calls[-1]

    monkeypatch.setattr(cws, "CLIENT_SLOW_S", 0.3)
    lost = cws.websockets.ConnectionClosedError(None, None)
    # The sidecar's socket ends under a client that keeps up.
    assert await run(lost, 0.0) == ("sidecar_failure", "release:rel-1")
    assert await run(None, 0.0) == ("sidecar_failure", "release:rel-1")
    # The same end after the client held the relay up, in several short waits.
    assert await run(lost, 0.2) == ("request_received", "charge:rel-1")
    assert await run(None, 0.2) == ("request_received", "charge:rel-1")
    # The node ended the socket itself.
    assert await run(ran_out, 0.0) == ("request_received", "charge:rel-1")


@pytest.mark.parametrize("where", ["_claim_slot", "_dial_sidecar"])
async def test_a_setup_cancelled_before_the_sidecar_answers_returns_its_deposit(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], where: str
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    side = {**SIDE_OFFER, "http": ["2", "1.1"], "h2": H2}
    waiting = asyncio.Event()

    async def hang(*_: Any) -> Any:
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(cws, where, hang)
    state = cws.SessionState()
    task = asyncio.create_task(cws._open_h2_session("s", state, _setup(http="2"), side))
    await asyncio.wait_for(waiting.wait(), 5)
    assert state.h2_deposit is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ledger.calls[-1] == "release:dep" and state.h2_deposit is None
    cws._free_slot(state)


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_deposit_when_the_provider_closed_early_with_nothing_disclosed(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """Row 9: the provider sent bytes and closed before the body was complete,
    and no answer was disclosed. The bytes may be a TLS alert for a record the
    client corrupted, so they are no refusal: the deposit is charged, the
    reservation released in full."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [
        _request_ok(1, http),
        {"type": "upstream_closed_early", "n": 1, "response_bytes": 517},
        {"type": "error", "reason": "upstream closed the connection"},
    ]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        err = conn.until("error")
    assert _deposit(err) == ("charged", "request_abandoned", DEP)
    assert err["request_outcome"]["reason"] == "request_abandoned"
    assert err["request_outcome"]["cost_msats"] == 0
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "charge:dep",
        "release:rel-1",
    ]


@pytest.mark.parametrize("http", ["1.1", "2"])
@pytest.mark.parametrize(
    "status,cost",
    [(429, 2000), (400, 5000), (502, 5000)],
)
def test_an_error_head_disclosed_after_an_early_close_settles_the_request(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    http: str,
    status: int,
    cost: int,
) -> None:
    """The provider answered the request's head with an error head and closed
    before the body was complete; the client discloses the head (the sidecar
    waits for it). It is settled by its status like any error head, except
    that a 5xx before ``body_released`` costs the abandon fee, not the
    reservation (the provider never had the complete request). The
    settlement releases the deposit."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [
        _request_ok(1, http),
        {"type": "upstream_closed_early", "n": 1, "response_bytes": 517},
        _attest(1, http),
        _usage(1, http, usage={"error_status": status, "choices": []}),
        _closed("error_settled"),
    ]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        receipt = conn.until("receipt")["receipt"]
        last = conn.recv1()
    assert last["reason"] == "error_settled" and "deposit" not in last
    assert receipt["cost_msats"] == cost
    assert receipt["deposit_released_msat"] == DEP
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        f"fee:rel-1:{cost}",
        "release:dep",
    ]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_deposit_when_the_client_held_the_request_back_until_the_provider_closed(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """Row 9, not row 8: the provider sent bytes and closed, but the sidecar
    saw the client hold the rest of the request back (or have a control frame
    written inside it) first. The deposit is charged, the reservation
    released in full; no session fee stands in for it."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [
        _request_ok(1, http),
        {
            "type": "upstream_closed_early",
            "n": 1,
            "response_bytes": 517,
            "client_caused": True,
        },
        {"type": "error", "reason": "upstream closed the connection"},
    ]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        err = conn.until("error")
    assert _deposit(err) == ("charged", "request_abandoned", DEP)
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "charge:dep",
        "release:rel-1",
    ]


@pytest.mark.parametrize("http", ["1.1", "2"])
@pytest.mark.parametrize(
    "ending",
    [
        [],  # the client leaves
        [{"type": "error", "reason": "proof pi_win failed"}],  # a failed proof
    ],
)
def test_deposit_when_the_first_request_is_abandoned(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    http: str,
    ending: list[dict[str, Any]],
) -> None:
    """Row 9: accepted, never released. The deposit is charged and the
    reservation released in full: the abandon fee is not kept on top."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [_request_ok(1, http), *ending]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        conn.until("request_ok")
        if ending:
            assert _deposit(conn.recv1()) == ("charged", "request_abandoned", DEP)
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "charge:dep",
        "release:rel-1",
    ]


_TOO_LARGE = {"type": "error", "status": 413, "reason": "frame_too_large"}


def test_an_oversized_client_frame_on_an_unused_connection_is_the_clients_doing(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The sidecar ends the connection for a client frame over its limit,
    without ``fault``: row 12."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    on_setup = [_ready("2"), _HEAD, _TOO_LARGE]
    with _Conn(monkeypatch, http="2", on_setup=on_setup) as conn:
        conn.open()
        frame = conn.recv1()
    assert frame["status"] == 413 and "fault" not in frame
    assert _deposit(frame) == ("charged", "unused", DEP)
    assert ledger.calls == ["check", "deposit", "charge:dep"]


def test_a_client_text_frame_the_node_cannot_parse_is_the_clients_doing(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Valid JSON whose integer has more digits than Python will convert
    raises a plain ``ValueError``: it is a malformed client frame, the client
    ends the connection (row 12), never a failure of the sidecar."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        conn.ws.send_text('{"type":"x","n":' + "9" * 5000 + "}")
        frame = conn.until("error")
        last = frame if "deposit" in frame else conn.recv1()
    assert frame["status"] == 400 and "fault" not in frame
    assert _deposit(last) == ("charged", "unused", DEP)
    assert ledger.calls == ["check", "deposit", "charge:dep"]


def test_a_setup_frame_the_node_cannot_parse_is_refused(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    with _Conn(monkeypatch, http="2") as conn:
        conn.ws.send_text('{"type":"setup","v":3,"n":' + "9" * 5000 + "}")
        frame = conn.recv1()
    assert frame["type"] == "error" and frame["status"] == 400
    assert ledger.calls == []


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_an_oversized_client_frame_with_a_request_open_is_the_clients_doing(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """Row 9: the deposit is charged, the request released in full."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [_request_ok(1, http), _TOO_LARGE]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        frame = conn.until("error")
    assert frame["status"] == 413
    assert _deposit(frame) == ("charged", "request_abandoned", DEP)
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "charge:dep",
        "release:rel-1",
    ]


@pytest.mark.parametrize("fault", ["upstream", "node"])
def test_deposit_when_the_provider_is_unreachable_with_request_1_open(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], fault: str
) -> None:
    """Framing "1.1" dials the provider with request 1 already accepted: a
    failure there is rows 3 and 4, and the request costs nothing either."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    err = {"type": "error", "reason": "connecting timed out", "fault": fault}
    with _Conn(monkeypatch, lambda n: [_request_ok(1), err], "1.1") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        frame = conn.until("error")
    reason = "provider_unreachable" if fault == "upstream" else "sidecar_failure"
    assert _deposit(frame) == ("released", reason, DEP)
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "release:dep",
        "release:rel-1",
    ]


def test_an_abandoned_later_request_keeps_the_abandon_fee(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Once the deposit was released, a dropped request costs the abandon
    fee, and the connection's end says nothing about a deposit."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    answers = {
        1: _settled(1, "2"),
        2: [_request_ok(2, "2"), {"type": "error", "reason": "proof pi_win failed"}],
    }
    with _Conn(monkeypatch, lambda n: answers[n], "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        conn.until("receipt")
        conn.send(_request(2, **_FEE))
        err = conn.until("error")
    assert "deposit" not in err
    assert ledger.calls[-2:] == ["reserve", "fee:rel-2:5000"]
    assert "charge:dep" not in ledger.calls


def test_a_released_later_request_without_a_settlement_is_charged(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    refusal = {"type": "error", "reason": "the disclosed records start before"}
    answers = {
        1: _settled(1, "2"),
        2: [_request_ok(2, "2"), _released(2), refusal],
    }
    with _Conn(monkeypatch, lambda n: answers[n], "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        conn.until("receipt")
        conn.send(_request(2, **_FEE))
        assert "deposit" not in conn.until("error")
    assert ledger.calls[-2:] == ["reserve", "charge:rel-2"]


@pytest.mark.parametrize("http", ["1.1", "2"])
@pytest.mark.parametrize(
    "status,charge",
    [(429, "fee:rel-1:2000"), (404, "fee:rel-1:5000"), (500, "charge:rel-1")],
)
def test_an_error_head_is_a_settlement_and_returns_the_deposit(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    http: str,
    status: int,
    charge: str,
) -> None:
    """Any request the provider received counts: the deposit goes back with
    the error receipt, and the connection closes ``error_settled``."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = _settled(1, http, _error_usage(status, 1, http))
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        receipt = conn.until("receipt")["receipt"]
        assert conn.recv1() == {"type": "closed", "reason": "error_settled"}
    assert receipt["deposit_released_msat"] == DEP
    assert receipt["usage"]["error_status"] == status
    assert ledger.calls == ["check", "deposit", "reserve", charge, "release:dep"]


def test_a_settlement_still_writing_when_the_connection_is_cut_decides_the_deposit(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """An error head disclosed before ``body_released`` is settled; its
    database write is still being retried when the connection is cut. The
    end waits for it: the deposit goes back with the receipt, never charged
    as if the request had been abandoned."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    real_apply = cws._apply_settlement
    real_deadline = cws._h2_deadline

    async def slow_apply(*args: Any, **kw: Any) -> Any:
        await asyncio.sleep(0.6)
        return await real_apply(*args, **kw)

    cut_at: list[float] = []

    def deadline(state: Any, started: float) -> float:
        if state.billing is not None:
            # Cut 0.1 s after the request was accepted: inside the
            # settlement's write.
            if not cut_at:
                cut_at.append(asyncio.get_running_loop().time() + 0.1)
            return cut_at[0]
        return real_deadline(state, started)

    monkeypatch.setattr(cws, "_apply_settlement", slow_apply)
    monkeypatch.setattr(cws, "_h2_deadline", deadline)
    monkeypatch.setattr(cws, "SIDECAR_DRAIN_S", 0.05)
    frames = [_request_ok(1, "2"), _attest(1, "2"), _error_usage(429, 1, "2")]
    with _Conn(monkeypatch, lambda n: frames, "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        receipt = conn.until("receipt")["receipt"]
        last = conn.recv1()
    assert receipt["deposit_released_msat"] == DEP
    assert "deposit" not in last
    assert "charge:dep" not in ledger.calls
    assert ledger.calls[-1] == "release:dep"


def test_an_error_head_after_the_first_settlement_owes_no_session_fee(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """429 on request 2: "less the session fee if still due" is nothing."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    answers = {1: _settled(1, "2"), 2: _settled(2, "2", _error_usage(429, 2, "2"))}
    with _Conn(monkeypatch, lambda n: answers[n], "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        conn.until("receipt")
        conn.send(_request(2, **_FEE))
        receipt = conn.until("receipt")["receipt"]
    assert receipt["cost_msats"] == 0 and "session_fee_msat" not in receipt
    assert ledger.calls[-2:] == ["reserve", "release:rel-2"]


_RST = {"refused": "rst_stream", "error_code": 7, "choices": []}
_GOAWAY = {"refused": "goaway", "error_code": 0, "last_stream_id": 1, "choices": []}


@pytest.mark.parametrize("refusal", [_RST, _GOAWAY])
@pytest.mark.parametrize("released", [False, True])
def test_a_disclosed_refusal_settles_like_a_429(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    refusal: dict[str, Any],
    released: bool,
) -> None:
    """``disclose_reset`` (framing "2"): the provider refused the stream
    without processing it. Before or after ``body_released``, the request
    costs the session fee if still due and nothing more; it is the
    connection's first settlement, so the deposit goes back with the
    receipt, and the connection closes ``error_settled``."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames: list[dict[str, Any]] = [_request_ok(1, "2")]
    if released:
        frames.append(_released(1))
    frames += [_attest(1, "2"), _usage(1, "2", usage=refusal), _closed("error_settled")]
    with _Conn(monkeypatch, lambda n: frames, "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        receipt = conn.until("receipt")["receipt"]
        assert conn.recv1() == {"type": "closed", "reason": "error_settled"}
    assert receipt["usage"] == refusal
    assert receipt["cost_msats"] == 2000
    assert receipt["deposit_released_msat"] == DEP
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "fee:rel-1:2000",
        "release:dep",
    ]


def test_a_refusal_after_the_first_settlement_costs_nothing(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    answers = {
        1: _settled(1, "2"),
        2: [
            _request_ok(2, "2"),
            _attest(2, "2"),
            _usage(2, "2", usage=_RST),
            _closed("error_settled"),
        ],
    }
    with _Conn(monkeypatch, lambda n: answers[n], "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        conn.until("receipt")
        conn.send(_request(2, **_FEE))
        receipt = conn.until("receipt")["receipt"]
    assert receipt["cost_msats"] == 0 and "session_fee_msat" not in receipt
    assert ledger.calls[-2:] == ["reserve", "release:rel-2"]


def test_a_goaway_before_the_body_was_released_does_not_charge_the_deposit(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """§12.10: the provider ends the connection with GOAWAY before any of the
    request reached it (no response bytes in its interval) and closes. Without
    a disclosure that is row 9 (the deposit charged); the client discloses the
    GOAWAY after the close (the sidecar waits for it), and the request is
    settled as a refusal: the deposit goes back, the session fee is kept."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [
        _request_ok(1, "2"),
        {"type": "upstream_closed_early", "n": 1, "response_bytes": 0},
        _attest(1, "2"),
        _usage(1, "2", usage=_GOAWAY),
        _closed("error_settled"),
    ]
    with _Conn(monkeypatch, lambda n: frames, "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        receipt = conn.until("receipt")["receipt"]
        last = conn.recv1()
    assert last["reason"] == "error_settled" and "deposit" not in last
    assert receipt["deposit_released_msat"] == DEP
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "fee:rel-1:2000",
        "release:dep",
    ]
    assert "charge:dep" not in ledger.calls


@pytest.mark.parametrize(
    "usage", [{"refused": "other", "choices": []}, {"refused": True}]
)
def test_an_unknown_refusal_kind_is_not_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    usage: dict[str, Any],
) -> None:
    """Only the two refusals of §5.4 settle for the fee: anything else that
    reaches billing without token usage is priced as usage (here: none)."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [
        _request_ok(1, "2"),
        _released(1),
        _attest(1, "2"),
        _usage(1, "2", usage=usage),
    ]
    with _Conn(monkeypatch, lambda n: frames, "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        conn.until("receipt")
    assert "fee:rel-1:2000" not in ledger.calls


def test_no_deposit_when_the_offer_asks_for_none(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch, deposit=0)
    last = _closed("upstream_closed")
    with _Conn(monkeypatch, http="2", on_setup=[_ready("2"), _HEAD, last]) as conn:
        assert conn.open()["deposit_msat"] == 0
        assert conn.recv1() == last  # nothing to report
    assert ledger.calls == ["check"]


# ---------------------------------------------------------------------------
# billing: the node's ordinary reservation path
# ---------------------------------------------------------------------------


class _Session:
    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _Key:
    hashed_key = "abc"


async def test_check_credential_needs_a_known_offer_and_funds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import routstr.auth as auth
    import routstr.core.db as db

    seen: dict[str, Any] = {}

    async def validate(bearer: str, session: Any, min_cost: int = 0, **_: Any) -> Any:
        seen.update(bearer=bearer, min_cost=min_cost)
        return _Key()

    monkeypatch.setattr(db, "create_session", lambda: _Session())
    monkeypatch.setattr(auth, "validate_bearer_key", validate)
    monkeypatch.setattr(settings, "fixed_pricing", False)
    monkeypatch.setattr(settings, "min_request_msat", 3)

    # An offer this node did not sign (or that expired) is refused first.
    with pytest.raises(conf.BillingError) as unknown:
        await conf.check_credential("sk-x", SIG)
    assert unknown.value.status == 409 and seen == {}
    assert unknown.value.detail["error"]["type"] == "offer_expired"

    # The floor: the largest of 1 msat, the minimum request and the fees.
    conf._remember_offer(SIG, conf.OfferTerms({}))
    assert await conf.check_credential("sk-x", SIG) == "abc"
    assert seen == {"bearer": "sk-x", "min_cost": 3}
    conf._remember_offer(SIG, conf.OfferTerms({}, session_fee_msat=50))
    await conf.check_credential("sk-x", SIG)
    assert seen["min_cost"] == 50
    conf._remember_offer(
        SIG, conf.OfferTerms({}, session_fee_msat=50, abandon_fee_msat=80)
    )
    await conf.check_credential("sk-x", SIG)
    assert seen["min_cost"] == 80

    from fastapi import HTTPException

    async def broke(bearer: str, session: Any, min_cost: int = 0, **_: Any) -> Any:
        raise HTTPException(
            status_code=402, detail={"error": {"message": "no funds", "type": "t"}}
        )

    monkeypatch.setattr(auth, "validate_bearer_key", broke)
    with pytest.raises(conf.BillingError) as refused:
        await conf.check_credential("sk-x", SIG)
    assert refused.value.status == 402
    assert refused.value.detail == {"error": {"message": "no funds", "type": "t"}}
    # The reason a client shows is the message, not a Python repr.
    assert str(refused.value) == "no funds"


async def test_reserve_deposit_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    import routstr.auth as auth
    import routstr.core.db as db

    seen: dict[str, Any] = {}

    async def validate(bearer: str, session: Any, min_cost: int = 0, **_: Any) -> Any:
        seen.update(bearer=bearer, min_cost=min_cost)
        return _Key()

    async def broke(key: Any, cost: int, session: Any) -> Any:
        raise HTTPException(
            status_code=402,
            detail={"error": {"code": "insufficient_balance", "message": "no"}},
        )

    monkeypatch.setattr(db, "create_session", lambda: _Session())
    monkeypatch.setattr(auth, "validate_bearer_key", validate)
    monkeypatch.setattr(auth, "pay_for_request", broke)

    with pytest.raises(conf.BillingError) as unknown:
        await cws.reserve_deposit("sk-x", SIG)
    assert unknown.value.status == 409
    # No deposit in the offer: nothing is reserved.
    conf._remember_offer(SIG, conf.OfferTerms({}, connection_deposit_msat=0))
    assert await cws.reserve_deposit("sk-x", SIG) is None and seen == {}
    # Too little balance: the node's 402 body, marked as the deposit's.
    conf._remember_offer(SIG, conf.OfferTerms({}, connection_deposit_msat=700))
    with pytest.raises(conf.BillingError) as unfunded:
        await cws.reserve_deposit("sk-x", SIG)
    assert seen == {"bearer": "sk-x", "min_cost": 700}
    assert unfunded.value.status == 402
    error = unfunded.value.detail["error"]
    assert error["type"] == "connection_deposit_unfunded"
    assert error["code"] == "insufficient_balance"
    assert error["connection_deposit_msat"] == 700


def _deposit_sig(deposit: int) -> str:
    sig = "de" * 64
    conf._remember_offer(sig, conf.OfferTerms({}, connection_deposit_msat=deposit))
    return sig


def _keyed_validate(billing_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """``validate_bearer_key`` with the ``min_cost`` the setup passes."""
    import routstr.auth as auth
    from routstr.core.db import ApiKey

    async def validate(bearer: str, session: Any, min_cost: int = 0, **_: Any) -> Any:
        return await session.get(ApiKey, bearer)

    monkeypatch.setattr(auth, "validate_bearer_key", validate)


async def test_the_deposit_is_an_ordinary_reservation(
    monkeypatch: pytest.MonkeyPatch, billing_db: Any
) -> None:
    """Reserved through ``pay_for_request``; released, it costs nothing;
    charged, it costs exactly its amount, booked under a name of its own."""
    _keyed_validate(billing_db, monkeypatch)
    sig = _deposit_sig(7000)
    deposit = await conf.reserve_deposit("hk", sig)
    assert deposit is not None and deposit.kind == "deposit"
    assert deposit.reserved_msats == 7000 and deposit.candidate is None
    assert deposit.model_id == conf.DEPOSIT_MODEL_ID
    key = await billing_db.key()
    assert (key.balance, key.reserved_balance) == (3_000_000, 7000)

    assert await conf.release(deposit) == 3_000_000
    key = await billing_db.key()
    assert (key.balance, key.reserved_balance, key.total_spent) == (3_000_000, 0, 0)

    deposit = await conf.reserve_deposit("hk", sig)
    assert deposit is not None
    assert await conf.charge_reservation(deposit) == 2_993_000
    key = await billing_db.key()
    assert (key.balance, key.reserved_balance, key.total_spent) == (2_993_000, 0, 7000)


async def test_a_deposit_and_a_request_are_held_together(
    monkeypatch: pytest.MonkeyPatch, billing_db: Any, fee_settings: None
) -> None:
    """The deposit stays reserved while request 1 is reserved on top; the
    request's reservation is its usage bound plus the larger fee."""
    _keyed_validate(billing_db, monkeypatch)
    deposit = await conf.reserve_deposit("hk", _deposit_sig(7000))
    assert deposit is not None
    billing = await conf.reserve("hk", "ctx-model", 8, _current_sig(), 2000, 10000)
    # 100k context × 12 + 8 × 120 msat at the surcharged rates, + the abandon fee.
    assert billing.reserved_msats == 1_200_960 + 10_000
    key = await billing_db.key()
    assert key.reserved_balance == 7000 + billing.reserved_msats
    usage = {
        "model": "ctx-model",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 8},
    }
    assert (await conf.settle(billing, usage))["cost_msats"] == 12_960 + 2000
    await conf.release(deposit)
    key = await billing_db.key()
    assert (key.reserved_balance, key.total_spent) == (0, 14_960)


async def test_a_settlement_write_that_raises_after_its_commit_counts(
    monkeypatch: pytest.MonkeyPatch, billing_db: Any, fee_settings: None
) -> None:
    """The real billing write commits the charge, then raises: the retries
    find the reservation claimed, and the settlement returns the cost it
    committed (the usage at the frozen rates plus the session fee) and the
    key's balance, charged once."""
    import routstr.upstream.ehbp as ehbp

    monkeypatch.setattr(cws, "SETTLE_RETRY_DELAYS", (0,))
    real_stop = ehbp._stop_reservation_heartbeat
    raised: list[str] = []

    async def stop_then_fail(release_id: str) -> None:
        await real_stop(release_id)
        if not raised:
            raised.append(release_id)
            raise RuntimeError("failed after the commit")

    monkeypatch.setattr(ehbp, "_stop_reservation_heartbeat", stop_then_fail)
    billing = await conf.reserve("hk", "ctx-model", 8, _current_sig(), 2000, 10000)
    usage = {
        "model": "ctx-model",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 8},
    }
    cost, balance = await cws._apply_settlement_retrying(billing, usage, released=True)
    assert raised
    assert cost == 12_960 + 2000
    assert balance == 3_000_000 - cost
    key = await billing_db.key()
    assert (key.balance, key.reserved_balance, key.total_spent) == (
        3_000_000 - cost,
        0,
        cost,
    )


async def test_the_session_fee_is_charged_once_per_connection(
    monkeypatch: pytest.MonkeyPatch, billing_db: Any, fee_settings: None
) -> None:
    """A request after the connection's first settlement reserves the same
    (the abandon fee is still at stake) and owes no session fee."""
    usage = {
        "model": "ctx-model",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 8},
    }
    first = await conf.reserve("hk", "ctx-model", 8, _current_sig(), 2000, 10000)
    later = await conf.reserve(
        "hk", "ctx-model", 8, _current_sig(), 2000, 10000, session_fee_due=False
    )
    assert first.reserved_msats == later.reserved_msats
    assert (first.session_fee_msat, later.session_fee_msat) == (2000, 0)
    assert first.offer_session_fee_msat == later.offer_session_fee_msat == 2000
    assert later.abandon_fee_msat == 10000
    assert (await conf.settle(first, usage))["cost_msats"] == 12_960 + 2000
    assert (await conf.settle(later, usage))["cost_msats"] == 12_960
    # The client still has to accept the offer's fees in every request.
    with pytest.raises(conf.BillingError) as err:
        await conf.reserve("hk", "ctx-model", 8, _current_sig(), session_fee_due=False)
    assert err.value.detail["error"]["type"] == "session_fee_not_accepted"
    # A provider refusal after the first settlement keeps nothing.
    later = await conf.reserve(
        "hk", "ctx-model", 8, _current_sig(), 2000, 10000, session_fee_due=False
    )
    assert cws._fee(later, "session_fee_msat") == 0
    assert cws._fee(later, "abandon_fee_msat") == 10000
    assert await cws._release_keeping_fee(later, "session_fee_msat") == (
        0,
        (await billing_db.key()).balance,
    )
    assert (await billing_db.key()).reserved_balance == 0


# ---------------------------------------------------------------------------
# limits and time
# ---------------------------------------------------------------------------


def test_connection_counts_as_unused_until_its_first_request_is_released(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    _Ledger(monkeypatch)
    frames = [_request_ok(1, "2"), {"sleep": 0.3}, _released(1)]
    with _Conn(monkeypatch, lambda n: frames, "2") as conn:
        conn.open()
        # ``head_written`` alone does not make the connection "used".
        assert cws._unused_by_ip == {"testclient": 1}
        conn.send(_request())
        conn.until("request_ok")
        assert cws._unused_by_ip == {"testclient": 1}
        conn.until("body_released")
        assert cws._unused_by_ip == {}
    assert cws._unused_by_ip == {} and cws._active_sessions == 0


def test_unused_limit_refuses_further_connections(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch)
    monkeypatch.setattr(settings, "confidential_max_unused_per_ip", 1)
    with _Conn(monkeypatch, http="2") as first:
        first.open()
        with _Conn(monkeypatch, http="2") as second:
            err = second.recv1()
            assert err["type"] == "error" and err["status"] == 429
    assert ledger.calls == ["check"]


async def _run_idle(
    monkeypatch: pytest.MonkeyPatch,
    frames: list[dict[str, Any]],
    deposit: int,
    settled: int = 0,
) -> tuple[_Ledger, Any, Any, cws.SessionState]:
    """Run a connection whose client sends nothing until the node ends it."""
    ledger = _Ledger(monkeypatch, deposit=deposit)
    sidecar = _QueueSidecar(frames, [])
    state = cws.SessionState()
    state.framing = "2"
    state.sid = SID
    state.h2_idle_timeout = 0.2
    state.h2_settled = settled
    if deposit:
        state.h2_deposit = await cws.reserve_deposit("sk-client-key", SIG)
    client = _IdleClient()
    started = asyncio.get_running_loop().time()
    await cws._run_h2_session(client, sidecar, state, started)  # type: ignore[arg-type]
    return ledger, client, sidecar, state


async def test_idle_connection_is_closed_after_the_idle_timeout(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The node closes a connection with no request in flight for
    ``idle_timeout_s``. After its first settlement nothing is held."""
    ledger, client, sidecar, _ = await _run_idle(
        monkeypatch, [_ready("2"), _HEAD], 0, settled=1
    )
    assert sidecar.closed
    assert client.sent[-1] == {"type": "closed", "reason": "idle"}
    assert ledger.calls == []


async def test_idle_connection_that_never_carried_a_request_loses_its_deposit(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Row 10."""
    _secret, pub_hex = node_identity
    ledger, client, sidecar, state = await _run_idle(
        monkeypatch, [_ready("2"), _HEAD], DEP
    )
    assert sidecar.closed and state.h2_deposit is None
    assert ledger.calls == ["deposit", "charge:dep"]
    # The client is told in ``closed``, signed like a receipt.
    closed = client.sent[-1]
    assert closed["type"] == "closed" and closed["reason"] == "idle"
    assert _deposit(closed) == ("charged", "idle", DEP)
    record = closed["deposit"]
    assert record["cost_msats"] == DEP and record["sid"] == SID
    assert record["balance_msats"] == 91000
    assert json.loads(closed["deposit_json"]) == record
    assert _verify_schnorr(closed["deposit_json"], closed["deposit_sig"], pub_hex)


def test_refused_requests_do_not_restart_the_idle_time(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Idle counts from ``head_written`` or the last settlement (§8.2). A
    client must not keep an unused connection, its session slot and its
    deposit's lease alive with requests that are refused."""
    ledger = _Ledger(
        monkeypatch,
        deposit=DEP,
        reserve_errors={1: conf.BillingError("model 'x' is not served confidentially")},
    )
    refusal = {"type": "request_refused", "n": 1, "status": 400, "reason": "no"}
    with _Conn(monkeypatch, lambda n: [refusal], "2") as conn:
        conn.open()
        state = cws._live_sids[SID]
        since = state.h2_idle_since
        assert since is not None
        time.sleep(0.05)
        conn.send(_request(model="x"))  # refused by the node
        assert conn.recv1()["status"] == 400
        conn.send(_request())  # refused by the sidecar
        assert conn.recv1() == refusal
        assert state.h2_idle_since == since and state.billing is None
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "reserve",
        "release:rel-2",
        "charge:dep",
    ]


class _LeavingClient(_IdleClient):
    """A client that leaves shortly after the connection opened."""

    async def receive(self) -> dict[str, Any]:
        await asyncio.sleep(0.05)
        return {"type": "websocket.disconnect"}


@pytest.mark.parametrize("deposit", [0, DEP])
async def test_a_connection_nobody_had_the_last_word_on_ends_with_closed_ended(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], deposit: int
) -> None:
    """§12.9: the frame is ``closed`` ``ended``, with or without a deposit."""
    _Ledger(monkeypatch, deposit=deposit)
    state = cws.SessionState()
    state.framing = "2"
    state.sid = SID
    if deposit:
        state.h2_deposit = await cws.reserve_deposit("sk-client-key", SIG)
    client = _LeavingClient()
    sidecar = _QueueSidecar([_ready("2"), _HEAD], [])
    started = asyncio.get_running_loop().time()
    await cws._run_h2_session(client, sidecar, state, started)  # type: ignore[arg-type]
    last = client.sent[-1]
    assert (last["type"], last["reason"]) == ("closed", "ended")
    assert ("deposit" in last) == bool(deposit)


async def test_the_idle_time_never_exceeds_the_sidecars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    now = loop.time()
    st = cws.SessionState()
    st.h2_idle_since = now
    st.h2_idle_timeout, st.h2_idle_secs = 120.0, 300.0
    assert cws._h2_deadline(st, now - 50) == now + 120
    st.h2_idle_secs = 45.0
    assert cws._h2_deadline(st, now - 50) == now + 45 - cws.SIDECAR_IDLE_MARGIN_S


async def test_the_first_idle_time_counts_from_the_providers_first_byte() -> None:
    """A provider's idle timer may run from its handshake: the node counts
    the connection's first idle time from the provider's first byte
    (``head_written.since_answer_ms``), so a client that holds
    ``release_head`` back cannot make the provider's idle close come first
    (§8.2, §12.10 row 5). Without the figure, from the slot."""
    loop = asyncio.get_running_loop()
    cases: list[tuple[Any, Any]] = [
        (40_000, -40.0),
        (0, 0.0),
        (None, "slot"),
        ("9", "slot"),
        (True, "slot"),
        (600_001, "slot"),
    ]
    for since, expect_from in cases:
        st = cws.SessionState()
        st.h2_slot_at = loop.time() - 100
        st.h2_idle_timeout, st.h2_idle_secs = 120.0, 300.0
        frame: dict[str, Any] = {"type": "head_written"}
        if since is not None:
            frame["since_answer_ms"] = since
        out = await cws._on_sidecar_text(json.dumps(frame), None, st)  # type: ignore[arg-type]
        assert out is not None
        assert st.h2_idle_since is not None and st.h2_idle_from is not None
        if expect_from == "slot":
            assert st.h2_idle_from == st.h2_slot_at, since
        else:
            assert abs(st.h2_idle_from - (st.h2_idle_since + expect_from)) < 1e-6, since
        assert cws._h2_deadline(st, st.h2_slot_at) == st.h2_idle_from + 120
    # A settlement starts the idle time afresh, from itself.
    cws._h2_request_done(st)
    assert st.h2_idle_from == st.h2_idle_since


@pytest.mark.parametrize("pending", ["reserving", "queued"])
async def test_a_provider_close_while_a_request_waits_is_not_row_5(
    pending: str,
) -> None:
    """The session loop keeps no idle deadline while a request of the client
    waits or is reserved: a reservation the client made slow (a Cashu
    token whose mint answers late) must not let the provider's idle close
    release the deposit."""
    st = cws.SessionState()
    st.framing = "2"
    if pending == "reserving":
        st.h2_reserving = True
    else:
        answered: asyncio.Future[str | None] = asyncio.Future()
        st.h2_requests.put_nowait(({"type": "request", "n": 1}, answered))
    closed = {"type": "closed", "reason": "upstream_closed"}
    await cws._on_sidecar_text(json.dumps(closed), None, st)  # type: ignore[arg-type]
    assert st.h2_fault is None
    # Idle, nothing waiting: row 5.
    st = cws.SessionState()
    st.framing = "2"
    await cws._on_sidecar_text(json.dumps(closed), None, st)  # type: ignore[arg-type]
    assert st.h2_fault == "provider_closed"


async def test_request_time_limit_charges_a_released_request(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """A request the provider has and that is never disclosed is charged at
    its own time limit; the limit runs from the release."""
    ledger = _Ledger(monkeypatch)
    monkeypatch.setattr(cws, "POST_RELEASE_TIMEOUT_S", 0.3)
    monkeypatch.setattr(cws, "SETTLE_GRACE_S", 0.0)
    answer = [_request_ok(1, "2"), _released(1)]
    state = cws.SessionState()
    state.framing = "2"
    state.sid = SID

    class _Client(_IdleClient):
        def __init__(self) -> None:
            super().__init__()
            self.first = True

        async def receive(self) -> dict[str, Any]:
            if self.first:
                self.first = False
                # After ``head_written`` reached the node.
                await asyncio.sleep(0.05)
                return {"type": "websocket.receive", "text": json.dumps(_request(1))}
            await asyncio.Event().wait()
            return {}

    class _Sidecar(_QueueSidecar):
        async def send(self, data: Any) -> None:
            # The request arrived: answer it.
            for f in answer:
                self.queue.put_nowait(json.dumps(f))

    sidecar = _Sidecar([_ready("2"), _HEAD], [])
    client = _Client()
    await cws._run_h2_session(
        client,  # type: ignore[arg-type]
        sidecar,
        state,
        asyncio.get_running_loop().time(),
    )
    assert any(m.get("status") == 408 for m in client.sent)
    assert ledger.calls == ["reserve", "charge:rel-1"]


def test_the_sidecars_orderly_end_is_the_last_frame(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """``max_requests`` (also ``max_lifetime``, ``max_bytes``): after the
    settlement that reached the limit."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    frames = [*_settled(1, "2"), _closed("max_requests")]
    with _Conn(monkeypatch, lambda n: frames, "2") as conn:
        conn.open()
        conn.send(_request())
        conn.until("receipt")
        assert conn.recv1() == {"type": "closed", "reason": "max_requests"}
        assert conn.closed()
    assert ledger.calls[-1] == "release:dep"


def test_the_proof_channels_outlive_the_offers_connection_lifetime(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    side = {**SIDE_OFFER, "h2": {**H2, "max_lifetime_s": 7200}}
    _Ledger(monkeypatch, side=side)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        assert cws._live_sids[SID].h2_max_lifetime == 7200.0
        assert cws._live_sids[SID].h2_idle_secs == 300.0


# ---------------------------------------------------------------------------
# image requests on a connection
# ---------------------------------------------------------------------------


def test_a_chat_request_and_an_image_request_share_a_connection(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES, images=True)
    answers = {
        1: _settled(1, "2"),
        2: _settled(2, "2", _flat_usage(2, "2", 2)),
        3: _settled(3, "2"),
    }
    with _Conn(monkeypatch, lambda n: answers[n], "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        chat = conn.until("receipt")["receipt"]
        conn.send(_image_request(2, count=2, **_FEE))
        image = conn.until("receipt")["receipt"]
        conn.send(_request(3, **_FEE))
        again = conn.until("receipt")["receipt"]
    assert chat["deposit_released_msat"] == DEP and chat["cost_msats"] == 2012
    assert "kind" not in chat and chat["rates"] == RATES
    # The image: the flat price, no session fee (it was charged with request 1).
    assert image["kind"] == "images" and image["n"] == 2 and image["http"] == "2"
    assert image["cost_msats"] == 2 * IMAGE_PRICE
    assert image["reserved_msats"] == 2 * IMAGE_PRICE + 5000
    assert "deposit_released_msat" not in image and "session_fee_msat" not in image
    assert again["cost_msats"] == 12
    assert conn.holder["requests"][1] == {
        "type": "request",
        "n": 2,
        "kind": "images",
        "model": "z-image-turbo",
        "count": 2,
        "body_len": 150,
        "suffix": IMAGE_SUFFIX,
    }
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve",
        "settle:rel-1",
        "release:dep",
        "reserve_image",
        "flat:rel-2",
        "reserve",
        "settle:rel-3",
    ]
    assert [r["session_fee_due"] for r in ledger.reserved] == [True, False, False]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_an_image_request_as_the_first_request_returns_the_deposit(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES, images=True)
    frames = _settled(1, http, _flat_usage(1, http))
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_image_request(**_FEE))
        receipt = conn.until("receipt")["receipt"]
    # The price plus the session fee, due with the first settlement.
    assert receipt["cost_msats"] == IMAGE_PRICE + 2000
    assert receipt["session_fee_msat"] == 2000
    assert receipt["deposit_released_msat"] == DEP
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve_image",
        "flat:rel-1",
        "release:dep",
    ]


def test_an_abandoned_image_request(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """As a chat request: before any settlement the deposit is charged and
    the reservation released; afterwards the abandon fee is kept."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES, images=True)
    fail = {"type": "error", "reason": "proof pi_win failed"}
    with _Conn(monkeypatch, lambda n: [_request_ok(n, "2"), fail], "2") as conn:
        conn.open()
        conn.send(_image_request(**_FEE))
        assert _deposit(conn.until("error")) == ("charged", "request_abandoned", DEP)
    assert ledger.calls == [
        "check",
        "deposit",
        "reserve_image",
        "charge:dep",
        "release:rel-1",
    ]

    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES, images=True)
    answers = {1: _settled(1, "2"), 2: [_request_ok(2, "2"), fail]}
    with _Conn(monkeypatch, lambda n: answers[n], "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        conn.until("receipt")
        conn.send(_image_request(2, **_FEE))
        conn.until("error")
    assert ledger.calls[-2:] == ["reserve_image", "fee:rel-2:5000"]


async def test_flat_settlement_owes_the_session_fee_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charged: list[int] = []

    async def charge(billing: Any, cost: int) -> int:
        charged.append(cost)
        return 0

    monkeypatch.setattr(conf, "_charge", charge)

    def billing(fee: int) -> conf.Billing:
        return conf.Billing(
            "k",
            "img",
            None,
            2 * 10_000 + 5000,
            None,
            {},
            session_fee_msat=fee,
            offer_session_fee_msat=2000,
            abandon_fee_msat=5000,
            kind="images",
            count=2,
            msat_per_image=10_000,
        )

    assert (await conf.settle_flat(billing(2000)))["cost_msats"] == 22_000
    assert (await conf.settle_flat(billing(0)))["cost_msats"] == 20_000
    assert charged == [22_000, 20_000]


# ---------------------------------------------------------------------------
# which side ended the connection, deposit atomicity, refusals, slots
# ---------------------------------------------------------------------------


async def test_a_sidecar_that_dies_under_a_frame_is_a_sidecar_failure_whichever_pump_ends_first(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The client pump fails to forward a frame (the sidecar's socket is
    gone) and finishes before the sidecar pump sees the end: the verdict
    waits for the sidecar pump, so the deposit is released as the sidecar's
    failure, not charged as unused. A last frame the sidecar did send before
    its socket ended still decides."""

    class _Upstream(_QueueSidecar):
        def __init__(self, last: dict[str, Any] | None) -> None:
            super().__init__([_ready("2"), _HEAD], [])
            self.last = last

        async def send(self, data: Any) -> None:
            async def end_later() -> None:
                await asyncio.sleep(0.3)
                if self.last is not None:
                    self.queue.put_nowait(json.dumps(self.last))
                self.queue.put_nowait(None)

            asyncio.ensure_future(end_later())
            raise cws.websockets.ConnectionClosedError(None, None)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed = True

    class _Client(_IdleClient):
        def __init__(self) -> None:
            super().__init__()
            text = json.dumps({"type": "settings_seen", "header_table_size": None})
            self.frames = [{"type": "websocket.receive", "text": text}]

        async def receive(self) -> dict[str, Any]:
            await asyncio.sleep(0.05)
            if self.frames:
                return self.frames.pop()
            await asyncio.Event().wait()
            return {}

    async def run(
        last: dict[str, Any] | None,
    ) -> tuple[cws.SessionState, list[str], _Client]:
        ledger = _Ledger(monkeypatch, deposit=DEP)
        state = cws.SessionState()
        state.framing, state.sid = "2", SID
        state.h2_deposit = await cws.reserve_deposit("sk-client-key", SIG)
        client = _Client()
        loop = asyncio.get_running_loop()
        await cws._run_h2_session(client, _Upstream(last), state, loop.time())  # type: ignore[arg-type]
        return state, ledger.calls, client

    state, calls, client = await run(None)
    assert state.h2_fault == "sidecar_failure"
    assert calls == ["deposit", "release:dep"]
    assert (
        client.sent[-1]["fault"] == "node"
        and _deposit(client.sent[-1])[1] == "sidecar_failure"
    )
    # The sidecar's own last frame arrived first: it decides (row 12).
    state, calls, client = await run({"type": "error", "reason": "proof pi_nk failed"})
    assert state.h2_fault is None and calls == ["deposit", "charge:dep"]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_a_deposit_that_cannot_be_released_at_the_first_settlement_is_kept_and_reported(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """The first settlement's charge is written but the deposit's release
    fails every retry: no receipt (it would have to report the release), the
    node's error says what was charged, the deposit stays the connection's
    and its end releases it, signed (row 6)."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    monkeypatch.setattr(cws, "SETTLE_RETRY_DELAYS", (0, 0, 0))
    inner = cws.release
    fails = {"left": 4}

    async def release(billing: Any) -> int | None:
        if billing.snapshot.release_id == "dep" and fails["left"] > 0:
            fails["left"] -= 1
            ledger.calls.append("release-failed:dep")
            raise RuntimeError("db down")
        return await inner(billing)

    monkeypatch.setattr(cws, "release", release)
    frames = [f for f in _settled(1, http) if f["type"] != "closed"]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request())
        got = []
        while True:
            m = conn.recv1()
            got.append(m["type"])
            if m["type"] == "error":
                break
        assert conn.closed()
    assert "receipt" not in got
    assert m["status"] == 500 and m["fault"] == "node"
    assert m["detail"]["error"]["outcome"] == "charged_usage:12"
    assert _deposit(m) == ("released", "node_failure", DEP)
    assert ledger.calls[-6:] == ["settle:rel-1"] + ["release-failed:dep"] * 4 + [
        "release:dep"
    ]


def test_requests_refused_in_a_row_end_the_connection(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Refused requests hold nothing and cost nothing, so they are bounded:
    the refusal after MAX_REFUSED_IN_A_ROW ends the connection (429) and a
    connection that carried only refused requests loses its deposit."""
    limit = cws.MAX_REFUSED_IN_A_ROW
    errors = {
        i: conf.BillingError("Insufficient balance", 402) for i in range(1, limit + 2)
    }
    ledger = _Ledger(monkeypatch, deposit=DEP, reserve_errors=errors)
    with _Conn(monkeypatch, http="2") as conn:
        conn.open()
        for _ in range(limit):
            conn.send(_request())
            assert conn.recv1()["type"] == "request_refused"
        conn.send(_request())
        err = conn.recv1()
        assert err["type"] == "error" and err["status"] == 429
        assert conn.closed()
    assert _deposit(err) == ("charged", "unused", DEP)
    assert (
        ledger.calls.count("reserve") == limit + 1 and ledger.calls[-1] == "charge:dep"
    )


def test_an_accepted_request_restarts_the_refusal_count(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    limit = cws.MAX_REFUSED_IN_A_ROW
    # Refusals 1..limit, then an accepted request, then limit refusals more.
    errors = {
        i: conf.BillingError("Insufficient balance", 402) for i in range(1, limit + 1)
    }
    errors.update(
        {
            i: conf.BillingError("Insufficient balance", 402)
            for i in range(limit + 2, 2 * limit + 2)
        }
    )
    _Ledger(monkeypatch, deposit=DEP, reserve_errors=errors)
    with _Conn(monkeypatch, lambda n: _settled(n, "2"), "2") as conn:
        conn.open()
        for _ in range(limit):
            conn.send(_request())
            assert conn.recv1()["type"] == "request_refused"
        conn.send(_request())
        assert conn.until("receipt")["receipt"]["n"] == 1
        for _ in range(limit):
            conn.send(_request(2))
            assert conn.recv1()["type"] == "request_refused"


def test_a_provider_close_after_client_frames_on_an_unused_connection_is_not_the_providers(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Row 5 releases the deposit when the provider closed an open, idle
    connection; after control frames of the client on a connection that
    carried no request the close may be the client's doing (the sidecar
    flags it): charged as unused."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    last = {"type": "closed", "reason": "upstream_closed", "after_client_frames": True}
    with _Conn(monkeypatch, http="2", on_setup=[_ready("2"), _HEAD, last]) as conn:
        conn.open()
        frame = conn.recv1()
        assert conn.closed()
    assert _deposit(frame) == ("charged", "unused", DEP)
    assert ledger.calls == ["check", "deposit", "charge:dep"]


def _holder(
    addr: str, idle_since: float | None, settled: int = 1, busy: bool = False
) -> cws.SessionState:
    s = cws.SessionState()
    s.addr_key = addr
    s.h2_settled = settled
    s.h2_idle_since = idle_since
    if busy:
        s.billing = object()  # type: ignore[assignment]
    return s


async def _claim(states: list[cws.SessionState]) -> None:
    for s in states:
        await cws._claim_slot(s)
        cws._mark_used(s)


async def test_a_full_node_evicts_the_longest_idle_used_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Load: 32 connections, each settled one request and idles. A 33rd
    setup closes the one idle longest (its deposit was already released)
    instead of being refused; connections with a request in flight or
    unused and younger than ``confidential_evict_unused_after_s`` are never
    evicted, and with only those left the node refuses."""
    monkeypatch.setattr(cws, "EVICT_WAIT_S", 0.01)
    monkeypatch.setattr(settings, "confidential_max_active_per_ip", 0)
    states = [_holder(f"198.51.100.{i}", 100.0 + i) for i in range(cws.MAX_SESSIONS)]
    await _claim(states)
    assert cws._active_sessions == cws.MAX_SESSIONS
    newcomer = _holder("203.0.113.9", None, settled=0)
    await cws._claim_slot(newcomer)
    assert states[0].h2_evicted and states[0].h2_moved.is_set()
    assert not any(s.h2_evicted for s in states[1:])
    assert cws._active_sessions == cws.MAX_SESSIONS and newcomer.counted
    assert states[0] not in cws._slot_holders
    # The rest busy (a request in flight) or unused: nothing to evict.
    for s in states[1:]:
        s.billing = object()  # type: ignore[assignment]
    cws._mark_used(newcomer)
    with pytest.raises(cws.SetupError) as exc:
        await cws._claim_slot(_holder("203.0.113.10", None, settled=0))
    assert exc.value.status == 503
    # Every slot freed once, whatever ended first.
    for s in [*states, newcomer]:
        cws._free_slot(s)
    assert (
        cws._active_sessions == 0
        and cws._active_by_ip == {}
        and cws._slot_holders == {}
    )


async def test_an_address_has_a_total_limit_and_evicts_its_own_idle_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One address may not hold every slot with used, mostly idle
    connections: at ``confidential_max_active_per_ip`` its new setup closes
    its own longest-idle used connection, or is refused (429)."""
    monkeypatch.setattr(cws, "EVICT_WAIT_S", 0.01)
    monkeypatch.setattr(settings, "confidential_max_active_per_ip", 3)
    other = _holder("198.51.100.1", 1.0)
    mine = [_holder("203.0.113.1", 10.0 + i) for i in range(3)]
    await _claim([other, *mine])
    await cws._claim_slot(_holder("203.0.113.1", None, settled=0))
    assert mine[0].h2_evicted and not other.h2_evicted
    assert cws._active_by_ip == {"198.51.100.1": 1, "203.0.113.1": 3}
    for s in mine[1:]:
        s.billing = object()  # type: ignore[assignment]
    with pytest.raises(cws.SetupError) as exc:
        await cws._claim_slot(_holder("203.0.113.1", None, settled=0))
    assert exc.value.status == 429 and "this address" in str(exc.value)


async def test_an_evicted_idle_connection_closes_in_order(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """The connection the slot was taken from ends with ``closed`` reason
    ``evicted``; it holds nothing (its deposit went back at its first
    settlement), so nothing is charged."""
    ledger = _Ledger(monkeypatch)
    state = cws.SessionState()
    state.framing, state.sid = "2", SID
    state.h2_settled, state.h2_idle_since = 1, asyncio.get_running_loop().time()
    sidecar = _QueueSidecar([_ready("2"), _HEAD], [])
    client = _IdleClient()

    async def evict_soon() -> None:
        await asyncio.sleep(0.1)
        state.h2_evicted = True
        state.h2_moved.set()

    asyncio.ensure_future(evict_soon())
    loop = asyncio.get_running_loop()
    await cws._run_h2_session(client, sidecar, state, loop.time())  # type: ignore[arg-type]
    assert client.sent[-1] == {"type": "closed", "reason": "evicted"}
    assert ledger.calls == []


def _unused(addr: str, age: float, **kw: Any) -> cws.SessionState:
    """A slot holder with no settled request whose slot was claimed ``age``
    seconds ago (set by ``_claim_aged``)."""
    s = _holder(addr, kw.pop("idle_since", None), settled=0)
    s._age = age  # type: ignore[attr-defined]
    for k, v in kw.items():
        setattr(s, k, v)
    return s


async def _claim_aged(states: list[cws.SessionState]) -> None:
    now = asyncio.get_running_loop().time()
    for s in states:
        await cws._claim_slot(s)
        s.h2_slot_at = now - getattr(s, "_age", 0.0)


def _eviction_limits(
    monkeypatch: pytest.MonkeyPatch, unused: int = 0, per_addr: int = 0
) -> None:
    monkeypatch.setattr(cws, "EVICT_WAIT_S", 0.01)
    monkeypatch.setattr(settings, "confidential_max_active_per_ip", per_addr)
    monkeypatch.setattr(settings, "confidential_max_unused_per_ip", unused)
    monkeypatch.setattr(settings, "confidential_evict_unused_after_s", 60)


async def test_a_full_node_evicts_an_unused_connection_of_the_address_holding_most(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slot pressure (§8.4) on a full node with no idle used connection: the
    victim is an unused connection past the minimum age of the address that
    holds the most of them (ties: the oldest connection). A lone connection
    goes only once no address holds more than one. Younger ones are safe;
    with the minimum age at 0 nothing unused is closed."""
    _eviction_limits(monkeypatch)
    lone = _unused("198.51.100.1", 900.0)  # the oldest, alone at its address
    hoard = [_unused("198.51.100.2", 100.0 + i) for i in range(3)]
    young = [_unused(f"198.51.100.{10 + i}", 10.0) for i in range(cws.MAX_SESSIONS - 4)]
    await _claim_aged([lone, *hoard, *young])
    await cws._claim_slot(_holder("203.0.113.9", None, settled=0))
    # The hoarding address first, its oldest connection.
    assert [s.h2_evicted for s in hoard] == [False, False, True]
    assert hoard[2].h2_evict_unused_at == 3
    assert not lone.h2_evicted
    await cws._claim_slot(_holder("203.0.113.10", None, settled=0))
    assert hoard[1].h2_evicted and hoard[1].h2_evict_unused_at == 2
    assert not lone.h2_evicted
    # One each: the oldest of the tie.
    await cws._claim_slot(_holder("203.0.113.11", None, settled=0))
    assert lone.h2_evicted and lone.h2_evict_unused_at == 1
    assert not hoard[0].h2_evicted
    monkeypatch.setattr(settings, "confidential_evict_unused_after_s", 0)
    assert cws._unused_victim(None) is None


async def test_an_address_never_evicts_one_holding_fewer_than_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup from an address that holds at least as many evictable unused
    connections as any other closes its own oldest (charged like any), never
    a connection of an address holding fewer; one holding more is fair game."""
    _eviction_limits(monkeypatch)
    spare = _unused("198.51.100.1", 900.0)  # an honest lone spare, the oldest
    mine = [_unused("203.0.113.1", 100.0 + i) for i in range(2)]
    young = [_unused(f"198.51.100.{10 + i}", 10.0) for i in range(cws.MAX_SESSIONS - 3)]
    await _claim_aged([spare, *mine, *young])
    await cws._claim_slot(_holder("203.0.113.1", None, settled=0))
    assert mine[1].h2_evicted and mine[1].h2_evict_unused_at == 2
    assert not spare.h2_evicted and not mine[0].h2_evicted
    # One each now (the newcomer is too young): a tie goes to the asker's own.
    await cws._claim_slot(_holder("203.0.113.1", None, settled=0))
    assert mine[0].h2_evicted and not spare.h2_evicted
    # An address holding more than the asker loses its oldest.
    cws._free_slot(young[0])
    big = [_unused("198.51.100.77", 300.0 + i) for i in range(3)]
    for s in young[1:3]:
        cws._free_slot(s)
    await _claim_aged(big)
    own = _unused("203.0.113.1", 200.0)
    cws._free_slot(young[3])
    await _claim_aged([own])
    await cws._claim_slot(_holder("203.0.113.1", None, settled=0))
    assert big[2].h2_evicted and not own.h2_evicted and not spare.h2_evicted


async def test_the_minimum_age_is_the_one_of_the_connections_offer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection keeps the ``evict_unused_after_s`` of the signed offer it
    was opened on (0: never closed while unused)."""
    _eviction_limits(monkeypatch)
    late = _unused("198.51.100.1", 200.0)
    late.offer_terms = conf.OfferTerms({}, evict_unused_after_s=300)
    never = _unused("198.51.100.2", 5000.0)
    never.offer_terms = conf.OfferTerms({}, evict_unused_after_s=0)
    plain = _unused("198.51.100.3", 70.0)
    await _claim_aged([late, never, plain])
    now = asyncio.get_running_loop().time()
    assert cws._evictable_unused(now) == [plain]
    late.h2_slot_at = now - 301
    assert set(cws._evictable_unused(now)) == {late, plain}


async def test_an_unused_connection_still_setting_up_or_with_a_request_is_not_evicted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the minimum age an unused connection is still safe while its
    handshake runs, its 2PC moves bytes (up to the 2PC limit), or a request
    is queued, being reserved or in flight (from its acceptance to its
    settlement). A framing-"1.1" request 1 that has no ClientHello
    ``HEAD_GRACE_S`` after its acceptance does not protect it."""
    monkeypatch.setattr(settings, "confidential_evict_unused_after_s", 60)
    loop = asyncio.get_running_loop()
    now = loop.time()

    def mk(**kw: Any) -> cws.SessionState:
        s = cws.SessionState()
        s.h2_slot_at = now - kw.pop("age", 100.0)
        for k, v in kw.items():
            setattr(s, k, v)
        return s

    assert not cws._unused_busy(mk(), now)
    assert cws._unused_busy(mk(h2_hello_at=now - 5), now)
    assert not cws._unused_busy(mk(h2_hello_at=now - 61), now)
    # ``head_written``: the handshake is over, and the first ``request`` has
    # ``HEAD_GRACE_S`` to arrive.
    assert cws._unused_busy(mk(h2_hello_at=now - 5, h2_idle_since=now - 1), now)
    assert not cws._unused_busy(mk(h2_hello_at=now - 30, h2_idle_since=now - 16), now)
    assert cws._unused_busy(mk(zk_active_at=now - 3), now)
    assert not cws._unused_busy(mk(zk_active_at=now - 20), now)
    assert not cws._unused_busy(mk(age=200.0, zk_active_at=now - 1), now)
    assert cws._unused_busy(mk(h2_reserving=True), now)
    queued = mk()
    queued.h2_requests.put_nowait(({}, loop.create_future()))
    assert cws._unused_busy(queued, now)
    # A request in flight, however long: accepted, released or not.
    assert cws._unused_busy(mk(billing=object(), h2_request_at=now - 500), now)
    assert cws._unused_busy(mk(billing=object(), body_released=True), now)
    # Framing "1.1": request 1 comes before the 2PC and the ClientHello.
    h11 = {"framing": "1.1", "billing": object()}
    assert cws._unused_busy(mk(**h11, h2_request_ok_at=now - 5), now)
    assert not cws._unused_busy(mk(**h11, h2_request_ok_at=now - 20), now)
    # The client's time starts when the request is acknowledged, not when it
    # was reserved: a late acknowledgement leaves it the whole grace.
    late = {**h11, "h2_request_at": now - 100}
    assert cws._unused_busy(mk(**late), now)
    assert cws._unused_busy(mk(**late, h2_request_ok_at=now - 1), now)
    assert cws._unused_busy(
        mk(**h11, h2_request_ok_at=now - 20, zk_active_at=now - 3), now
    )
    assert not cws._unused_busy(
        mk(**h11, h2_request_ok_at=now - 20, zk_active_at=now - 3, age=200.0), now
    )
    assert cws._unused_busy(
        mk(**h11, h2_request_ok_at=now - 500, h2_hello_at=now - 1), now
    )
    assert cws._unused_busy(
        mk(**h11, h2_request_ok_at=now - 500, h2_hello_at=now - 100), now
    )


async def test_a_setup_that_is_refused_evicts_nobody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At its unused limit an address may close only its own evictable
    unused connection; without one the setup is refused (429) and nothing
    anywhere is closed, also on a full node."""
    _eviction_limits(monkeypatch, unused=2)
    mine = [_unused("203.0.113.1", 30.0), _unused("203.0.113.1", 20.0)]  # too young
    others = [_unused(f"198.51.100.{i}", 900.0) for i in range(cws.MAX_SESSIONS - 2)]
    await _claim_aged([*mine, *others])
    with pytest.raises(cws.SetupError) as exc:
        await cws._claim_slot(_holder("203.0.113.1", None, settled=0))
    assert exc.value.status == 429
    assert not any(s.h2_evicted for s in [*mine, *others])


async def test_a_setup_closes_nobody_while_the_sidecar_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup that needs a victim while the node's last attempt to reach
    the sidecar failed is refused (503) before it closes anything: its own
    dial would fail and the victim would be lost for nothing. The claim
    takes the slot without waiting for the victim; the caller waits."""
    _eviction_limits(monkeypatch)
    old = [_unused(f"198.51.100.{i}", 900.0) for i in range(cws.MAX_SESSIONS)]
    await _claim_aged(old)
    monkeypatch.setitem(conf._SIDECAR_CACHE, "failed_at", 1.0)
    with pytest.raises(cws.SetupError) as exc:
        await cws._claim_slot(_holder("203.0.113.9", None, settled=0))
    assert exc.value.status == 503
    assert not any(s.h2_evicted for s in old)
    monkeypatch.setitem(conf._SIDECAR_CACHE, "failed_at", None)
    monkeypatch.setattr(cws, "EVICT_WAIT_S", 30.0)
    newcomer = _holder("203.0.113.9", None, settled=0)
    victim = await asyncio.wait_for(cws._claim_slot(newcomer), 1.0)
    assert victim is old[0] and victim.h2_evicted and newcomer.counted


async def test_concurrent_setups_evict_no_more_than_they_take(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Setups claim one at a time: K setups from one address at its unused
    limit each close at most one connection, only when it then takes the
    slot; one whose limit stays full is refused having closed nothing."""
    _eviction_limits(monkeypatch, unused=3)
    mine = [_unused("203.0.113.1", 100.0 + i) for i in range(3)]
    await _claim_aged(mine)
    news = [_holder("203.0.113.1", None, settled=0) for _ in range(5)]
    results = await asyncio.gather(
        *(cws._claim_slot(n) for n in news), return_exceptions=True
    )
    taken = [n for n, r in zip(news, results) if not isinstance(r, Exception)]
    refused = [r for r in results if isinstance(r, cws.SetupError)]
    evicted = [s for s in mine if s.h2_evicted]
    # Three evictable victims: three setups take their slots, two are refused.
    assert len(taken) == 3 and len(refused) == 2 and len(evicted) == 3
    assert all(r.status == 429 for r in refused)
    assert cws._unused_by_ip["203.0.113.1"] == 3


async def test_an_address_at_its_unused_limit_evicts_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The per-address unused limit yields to that address's oldest
    evictable unused connection, never another address's."""
    _eviction_limits(monkeypatch, unused=4)
    other = _unused("198.51.100.1", 900.0)
    mine = [_unused("203.0.113.1", 90.0 + i) for i in range(4)]
    await _claim_aged([other, *mine])
    await cws._claim_slot(_holder("203.0.113.1", None, settled=0))
    victim = mine[3]
    assert victim.h2_evicted and victim.h2_evict_unused_at == 4
    assert not other.h2_evicted


async def _run_evicted(
    monkeypatch: pytest.MonkeyPatch, unused_at_address: int
) -> tuple[dict[str, Any], "_Ledger"]:
    ledger = _Ledger(monkeypatch, deposit=DEP)
    state = cws.SessionState()
    state.framing, state.sid, state.h2_ready = "2", SID, True
    state.h2_idle_since = asyncio.get_running_loop().time()
    state.h2_deposit = await cws.reserve_deposit("sk-x", SIG)
    state.h2_deposit_msat = DEP
    sidecar = _QueueSidecar([_ready("2"), _HEAD], [])
    client = _IdleClient()

    async def evict_soon() -> None:
        await asyncio.sleep(0.1)
        await cws._evict_idle(state, unused_at_address)

    asyncio.ensure_future(evict_soon())
    loop = asyncio.get_running_loop()
    await cws._run_h2_session(client, sidecar, state, loop.time())  # type: ignore[arg-type]
    return client.sent[-1], ledger


async def test_an_evicted_unused_connection_is_always_charged(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """``closed`` ``evicted`` with ``unused: true``; the deposit is charged
    (``evicted``) whatever its address held, with that count signed and no
    threshold."""
    _secret, pub_hex = node_identity
    for n in (4, 1):
        last, ledger = await _run_evicted(monkeypatch, n)
        assert (
            last["type"] == "closed"
            and last["reason"] == "evicted"
            and last["unused"] is True
        )
        assert _deposit(last) == ("charged", "evicted", DEP)
        assert last["deposit"]["evicted"] == {"unused_at_address": n}
        assert _verify_schnorr(last["deposit_json"], last["deposit_sig"], pub_hex)
        assert json.loads(last["deposit_json"])["evicted"] == {"unused_at_address": n}
        assert ledger.calls[-1] == "charge:dep"


async def test_a_first_request_cut_by_an_eviction_is_released_in_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An eviction that meets an accepted first request not yet written in
    full (a race in framing "2"; in framing "1.1" a request 1 still without
    its ClientHello) is not a request the provider had: the request is
    released in full, also when the offer has an abandon fee; the deposit is
    charged (``evicted``), never the abandon fee on top."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    for framing in ("2", "1.1"):
        state = cws.SessionState()
        state.framing, state.sid, state.h2_ready, state.h2_n = framing, SID, True, 1
        state.h2_deposit = await cws.reserve_deposit("sk-x", SIG)
        state.billing = await cws.reserve(
            "sk-x", "test-model", 16, SIG, session_fee_due=True
        )
        state.engaged = True  # the sidecar accepted it (``request_ok``)
        cws._evict_for_slot(state, 1)
        ledger.calls.clear()
        deposit = await cws._h2_end_deposit(state, "evicted")
        await cws._finalize(state)
        assert deposit is not None
        assert (deposit["outcome"], deposit["reason"]) == ("charged", "evicted")
        assert state.h2_unsettled is not None
        assert (state.h2_unsettled["outcome"], state.h2_unsettled["reason"]) == (
            "released",
            "evicted",
        )
        assert state.h2_unsettled["cost_msats"] == 0
        assert not any(c.startswith("fee:") for c in ledger.calls), ledger.calls


async def test_an_evicted_request_without_a_deposit_keeps_the_abandon_fee(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no deposit held (``connection_deposit_msat`` 0) nothing pays for
    an accepted request an eviction cuts: it keeps the abandon fee, as when
    its client leaves. Otherwise a client could close its own framing-"1.1"
    request 1 with a newer setup and pay less than by leaving it."""
    ledger = _Ledger(monkeypatch, deposit=0, fees=FEES)
    for framing in ("2", "1.1"):
        state = cws.SessionState()
        state.framing, state.sid, state.h2_ready, state.h2_n = framing, SID, True, 1
        state.billing = await cws.reserve(
            "sk-x", "test-model", 16, SIG, session_fee_due=True
        )
        state.engaged = True
        cws._evict_for_slot(state, 1)
        ledger.calls.clear()
        assert await cws._h2_end_deposit(state, "evicted") is None
        await cws._finalize(state)
        out = state.h2_unsettled
        assert out is not None
        assert (out["outcome"], out["reason"]) == ("charged", "evicted")
        assert out["cost_msats"] == max(FEES), out
        assert any(c.startswith("fee:") for c in ledger.calls), ledger.calls


async def test_the_deposit_verdict_waits_for_a_settlement_that_is_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settlement holds ``state.lock`` while it writes. A connection end
    that meets it decides the deposit only after it: read earlier, the
    verdict would see the request as abandoned and charge the deposit,
    and the settlement would then charge the request as well."""
    _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    state = cws.SessionState()
    state.framing, state.sid, state.h2_ready, state.h2_n = "2", SID, True, 1
    state.h2_deposit = await cws.reserve_deposit("sk-x", SIG)
    state.billing = await cws.reserve(
        "sk-x", "test-model", 16, SIG, session_fee_due=True
    )
    state.engaged = True
    writing = asyncio.Event()

    async def slow_settlement() -> None:
        async with state.lock:
            writing.set()
            await asyncio.sleep(0.05)
            state.h2_settled += 1  # the request reached its settlement

    settle = asyncio.create_task(slow_settlement())
    await writing.wait()
    deposit = await cws._h2_end_deposit(state, "client_gone")
    await settle
    assert deposit is not None
    assert (deposit["outcome"], deposit["reason"]) == ("released", "request_settled")
    assert not state.h2_deposit_for_request


async def test_the_pump_does_not_read_the_next_request_as_a_failed_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check after a settlement is about the request it settled: when
    the client's next request was reserved before the pump resumed, that
    request is not a settlement that failed."""
    state = cws.SessionState()
    state.sid, state.h2_n = SID, 1
    first: Any = object()
    nxt: Any = object()
    state.billing = first

    async def settle(_msg: Any, _ws: Any, st: Any) -> None:
        st.billing = nxt  # settled, and the next request already reserved

    monkeypatch.setattr(cws, "_settle", settle)
    errors: list[Any] = []
    monkeypatch.setattr(cws, "_node_error", lambda *a: errors.append(a))
    usage = json.dumps({"type": "usage", "sid": SID, "n": 1})
    await cws._on_sidecar_text(usage, None, state)  # type: ignore[arg-type]
    assert errors == []


def _const_status(status: str | None) -> Any:
    async def read(_billing: Any) -> str | None:
        return status

    return read


async def test_a_deposit_that_could_not_be_charged_does_not_pay_for_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An abandoned first request is paid by the connection's deposit, and
    its reservation released in full. When the database refuses the deposit's
    charge, the request is not released as if the deposit had paid for it:
    it keeps its own outcome (the abandon fee). A charge that did commit
    before its error (the reservation row says ``charged``) counts as made."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    monkeypatch.setattr(cws, "SETTLE_RETRY_DELAYS", (0.0,))
    real_charge = cws.charge_reservation

    async def failing_charge(billing: Any) -> Any:
        if (
            getattr(billing, "reservation_id", None) == "dep"
            or billing is state.h2_deposit
        ):
            raise RuntimeError("database unavailable")
        return await real_charge(billing)

    for fail, committed in ((False, False), (True, False), (True, True)):
        monkeypatch.setattr(
            cws, "_reservation_status", _const_status("charged" if committed else None)
        )
        state = cws.SessionState()
        state.framing, state.sid, state.h2_ready, state.h2_n = "2", SID, True, 1
        state.h2_deposit = await cws.reserve_deposit("sk-x", SIG)
        state.billing = await cws.reserve(
            "sk-x", "test-model", 16, SIG, session_fee_due=True
        )
        state.engaged = True
        monkeypatch.setattr(
            cws, "charge_reservation", failing_charge if fail else real_charge
        )
        ledger.calls.clear()
        deposit = await cws._h2_end_deposit(state, "client_gone")
        await cws._finalize(state)
        out = state.h2_unsettled
        assert out is not None and out["reason"] == "request_abandoned"
        if fail and not committed:
            assert deposit is None and state.h2_deposit is not None
            assert out["outcome"] == "charged" and out["cost_msats"] == FEES[1]
        else:
            assert deposit is not None and deposit["outcome"] == "charged"
            assert (out["outcome"], out["cost_msats"]) == ("released", 0)


@pytest.mark.parametrize(
    "case",
    [
        # (body released, failed settlement, engaged, reason, cost)
        (True, False, True, "request_received", "reserved"),
        (True, True, True, "settlement_failed", "reserved"),
        (False, False, True, "request_abandoned", "abandon"),
    ],
)
@pytest.mark.parametrize("committed", [True, False])
async def test_an_unsettled_request_whose_charge_committed_before_its_error(
    monkeypatch: pytest.MonkeyPatch, case: tuple[Any, ...], committed: bool
) -> None:
    """Finalizing a request without a receipt charges it (the reservation, or
    the abandon fee); that write commits and then raises. The reservation row
    says ``charged``, the state the write wanted: the request is final after
    all, and its signed outcome is still recorded for the last frame. A write
    that did not commit leaves it open, as before."""
    released, failed_settlement, engaged, reason, cost_kind = case
    _Ledger(monkeypatch, deposit=DEP, fees=FEES)

    async def fails(*_: Any) -> Any:
        raise RuntimeError("failed after the commit")

    async def status(_billing: Any) -> str | None:
        return "charged" if committed else "active"

    async def balance(_billing: Any) -> int | None:
        return 55000

    monkeypatch.setattr(cws, "charge_reservation", fails)
    monkeypatch.setattr(cws, "charge_fee", fails)
    monkeypatch.setattr(cws, "_reservation_status", status)
    monkeypatch.setattr(cws, "_key_balance", balance)
    state = cws.SessionState()
    state.framing, state.sid, state.h2_ready, state.h2_n = "2", SID, True, 1
    state.billing = await cws.reserve(
        "sk-x", "test-model", 16, SIG, session_fee_due=True
    )
    state.engaged, state.body_released = engaged, released
    async with state.lock:
        state.h2_failed = "settlement_failed" if failed_settlement else None
        outcome = await cws._finalize_unsettled(state)
    if not committed:
        assert outcome is None and not state.finalized
        assert state.h2_unsettled is None
        return
    cost = state.billing.reserved_msats if cost_kind == "reserved" else FEES[1]
    assert state.finalized and outcome is not None
    out = state.h2_unsettled
    assert out is not None
    assert (out["outcome"], out["reason"], out["cost_msats"]) == (
        "charged",
        reason,
        cost,
    )
    assert out["balance_msats"] == 55000


async def test_a_failed_settlement_before_the_body_is_released_keeps_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disclosed error head or refusal settles before ``body_released``; when
    that settlement's database write fails, the node's failure keeps nothing
    of the request (not the abandon fee): ``settlement_failed``, cost 0. After
    the release the reservation is charged, as before."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    for released in (False, True):
        state = cws.SessionState()
        state.framing, state.sid, state.h2_ready, state.h2_n = "2", SID, True, 1
        state.billing = await cws.reserve(
            "sk-x", "test-model", 16, SIG, session_fee_due=True
        )
        state.engaged, state.body_released = True, released
        ledger.calls.clear()
        async with state.lock:
            state.h2_failed = "settlement_failed"
            await cws._finalize_unsettled(state)
        out = state.h2_unsettled
        assert out is not None and out["reason"] == "settlement_failed"
        if released:
            assert out["outcome"] == "charged"
            assert out["cost_msats"] == out["reserved_msats"]
        else:
            assert (out["outcome"], out["cost_msats"]) == ("released", 0)
            assert not any(c.startswith("fee:") for c in ledger.calls), ledger.calls


@pytest.mark.parametrize("http", ["1.1", "2"])
@pytest.mark.parametrize("stopping", [False, True])
@pytest.mark.parametrize(
    "attested,released,reason,charged",
    [
        (True, False, "settlement_failed", False),
        (True, True, "settlement_failed", True),
        (False, False, "unattested", False),
        (False, True, "unattested", False),
    ],
)
def test_a_failed_settlement_is_remembered_when_its_fallback_fails_too(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    http: str,
    stopping: bool,
    attested: bool,
    released: bool,
    reason: str,
    charged: bool,
) -> None:
    """The node's database is away for the settlement and for what replaces
    it, and back at the connection's end: the request is finalized there for
    what happened to it, not as one the client left (nor as one the node's
    stop ended)."""
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    monkeypatch.setattr(cws, "SETTLE_RETRY_DELAYS", (0, 0))
    # The settlement's three attempts and the fallback; or only the release.
    failures = 4 if attested else 1

    def away(write: Any) -> Any:
        async def attempt(billing: Any, *a: Any) -> Any:
            nonlocal failures
            if billing.snapshot.release_id != "dep" and failures > 0:
                failures -= 1
                if failures == 0 and stopping:
                    monkeypatch.setattr(cws, "node_stopping", lambda: True)
                raise RuntimeError("the database is away")
            return await write(billing, *a)

        return attempt

    for name in ("settle", "release", "charge_reservation", "charge_fee"):
        monkeypatch.setattr(cws, name, away(getattr(cws, name)))
    frames = [_request_ok(1, http)]
    frames += [_released(1)] if released else []
    frames += [_attest(1, http)] if attested else []
    # A request the provider rejected settles before its body was released.
    frames += [_usage(1, http) if released else _error_usage(400, 1, http)]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(1))
        last = conn.until("error")
        assert conn.closed()
    assert failures == 0
    out = json.loads(last["request_outcome_json"])
    cost = out["reserved_msats"] if charged else 0
    assert (out["reason"], out["cost_msats"]) == (reason, cost)
    assert out["outcome"] == ("charged" if charged else "released")
    money = "charge:rel-1" if charged else "release:rel-1"
    assert [c for c in ledger.calls if ":" in c] == ["release:dep", money]
    assert _deposit(last)[0] == "released"


async def test_a_h11_request_without_a_client_hello_is_evicted_and_released(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Framing "1.1": a request 1 accepted right after ``ready`` with no 2PC
    and no ClientHello does not hold the slot. A newer setup closes the
    connection; the last frame says ``evicted``, ``unused``, the deposit
    charged and the request released, both signed."""
    _secret, pub_hex = node_identity
    ledger = _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    _eviction_limits(monkeypatch)
    loop = asyncio.get_running_loop()
    state = cws.SessionState()
    state.framing, state.sid, state.h2_ready, state.h2_n = "1.1", SID, True, 1
    state.addr_key = "198.51.100.5"
    state.h2_deposit = await cws.reserve_deposit("sk-x", SIG)
    state.h2_deposit_msat = DEP
    others = [
        _unused(f"198.51.100.{10 + i}", 10.0) for i in range(cws.MAX_SESSIONS - 1)
    ]
    await _claim_aged([state, *others])
    state.h2_slot_at = loop.time() - 100.0
    state.billing = await cws.reserve(
        "sk-x", "test-model", 16, SIG, session_fee_due=True
    )
    state.engaged = True
    state.h2_request_ok_at = loop.time() - 20.0
    sidecar = _QueueSidecar([_ready("1.1")], [])
    client = _IdleClient()

    async def evict_soon() -> None:
        await asyncio.sleep(0.1)
        victim = await cws._claim_slot(_holder("203.0.113.9", None, settled=0))
        assert victim is state

    asyncio.ensure_future(evict_soon())
    await cws._run_h2_session(client, sidecar, state, loop.time())  # type: ignore[arg-type]
    last = client.sent[-1]
    assert last["type"] == "closed" and last["reason"] == "evicted" and last["unused"]
    assert _deposit(last) == ("charged", "evicted", DEP)
    out = last["request_outcome"]
    assert (out["outcome"], out["reason"], out["cost_msats"]) == (
        "released",
        "evicted",
        0,
    )
    assert _verify_schnorr(
        last["request_outcome_json"], last["request_outcome_sig"], pub_hex
    )
    assert not any(c.startswith("fee:") for c in ledger.calls), ledger.calls


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_a_request_charged_without_a_settlement_has_a_signed_outcome(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    """The provider had the request in full and no settlement followed: the
    reservation is charged, and the last frame states it, signed: the sid,
    ``n``, the reason, the cost (the announced reservation) and the balance."""
    _secret, pub_hex = node_identity
    _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    frames = [
        _request_ok(1, http),
        _released(1),
        {"type": "error", "reason": "the client did not disclose"},
    ]
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        ok = conn.until("request_ok")
        err = conn.until("error")
    out = err["request_outcome"]
    assert out == json.loads(err["request_outcome_json"])
    assert _verify_schnorr(
        err["request_outcome_json"], err["request_outcome_sig"], pub_hex
    )
    assert (out["outcome"], out["reason"], out["n"], out["http"]) == (
        "charged",
        "request_received",
        1,
        http,
    )
    assert out["cost_msats"] == out["reserved_msats"] == ok["reserved_msats"]
    assert out["sid"] == SID and out["v"] == 1
    assert _deposit(err) == ("released", "request_received", DEP)


def test_an_abandoned_request_after_a_settlement_has_a_signed_outcome(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Request 2, accepted on a connection whose deposit went back with
    request 1, ends before ``body_released``: the abandon fee is kept and
    stated, signed, with no deposit outcome."""
    _secret, pub_hex = node_identity
    _Ledger(monkeypatch, deposit=DEP, fees=FEES)

    def script(n: int) -> list[dict[str, Any]]:
        if n == 1:
            return [f for f in _settled(1, "2") if f["type"] != "closed"]
        return [_request_ok(2, "2"), {"type": "error", "reason": "proof failed"}]

    with _Conn(monkeypatch, script, "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        conn.until("receipt")
        conn.send(_request(2, **_FEE))
        err = conn.until("error")
    out = err["request_outcome"]
    assert _verify_schnorr(
        err["request_outcome_json"], err["request_outcome_sig"], pub_hex
    )
    assert (out["outcome"], out["reason"], out["n"]) == (
        "charged",
        "request_abandoned",
        2,
    )
    assert out["cost_msats"] == FEES[1]
    assert "deposit" not in err


def test_a_refused_request_has_no_outcome(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """A request the sidecar refused is told by ``request_refused``; the
    connection's last frame names no request outcome for it."""
    _Ledger(monkeypatch, deposit=DEP)
    refused = {"type": "request_refused", "n": 1, "status": 400, "reason": "cap"}
    last = {"type": "closed", "reason": "idle"}
    with _Conn(monkeypatch, lambda n: [refused, last], "2") as conn:
        conn.open()
        conn.send(_request())
        assert conn.recv1()["type"] == "request_refused"
        closed = conn.until("closed")
    assert "request_outcome" not in closed


# ---------------------------------------------------------------------------
# bounded setups and the announced reservation
# ---------------------------------------------------------------------------


class _NoKeySession:
    """A database session that knows no key (a first-use Cashu token)."""

    no_autoflush = contextlib.nullcontext()

    async def __aenter__(self) -> "_NoKeySession":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def get(self, *args: Any) -> None:
        return None

    async def commit(self) -> None:
        return None


def test_a_setup_waiting_for_a_busy_wallet_is_refused_in_time(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],
    tmp_path: Any,
) -> None:
    """A first-use Cashu token whose redemption cannot get the wallet lock
    holds its (non-evictable) pending slot only for the lock bound: the setup
    is refused with 503 ``wallet_busy`` and the slot is free again, for the
    same address and for another one."""
    import fcntl
    import os
    from types import SimpleNamespace

    import routstr.auth as auth
    import routstr.core.db as db
    import routstr.wallet as wallet

    bound = 0.6
    lock = tmp_path / ".routstr-operation.lock"
    monkeypatch.setattr(wallet, "_WALLET_OPERATION_LOCK", lock)
    monkeypatch.setattr(conf, "WALLET_LOCK_TIMEOUT_S", bound)
    monkeypatch.setattr(db, "create_session", lambda: _NoKeySession())
    monkeypatch.setattr(
        auth,
        "deserialize_token_from_string",
        lambda token: SimpleNamespace(mint="http://mint:3338", unit="sat"),
    )
    redeemed: list[str] = []

    async def credit_balance(token: str, *args: Any) -> int:
        redeemed.append(token)
        return 0

    monkeypatch.setattr(auth, "credit_balance", credit_balance)
    monkeypatch.setattr(settings, "fixed_pricing", False)

    async def side() -> dict[str, Any]:
        return dict(SIDE_OFFER)

    monkeypatch.setattr(cws, "cached_sidecar_offer", side)
    conf._remember_offer(SIG, conf.OfferTerms({}))
    dials = _ConnectRecorder(monkeypatch)
    _use_sidecar(monkeypatch, 7444)
    monkeypatch.setattr(cws, "MAX_PENDING", 2)
    monkeypatch.setattr(settings, "confidential_max_pending_per_ip", 1)
    addresses = iter(["198.51.100.1"] * 3 + ["198.51.100.2"])
    monkeypatch.setattr(cws, "client_address", lambda ws: next(addresses))

    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        client = TestClient(_app())
        with _connect(client) as first:
            started = time.monotonic()
            first.send_text(json.dumps(_setup(auth="cashuAfirst")))
            time.sleep(0.2)
            # The first setup is being reserved: its slot cannot be evicted.
            with _connect(client) as second:
                err = json.loads(second.receive_text())
                assert err["status"] == 429 and "pending" in err["reason"]
            err = json.loads(first.receive_text())
            waited = time.monotonic() - started
        assert err["status"] == 503
        assert err["detail"]["error"]["type"] == "wallet_busy"
        assert bound <= waited < bound + 3.0
        assert cws._pending == {} and cws._pending_by_addr == {}
        # The slot is free again, for the same address and for another.
        for token in ("cashuAsame", "cashuAother"):
            with _connect(client) as ws:
                ws.send_text(json.dumps(_setup(auth=token)))
                err = json.loads(ws.receive_text())
            assert err["status"] == 503, err
            assert err["detail"]["error"]["type"] == "wallet_busy"
            assert cws._pending == {}
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert redeemed == [] and dials.urls == []
    assert cws._active_sessions == 0


def test_a_hanging_sidecar_offer_refuses_the_setup_in_time(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    ledger = _Ledger(monkeypatch, deposit=DEP)

    async def hang() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {}

    monkeypatch.setattr(cws, "cached_sidecar_offer", hang)
    monkeypatch.setattr(cws, "SIDECAR_OFFER_WAIT_S", 0.2)
    with _connect(TestClient(_app())) as ws:
        ws.send_text(json.dumps(_setup()))
        err = json.loads(ws.receive_text())
    assert err["status"] == 503 and "sidecar" in err["reason"]
    assert ledger.calls == [] and cws._pending == {}


def test_a_slot_claim_that_does_not_end_releases_the_deposit(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """Abandoning the slot claim is a refusal after the deposit: released in
    full (``not_started``), nothing dialed, no pending entry and no slot."""
    ledger = _Ledger(monkeypatch, deposit=DEP)
    dials = _ConnectRecorder(monkeypatch)
    _use_sidecar(monkeypatch, 7444)

    async def stuck(state: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(cws, "_claim_slot", stuck)
    monkeypatch.setattr(cws, "SLOT_WAIT_S", 0.2)
    with _connect(TestClient(_app())) as ws:
        ws.send_text(json.dumps(_setup()))
        err = json.loads(ws.receive_text())
    assert err["status"] == 503
    assert _deposit(err) == ("released", "not_started", DEP)
    assert ledger.calls == ["check", "deposit", "release:dep"]
    assert dials.urls == [] and cws._pending == {} and cws._active_sessions == 0


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_request_ok_announces_the_reservation_the_receipt_repeats(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    _Ledger(monkeypatch, deposit=DEP, fees=FEES)
    with _Conn(monkeypatch, lambda n: _settled(n, http), http) as conn:
        conn.open()
        conn.send(_request(**_FEE))
        ok = conn.until("request_ok")
        receipt = conn.until("receipt")["receipt"]
    assert ok["n"] == 1 and ok["suffix"] == "}"
    assert ok["reserved_msats"] == 9000 == receipt["reserved_msats"]


@pytest.mark.parametrize("http", ["1.1", "2"])
def test_request_ok_of_an_image_request_announces_its_reservation(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str], http: str
) -> None:
    _Ledger(monkeypatch, deposit=DEP, fees=FEES, images=True)
    frames = _settled(1, http, _flat_usage(1, http, 2))
    with _Conn(monkeypatch, lambda n: frames, http) as conn:
        conn.open()
        conn.send(_image_request(count=2, **_FEE))
        ok = conn.until("request_ok")
        receipt = conn.until("receipt")["receipt"]
    reserved = 2 * IMAGE_PRICE + max(FEES)
    assert ok["reserved_msats"] == reserved == receipt["reserved_msats"]


def test_each_request_ok_announces_its_own_reservation(
    monkeypatch: pytest.MonkeyPatch, node_identity: tuple[str, str]
) -> None:
    """On a framing-"2" connection the announced value is the reservation of
    the request the ``request_ok`` names (the session fee is reserved only
    while it is due)."""
    _Ledger(monkeypatch, deposit=DEP, fees=FEES, images=True)
    answers = {1: _settled(1, "2"), 2: _settled(2, "2", _flat_usage(2, "2", 3))}
    with _Conn(monkeypatch, lambda n: answers[n], "2") as conn:
        conn.open()
        conn.send(_request(**_FEE))
        first = conn.until("request_ok")
        r1 = conn.until("receipt")["receipt"]
        conn.send(_image_request(2, count=3, **_FEE))
        second = conn.until("request_ok")
        r2 = conn.until("receipt")["receipt"]
    assert (first["n"], second["n"]) == (1, 2)
    assert first["reserved_msats"] == r1["reserved_msats"]
    assert second["reserved_msats"] == r2["reserved_msats"] == 3 * IMAGE_PRICE + 5000


async def test_a_busy_wallet_is_a_retryable_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The credential check and the deposit pass the wallet-lock bound and
    turn its expiry into 503 ``wallet_busy``; the deposit's own 402 stays
    marked as the deposit's."""
    from fastapi import HTTPException

    import routstr.auth as auth
    import routstr.core.db as db
    from routstr.wallet import WalletBusyError

    bounds: list[Any] = []

    async def busy(bearer: str, session: Any, **kw: Any) -> Any:
        bounds.append(kw.get("wallet_lock_timeout_s"))
        raise WalletBusyError(kw["wallet_lock_timeout_s"])

    monkeypatch.setattr(db, "create_session", lambda: _Session())
    monkeypatch.setattr(auth, "validate_bearer_key", busy)
    monkeypatch.setattr(settings, "fixed_pricing", False)
    conf._remember_offer(SIG, conf.OfferTerms({}, connection_deposit_msat=700))
    for call in (conf.check_credential, conf.reserve_deposit):
        with pytest.raises(conf.BillingError) as refused:
            await call("cashuAtoken", SIG)
        assert refused.value.status == 503
        assert refused.value.detail["error"]["type"] == "wallet_busy"
        assert refused.value.credential is True
    assert bounds == [conf.WALLET_LOCK_TIMEOUT_S] * 2

    async def short(bearer: str, session: Any, **kw: Any) -> Any:
        raise HTTPException(
            status_code=402, detail={"error": {"code": "insufficient_balance"}}
        )

    monkeypatch.setattr(auth, "validate_bearer_key", short)
    with pytest.raises(conf.BillingError) as unfunded:
        await cws.reserve_deposit("sk-x", SIG)
    assert unfunded.value.detail["error"]["type"] == "connection_deposit_unfunded"
