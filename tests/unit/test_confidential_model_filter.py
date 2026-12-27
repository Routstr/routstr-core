"""Which models a confidential node offers for chat: only text output, and
the operator's ``chat_model_filter`` from the sidecar offer
(``exclude_if_supports``, ``exclude_if_priced``).

The request body is opaque to the node, which bills the provider-reported
prompt and completion tokens at the model's token rates. A model that can
also produce images or audio, accepts a cost-raising parameter the chat
suffix cannot pin off, or has a priced component the node does not bill
(tiered prompt prices, per-search fees) could be made to cost the node more
than it charges, so it is not offered.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import routstr.confidential as conf
from routstr.algorithm import create_model_mappings
from routstr.core.db import ModelRow
from routstr.payment.models import Model
from routstr.upstream.base import BaseUpstreamProvider

HOST = "openrouter.ai"


class _Up:
    def __init__(self, base_url: str = "https://openrouter.ai/api/v1") -> None:
        self.base_url = base_url
        self.provider_type = "openrouter"
        self.provider_fee = 1.0


def _raw(
    mid: str,
    out: list[str] | None = None,
    params: list[str] | None = None,
    pricing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """An OpenRouter catalogue row (the fields ``Model`` reads)."""
    row: dict[str, Any] = {
        "id": mid,
        "name": mid,
        "created": 1,
        "description": "",
        "context_length": 1000,
        "architecture": {
            "modality": "text->text",
            "input_modalities": ["text"],
            "output_modalities": out or ["text"],
            "tokenizer": "x",
            "instruct_type": None,
        },
        "pricing": pricing or {"prompt": "0.000001", "completion": "0.000002"},
    }
    if params is not None:
        row["supported_parameters"] = params
    return row


def _offered(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    side_extra: dict[str, Any] | None = None,
) -> set[str]:
    import routstr.proxy as proxy

    models = [Model(**r) for r in rows]
    by_id = {m.id: m for m in models}
    up = _Up()
    monkeypatch.setattr(proxy, "get_unique_models", lambda: models)
    monkeypatch.setattr(proxy, "get_candidates", lambda mid: [(by_id[mid], up)])
    side = {"upstream_host": HOST, **(side_extra or {})}
    return set(conf.offered_models(side))


def test_only_text_output_models_are_offered_for_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model with image, audio or video output is not offered: a client
    could ask for it in the private part (``modalities``) and the provider
    would bill those tokens above the text rate the node charges."""
    rows = [
        _raw("text"),
        _raw("image-and-text", ["image", "text"]),
        _raw("text-and-image", ["text", "image"]),
        _raw("text-and-audio", ["text", "audio"]),
        _raw("text-and-video", ["text", "video"]),
        _raw("image", ["image"]),
    ]
    assert _offered(monkeypatch, rows) == {"text"}


def test_the_providers_own_row_must_be_text_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listed model and the provider row the sidecar host bills by can
    differ; both must produce text only."""
    import routstr.proxy as proxy

    listed = Model(**_raw("m"))
    provider_row = Model(**_raw("m", ["image", "text"]))
    monkeypatch.setattr(proxy, "get_unique_models", lambda: [listed])
    monkeypatch.setattr(proxy, "get_candidates", lambda mid: [(provider_row, _Up())])
    assert conf.offered_models({"upstream_host": HOST}) == {}


def test_exclude_if_supports(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model whose catalogue lists a parameter named in
    ``exclude_if_supports`` is not offered; without the filter it is. A model
    whose catalogue lists no parameters is not offered under the filter
    (fail closed)."""
    rows = [
        _raw("plain", params=["max_tokens", "tools"]),
        _raw("search", params=["max_tokens", "web_search_options"]),
        _raw("unlisted"),
    ]
    assert _offered(monkeypatch, rows) == {"plain", "search", "unlisted"}
    flt = {"chat_model_filter": {"exclude_if_supports": ["web_search_options"]}}
    assert _offered(monkeypatch, rows, flt) == {"plain"}
    assert (
        conf.filtered_out(Model(**rows[1]), {"web_search_options"}, set())
        == "supports web_search_options"
    )
    assert (
        conf.filtered_out(Model(**rows[2]), {"web_search_options"}, set())
        == "supported_parameters unknown"
    )


