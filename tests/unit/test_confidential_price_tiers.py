"""The rates of long prompts in the signed offer (``tiers``, PROTOCOL-V3.md
§12.1, §12.10). ``price-tier-vectors.json`` is the byte-identical copy of the
cases every client runs."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import routstr.confidential as conf
import routstr.confidential_ws as cws
from routstr.core.settings import settings
from routstr.payment.pricing_tiers import PricingTier

from .test_confidential import (
    _ctx_model,
    _fresh_module_state,  # noqa: F401
    _sidecar_v3,
    billing_db,  # noqa: F401
    node_identity,  # noqa: F401
)

VECTORS = json.loads(
    (
        Path(__file__).parents[1] / "fixtures/confidential/price-tier-vectors.json"
    ).read_text()
)
ONE = VECTORS["entries"]["one"]


def _by_name(cases: list[dict[str, Any]]) -> pytest.MarkDecorator:
    return pytest.mark.parametrize("case", cases, ids=[c["name"] for c in cases])


@_by_name(VECTORS["usage"])
def test_usage_vectors(case: dict[str, Any]) -> None:
    entry = VECTORS["entries"][case["entry"]]
    usage = case["usage"]
    assert conf.frozen_cost_msats(entry, usage, 10**12) == case["cost_msats"]
    # The receipt names the rates that were billed.
    billing: Any = SimpleNamespace(rates=entry)
    rates = conf.billed_rates(billing, {"usage": usage})
    assert rates.get("above") == case["tier_above"]
    assert "tiers" not in rates
    flat = {k: rates[k] for k in conf.RATE_KEYS}
    assert conf.frozen_cost_msats(flat, usage, 10**12) == case["cost_msats"]


@_by_name(VECTORS["reservation"])
def test_reservation_vectors(case: dict[str, Any]) -> None:
    entry = VECTORS["entries"][case["entry"]]
    completion = case["max_tokens"] + case["margin"]
    got = conf.reservation_usage_msats(entry, case["context_length"], completion)
    assert got == case["usage_msats"]


@_by_name(VECTORS["valid"])
def test_valid_vectors(case: dict[str, Any]) -> None:
    assert conf.price_tiers_problem(case["entry"], case["context_length"]) is None


@_by_name(VECTORS["invalid"])
def test_invalid_vectors(case: dict[str, Any]) -> None:
    assert conf.price_tiers_problem(case["entry"], case["context_length"])


def _tier(up_to: int | None, prompt: float, completion: float) -> PricingTier:
    return PricingTier(up_to_tokens=up_to, prompt=prompt, completion=completion)


def _row(*tiers: PricingTier, context: int | None = 1_000_000) -> Any:
    """A served row; its base rates are the first tier's (sats per token)."""
    model = _ctx_model()
    model.context_length = context
    model.top_provider = None
    model.sats_pricing_tiers = list(tiers) or None
    if tiers:
        model.sats_pricing.prompt = tiers[0].prompt
        model.sats_pricing.completion = tiers[0].completion
    return model


def _offered(monkeypatch: pytest.MonkeyPatch, row: Any, listed: Any = None) -> None:
    upstream = SimpleNamespace(
        provider_fee=1.0, get_cached_model_by_id=lambda key: listed
    )
    cand = conf.Candidate(model=row, upstream=upstream)  # type: ignore[arg-type]
    monkeypatch.setattr(conf, "offered_models", lambda side: {"ctx-model": cand})
    monkeypatch.setattr(conf, "cached_sidecar_offer", _sidecar_v3)
    monkeypatch.setattr(settings, "fixed_pricing", False)


def _rates(in_rate: float, out: float) -> dict[str, Any]:
    """An entry of a row without cache rates, msat per 1000 tokens."""
    return {
        "in": pytest.approx(in_rate),
        "cached_in": pytest.approx(in_rate),
        "cache_write": pytest.approx(in_rate),
        "out": pytest.approx(out),
    }


async def _entry(sig_payload: str) -> Any:
    return json.loads(sig_payload)["price_list"].get("ctx-model")


async def test_the_offer_signs_the_served_rows_tiers(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
) -> None:
    _offered(monkeypatch, _row(_tier(200_000, 0.001, 0.004), _tier(None, 0.002, 0.006)))
    offer = await conf.build_offer()
    assert await _entry(offer["sig_payload"]) == {
        **_rates(1000, 4000),
        "tiers": [{"above": 200_000, **_rates(2000, 6000)}],
    }


async def test_the_surcharge_covers_the_tiers(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
) -> None:
    monkeypatch.setattr(settings, "confidential_rate_surcharge_pct", 20.0)
    _offered(monkeypatch, _row(_tier(200_000, 0.001, 0.004), _tier(None, 0.002, 0.006)))
    offer = await conf.build_offer()
    assert await _entry(offer["sig_payload"]) == {
        **_rates(1200, 4800),
        "tiers": [{"above": 200_000, **_rates(2400, 7200)}],
    }


@pytest.mark.parametrize("basis", ["served", "list"])
async def test_the_list_basis_joins_the_catalogues_tiers(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
    basis: str,
) -> None:
    """An override row is priced below the provider's list, with a step of its
    own: with the list basis the entry has the steps of both, each at the
    dearer of the two prices there."""
    monkeypatch.setattr(settings, "confidential_price_basis", basis)
    served = _row(_tier(100_000, 0.001, 0.009), _tier(None, 0.0015, 0.009))
    listed = _row(_tier(200_000, 0.0012, 0.004), _tier(None, 0.003, 0.012))
    _offered(monkeypatch, served, listed)
    entry = await _entry((await conf.build_offer())["sig_payload"])
    if basis == "served":
        assert entry == {
            **_rates(1000, 9000),
            "tiers": [{"above": 100_000, **_rates(1500, 9000)}],
        }
    else:
        assert entry == {
            **_rates(1200, 9000),
            "tiers": [
                {"above": 100_000, **_rates(1500, 9000)},
                {"above": 200_000, **_rates(3000, 12000)},
            ],
        }


async def test_steps_that_change_nothing_or_cannot_be_reached_are_left_out(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
) -> None:
    row = _row(
        _tier(10_000, 0.001, 0.004),  # the same price again: no step
        _tier(200_000, 0.001, 0.004),
        _tier(400_000, 0.002, 0.004),  # no prompt gets past it
        _tier(None, 0.003, 0.004),
        context=400_000,
    )
    _offered(monkeypatch, row)
    entry = await _entry((await conf.build_offer())["sig_payload"])
    assert [t["above"] for t in entry["tiers"]] == [200_000]
    row.context_length = 200_000
    entry = await _entry((await conf.build_offer())["sig_payload"])
    assert entry is not None and "tiers" not in entry


@pytest.mark.parametrize(
    "row,why",
    [
        (_row(_tier(31_999, 0.001, 0.004), _tier(None, 0.002, 0.004)), "below 32000"),
        (
            _row(_tier(64_000, 0.001, 0.004), _tier(None, 0.002, 0.004), context=None),
            "context length",
        ),
        (
            _row(
                *(_tier(40_000 + i, 0.001 * (i + 1), 0.004) for i in range(5)),
                _tier(None, 0.1, 0.1),
            ),
            "1 to 4",
        ),
        (
            _row(_tier(64_000, 0.001, 0.004), _tier(None, float("nan"), 0.004)),
            "usable",
        ),
    ],
)
async def test_a_model_whose_tiers_break_a_rule_is_not_offered(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
    row: Any,
    why: str,
) -> None:
    logged: list[str] = []
    monkeypatch.setattr(conf, "_WARNED", set())
    monkeypatch.setattr(
        conf.logger,
        "warning",
        lambda msg, *a, **k: logged.append(msg % a if a else msg),
    )
    _offered(monkeypatch, row)
    assert await _entry((await conf.build_offer())["sig_payload"]) is None
    assert any("left out of the offer" in m and why in m for m in logged), logged


async def test_a_request_is_reserved_and_billed_by_the_offer_it_named(
    monkeypatch: pytest.MonkeyPatch,
    billing_db: Any,  # noqa: F811
) -> None:
    """The tiers are frozen with the offer: neither a later offer without them
    nor the live catalogue moves the reservation or the charge."""
    sig = "ab" * 64
    conf._remember_offer(
        sig,
        conf.OfferTerms(
            {"ctx-model": ONE},
            context_lengths={"ctx-model": 1_000_000},
            reserve_margin_tokens=16,
        ),
    )
    plain = {k: v for k, v in ONE.items() if k != "tiers"}
    conf._remember_offer(
        "cd" * 64,
        conf.OfferTerms({"ctx-model": plain}, context_lengths={"ctx-model": 1_000_000}),
    )
    before = (await billing_db.key()).balance
    billing = await conf.reserve("hk", "ctx-model", 4096, sig)
    assert billing.reserved_msats == 1_899_672
    usage = {"usage": {"prompt_tokens": 256_001, "completion_tokens": 10}}
    settled = await conf.settle(billing, usage)
    assert settled["cost_msats"] == 384_062
    key = await billing_db.key()
    assert (before - key.balance, key.reserved_balance) == (384_062, 0)
    # The same usage on the offer without tiers.
    billing = await conf.reserve("hk", "ctx-model", 4096, "cd" * 64)
    assert (await conf.settle(billing, usage))["cost_msats"] == 128_021


async def test_the_receipt_names_the_billed_rates(
    monkeypatch: pytest.MonkeyPatch,
    node_identity: tuple[str, str],  # noqa: F811
) -> None:
    from .test_confidential import (
        _attest,
        _Ledger,
        _released,
        _request_ok,
        _run_request,
        _usage,
    )

    for prompt, above in ((256_000, None), (256_001, 256_000)):
        _Ledger(monkeypatch)
        real = cws.reserve

        async def reserve(*a: Any, _real: Any = real, **k: Any) -> Any:
            billing = await _real(*a, **k)
            billing.rates = ONE
            return billing

        monkeypatch.setattr(cws, "reserve", reserve)
        event = _usage(
            usage={"usage": {"prompt_tokens": prompt, "completion_tokens": 1}}
        )
        _, frames = _run_request(
            monkeypatch, [_request_ok(), _released(), _attest(), event], 4
        )
        receipt = json.loads(
            next(f["receipt_json"] for f in frames if f.get("type") == "receipt")
        )
        rates = receipt["rates"]
        want = ONE if above is None else ONE["tiers"][0]
        assert rates == {k: v for k, v in want.items() if k != "tiers"}