def test_exclude_if_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    """``exclude_if_priced`` names pricing components: a ``Pricing`` rate
    above zero (``web_search``, ``request``) or a member only the catalogue
    has (``overrides`` tiers, ``audio``, ``input_cache_write_1h``)."""
    base = {"prompt": "0.000001", "completion": "0.000002"}
    rows = [
        _raw("plain", pricing=dict(base, input_cache_read="0.0000001")),
        _raw("zero-search", pricing=dict(base, web_search="0")),
        _raw("search-fee", pricing=dict(base, web_search="0.01")),
        _raw(
            "tiered",
            pricing=dict(
                base, overrides=[{"min_prompt_tokens": 100000, "prompt": "0.000005"}]
            ),
        ),
        _raw("no-tiers", pricing=dict(base, overrides=[])),
        _raw("cache-1h", pricing=dict(base, input_cache_write_1h="0.000002")),
    ]
    assert len(_offered(monkeypatch, rows)) == 6
    flt = {
        "chat_model_filter": {
            "exclude_if_priced": ["web_search", "overrides", "input_cache_write_1h"]
        }
    }
    assert _offered(monkeypatch, rows, flt) == {"plain", "zero-search", "no-tiers"}
    tiered = Model(**rows[3])
    assert tiered.extra_pricing_keys == ["overrides"]
    assert conf.filtered_out(tiered, set(), {"overrides"}) == "priced overrides"


def test_catalogue_fields_survive_a_snapshot_and_stay_absent_otherwise() -> None:
    """The two catalogue fields round-trip through ``Model.dict()`` (the
    model snapshot) and are left out of it when the catalogue has none, so a
    provider without them (Venice) serialises as before."""
    row = _raw(
        "m",
        params=["tools", "web_search_options"],
        pricing={
            "prompt": "0.000001",
            "completion": "0.000002",
            "audio": "0.000003",
            "overrides": [{"min_prompt_tokens": 5, "prompt": "0.1"}],
        },
    )
    m = Model(**row)
    assert m.supported_parameters == ["tools", "web_search_options"]
    assert m.extra_pricing_keys == ["audio", "overrides"]
    d = m.dict()
    assert d["supported_parameters"] == ["tools", "web_search_options"]
    again = Model(**d)
    assert again.extra_pricing_keys == ["audio", "overrides"]
    assert again.supported_parameters == m.supported_parameters
    plain = Model(**_raw("p")).dict()
    assert "supported_parameters" not in plain and "extra_pricing_keys" not in plain


def test_the_public_model_list_leaves_out_the_catalogue_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/v1/models`` lists neither field for a catalogue row that carries
    both, while the filter still reads them and excludes the model."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routstr.proxy as proxy
    from routstr.core.db import get_session
    from routstr.payment.models import models_router

    row = _raw(
        "m",
        params=["tools", "web_search_options"],
        pricing={"prompt": "0.000001", "completion": "0.000002", "audio": "0.1"},
    )
    model = Model(**row)
    monkeypatch.setattr(proxy, "_unique_models", {"m": model})
    app = FastAPI()
    app.include_router(models_router)
    app.dependency_overrides[get_session] = lambda: None
    listed = TestClient(app).get("/v1/models").json()["data"]
    assert [r["id"] for r in listed] == ["m"]
    assert "supported_parameters" not in listed[0]
    assert "extra_pricing_keys" not in listed[0]
    flt = {
        "chat_model_filter": {
            "exclude_if_supports": ["web_search_options"],
            "exclude_if_priced": ["audio"],
        }
    }
    assert _offered(monkeypatch, [row], flt) == set()
    assert model.dict()["supported_parameters"] == ["tools", "web_search_options"]


def test_a_price_override_keeps_what_the_filter_reads() -> None:
    """A stored row replaces the price the node charges. What the provider
    bills beside the tokens, and which parameters the model accepts, still come
    from the discovered model, or the filter would judge empty fields."""
    from routstr.payment.models import carry_discovered_billing

    found = Model(
        **_raw(
            "m",
            params=["tools"],
            pricing={
                "prompt": "0.000001",
                "completion": "0.000002",
                "audio": "0.1",
                "web_search": "0.01",
            },
        )
    )
    row = Model(**_raw("m", pricing={"prompt": "0.000003", "completion": "0.000004"}))
    assert conf.filtered_out(row, {"web_search_options"}, set()) is not None
    assert conf.filtered_out(row, set(), {"audio"}) is None
    carry_discovered_billing(row, found)
    assert row.pricing.prompt == 0.000003
    assert conf.filtered_out(row, {"web_search_options"}, set()) is None
    assert conf.filtered_out(row, {"tools"}, set()) == "supports tools"
    assert conf.filtered_out(row, set(), {"audio"}) == "priced audio"
    assert conf.filtered_out(row, set(), {"web_search"}) == "priced web_search"


def test_the_served_model_map_keeps_what_the_filter_reads() -> None:
    """The same through the map the node serves its models from."""
    raw = _raw(
        "m",
        params=["tools"],
        pricing={"prompt": "0.000001", "completion": "0.000002", "audio": "0.1"},
    )
    row = ModelRow(
        id="m",
        name="m",
        description="",
        created=1,
        context_length=8192,
        architecture=json.dumps(raw["architecture"]),
        pricing=json.dumps({"prompt": 3e-6, "completion": 4e-6}),
        enabled=True,
        upstream_provider_id=1,
    )
    upstream = MagicMock(
        spec=BaseUpstreamProvider,
        db_id=1,
        provider_type="generic",
        base_url="https://example.invalid",
        upstream_name="example",
        provider_fee=1.0,
        get_cached_models=MagicMock(return_value=[Model(**raw)]),
    )
    with patch("routstr.payment.models.sats_usd_price", return_value=0.001):
        served, _, _ = create_model_mappings([upstream], {("m", 1): (row, 1.0)}, set())
    assert served["m"].pricing.prompt == pytest.approx(3e-6)
    assert served["m"].supported_parameters == ["tools"]
    assert conf.filtered_out(served["m"], set(), {"audio"}) == "priced audio"


@pytest.mark.parametrize(
    "block",
    [
        "web_search_options",
        ["web_search_options"],
        {"exclude_if_support": ["x"]},
        {"exclude_if_supports": "web_search_options"},
        {"exclude_if_supports": [1]},
        {"exclude_if_priced": ["bad key"]},
    ],
)
def test_a_malformed_filter_refuses_the_offer(block: Any) -> None:
    """A typo must not silently offer every model."""
    side = {"head_template": "", "chat_model_filter": block}
    with pytest.raises(conf.OfferRefused):
        conf.chat_model_filter(side)
    with pytest.raises(conf.OfferRefused):
        conf.validate_sidecar_offer(side)


def test_no_filter_block_filters_nothing() -> None:
    assert conf.chat_model_filter({}) == (set(), set())
    assert conf.chat_model_filter({"chat_model_filter": {}}) == (set(), set())
    assert conf.filtered_out(SimpleNamespace(), set(), set()) is None


def test_a_model_with_priced_variants_is_not_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model with a usage multiplier (fast mode, US-only inference) costs
    more for a variant the private body may select; the offer signs one rate
    per model, so it is not offered. Multipliers of 1 change nothing."""
    rows = [_raw("plain"), _raw("fast"), _raw("neutral")]
    rows[1]["usage_multipliers"] = {"speed": {"fast": 6.0}}
    rows[2]["usage_multipliers"] = {"inference_geo": {"global": 1.0}}
    assert _offered(monkeypatch, rows) == {"plain", "neutral"}


def test_usage_with_a_priced_variant_is_charged_at_the_frozen_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settlement bills the frozen rates whatever variant the usage reports
    (the client accepted those) and logs the variant for the operator."""
    logged: list[str] = []
    monkeypatch.setattr(
        conf.logger, "warning", lambda msg, *a, **kw: logged.append(msg)
    )
    billing = SimpleNamespace(model_id="m")
    conf._warn_priced_variant(billing, {"speed": "standard"})  # type: ignore[arg-type]
    assert logged == []
    conf._warn_priced_variant(billing, {"speed": "fast"})  # type: ignore[arg-type]
    assert len(logged) == 1 and "priced variant" in logged[0]
    rates = {"in": 1000.0, "cached_in": 1000.0, "out": 2000.0}
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "speed": "fast"}
    assert conf.frozen_cost_msats(rates, usage, 10**9) == 20
