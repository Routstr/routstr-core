"""Unit tests for FireworksUpstreamProvider discovery and model name forwarding."""

import json
import os
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx

os.environ.setdefault("UPSTREAM_BASE_URL", "http://test")
os.environ.setdefault("UPSTREAM_API_KEY", "test")

import litellm  # noqa: E402

from routstr.algorithm import create_model_mappings  # noqa: E402
from routstr.core.db import ModelRow  # noqa: E402
from routstr.payment.cost_calculation import CostData, calculate_cost  # noqa: E402
from routstr.payment.models import Model  # noqa: E402
from routstr.upstream.fireworks import FireworksUpstreamProvider  # noqa: E402


def _or_model(
    model_id: str,
    *,
    canonical_slug: str | None = None,
    prompt: float = 1e-7,
    completion: float = 5e-7,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": model_id,
        "name": model_id,
        "created": 0,
        "description": "",
        "context_length": 131072,
        "architecture": {
            "modality": "text",
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "tokenizer": "Other",
            "instruct_type": None,
        },
        "pricing": {
            "prompt": prompt,
            "completion": completion,
            "request": 0,
            "image": 0,
            "web_search": 0,
            "internal_reasoning": 0,
        },
    }
    if canonical_slug is not None:
        data["canonical_slug"] = canonical_slug
    return data


def _sent_model(body: bytes | None) -> str:
    assert body is not None
    return json.loads(body)["model"]


# ---------------------------------------------------------------------------
# transform_model_name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_id", "expected"),
    [
        (
            "accounts/fireworks/models/deepseek-v4-pro-0813",
            "accounts/fireworks/models/deepseek-v4-pro-0813",
        ),
        (
            "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast",
            "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast",
        ),
        (
            "fireworks/accounts/fireworks/models/glm-5",
            "accounts/fireworks/models/glm-5",
        ),
        (
            "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast",
            "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast",
        ),
        (
            "accounts/custom-org/deployedModels/my-model",
            "accounts/custom-org/deployedModels/my-model",
        ),
        (
            "fireworks/accounts/custom-org/deployedModels/my-model",
            "accounts/custom-org/deployedModels/my-model",
        ),
        (
            "Fireworks/accounts/fireworks/models/glm-5",
            "accounts/fireworks/models/glm-5",
        ),
        ("fireworks/glm-5", "glm-5"),
        ("glm-5", "glm-5"),
        ("unknown/model", "unknown/model"),
        # A bare prefix has no model after it; never forward an empty name.
        ("fireworks/", "fireworks/"),
        ("fireworks", "fireworks"),
    ],
)
def test_transform_model_name_preserves_fireworks_paths(
    raw_id: str, expected: str
) -> None:
    provider = FireworksUpstreamProvider(api_key="fw-test")
    assert provider.transform_model_name(raw_id) == expected


def test_transform_model_name_uses_discovered_native_map() -> None:
    provider = FireworksUpstreamProvider(api_key="fw-test")
    provider._native_model_names = {
        "z-ai/glm-5": "accounts/fireworks/models/glm-5",
        "deepseek/deepseek-v4p1-flash-1017-ultrafast": (
            "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast"
        ),
    }

    assert provider.transform_model_name("z-ai/glm-5") == (
        "accounts/fireworks/models/glm-5"
    )
    assert provider.transform_model_name("fireworks/z-ai/glm-5") == (
        "accounts/fireworks/models/glm-5"
    )
    assert (
        provider.transform_model_name("deepseek/deepseek-v4p1-flash-1017-ultrafast")
        == "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast"
    )
    assert provider.transform_model_name("accounts/fireworks/models/glm-5") == (
        "accounts/fireworks/models/glm-5"
    )


@pytest.mark.asyncio
@respx.mock
async def test_fetch_models_maps_fireworks_prefixed_openrouter_id_to_native_id() -> (
    None
):
    """OpenRouter lists Fireworks' own models as fireworks/<slug> (e.g. ember-1)."""
    respx.get("https://api.fireworks.ai/inference/v1/models").mock(
        return_value=httpx.Response(
            200, json={"data": [{"id": "accounts/fireworks/models/ember-1"}]}
        )
    )
    provider = FireworksUpstreamProvider(api_key="fw-test")

    with patch.object(
        provider,
        "_fetch_openrouter_models",
        AsyncMock(return_value=[_or_model("fireworks/ember-1")]),
    ):
        models = await provider.fetch_models()

    assert [m.id for m in models] == ["fireworks/ember-1"]
    body = json.dumps({"model": "fireworks/ember-1", "messages": []}).encode()
    assert _sent_model(provider.prepare_request_body(body, models[0])) == (
        "accounts/fireworks/models/ember-1"
    )


def test_transform_model_name_maps_discovered_ids_case_insensitively() -> None:
    provider = FireworksUpstreamProvider(api_key="fw-test")
    provider._restore_catalog_state(
        [
            Model(
                **_or_model("Z-AI/GLM-5"), alias_ids=["accounts/fireworks/models/glm-5"]
            )
        ]
    )

    for model_id in ["Z-AI/GLM-5", "z-ai/glm-5", "FIREWORKS/z-ai/glm-5"]:
        assert provider.transform_model_name(model_id) == (
            "accounts/fireworks/models/glm-5"
        )


# ---------------------------------------------------------------------------
# _match_model
# ---------------------------------------------------------------------------


def test_match_model_matches_models_and_routers_by_trailing_slug() -> None:
    provider = FireworksUpstreamProvider(api_key="fw-test")
    or_models = [
        _or_model("z-ai/glm-5"),
        _or_model("deepseek/deepseek-v4p1-flash-1017-ultrafast"),
        _or_model(
            "deepseek/deepseek-chat",
            canonical_slug="deepseek/deepseek-v3p1",
        ),
        {**_or_model("meta-llama/llama-3.3-70b-instruct"), "canonical_slug": None},
    ]

    assert (
        provider._match_model("accounts/fireworks/models/glm-5", or_models)
        == or_models[0]
    )
    assert (
        provider._match_model("accounts/fireworks/models/GLM-5", or_models)
        == or_models[0]
    )
    assert (
        provider._match_model(
            "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast",
            or_models,
        )
        == or_models[1]
    )
    assert (
        provider._match_model("accounts/fireworks/models/deepseek-v3p1", or_models)
        == or_models[2]
    )
    assert (
        provider._match_model("accounts/fireworks/models/nonexistent", or_models)
        is None
    )
    assert provider._match_model("accounts/fireworks/models/", or_models) is None


# ---------------------------------------------------------------------------
# fetch_models & _restore_catalog_state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_fetch_models_discovers_models_and_routers_and_stores_native_ids() -> (
    None
):
    respx.get("https://api.fireworks.ai/inference/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "accounts/fireworks/models/glm-5"},
                    {
                        "id": (
                            "accounts/fireworks/routers/"
                            "deepseek-v4p1-flash-1017-ultrafast"
                        )
                    },
                    {"id": "accounts/fireworks/models/unlisted-internal"},
                ],
            },
        )
    )
    or_catalog = [
        _or_model("z-ai/glm-5"),
        _or_model("deepseek/deepseek-v4p1-flash-1017-ultrafast"),
    ]
    provider = FireworksUpstreamProvider(api_key="fw-test")

    with patch.object(
        provider, "_fetch_openrouter_models", AsyncMock(return_value=or_catalog)
    ):
        models = await provider.fetch_models()

    assert [m.id for m in models] == [
        "z-ai/glm-5",
        "deepseek/deepseek-v4p1-flash-1017-ultrafast",
    ]
    assert models[0].forwarded_model_id is None
    assert models[0].alias_ids == ["accounts/fireworks/models/glm-5", "fireworks/glm-5"]
    assert models[1].forwarded_model_id is None
    assert models[1].alias_ids == [
        "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast",
        "fireworks/deepseek-v4p1-flash-1017-ultrafast",
    ]
    assert provider.transform_model_name("z-ai/glm-5") == (
        "accounts/fireworks/models/glm-5"
    )
    assert (
        provider.transform_model_name("deepseek/deepseek-v4p1-flash-1017-ultrafast")
        == "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast"
    )


@pytest.mark.asyncio
@respx.mock
async def test_fetch_models_prefers_models_over_routers_on_slug_collision() -> None:
    respx.get("https://api.fireworks.ai/inference/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"id": "accounts/fireworks/routers/glm-5"},
                    {"id": "accounts/fireworks/models/glm-5"},
                ]
            },
        )
    )
    provider = FireworksUpstreamProvider(api_key="fw-test")

    with patch.object(
        provider,
        "_fetch_openrouter_models",
        AsyncMock(return_value=[_or_model("z-ai/glm-5")]),
    ):
        models = await provider.fetch_models()

    assert len(models) == 1
    assert models[0].alias_ids == ["accounts/fireworks/models/glm-5", "fireworks/glm-5"]
    assert provider.transform_model_name("z-ai/glm-5") == (
        "accounts/fireworks/models/glm-5"
    )


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    "native_ids",
    [
        [
            "accounts/fireworks/routers/glm-5",
            "accounts/custom-org/models/glm-5",
            "accounts/fireworks/models/glm-5",
        ],
        [
            "accounts/custom-org/models/glm-5",
            "accounts/fireworks/models/glm-5",
            "accounts/fireworks/routers/glm-5",
        ],
    ],
)
async def test_fetch_models_prefers_fireworks_models_on_cross_account_slug_collision(
    native_ids: list[str],
) -> None:
    respx.get("https://api.fireworks.ai/inference/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": i} for i in native_ids]})
    )
    provider = FireworksUpstreamProvider(api_key="fw-test")

    with patch.object(
        provider,
        "_fetch_openrouter_models",
        AsyncMock(return_value=[_or_model("z-ai/glm-5")]),
    ):
        models = await provider.fetch_models()

    assert [m.alias_ids for m in models] == [
        ["accounts/fireworks/models/glm-5", "fireworks/glm-5"]
    ]


@pytest.mark.asyncio
@respx.mock
async def test_fetch_models_prefers_other_account_models_over_routers() -> None:
    respx.get("https://api.fireworks.ai/inference/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"id": "accounts/fireworks/routers/glm-5"},
                    {"id": "accounts/custom-org/models/glm-5"},
                ]
            },
        )
    )
    provider = FireworksUpstreamProvider(api_key="fw-test")

    with patch.object(
        provider,
        "_fetch_openrouter_models",
        AsyncMock(return_value=[_or_model("z-ai/glm-5")]),
    ):
        models = await provider.fetch_models()

    assert provider.transform_model_name(models[0].id) == (
        "accounts/custom-org/models/glm-5"
    )


@pytest.mark.asyncio
@respx.mock
async def test_fetch_models_skips_unparseable_openrouter_entry() -> None:
    respx.get("https://api.fireworks.ai/inference/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"id": "accounts/fireworks/models/broken"},
                    {"id": "accounts/fireworks/models/glm-5"},
                ]
            },
        )
    )
    broken = _or_model("vendor/broken")
    del broken["architecture"]
    provider = FireworksUpstreamProvider(api_key="fw-test")

    with patch.object(
        provider,
        "_fetch_openrouter_models",
        AsyncMock(return_value=[broken, _or_model("z-ai/glm-5")]),
    ):
        models = await provider.fetch_models()

    assert [m.id for m in models] == ["z-ai/glm-5"]
    assert provider.transform_model_name("vendor/broken") == "vendor/broken"
    assert provider.transform_model_name("z-ai/glm-5") == (
        "accounts/fireworks/models/glm-5"
    )


@pytest.mark.asyncio
@respx.mock
async def test_fetch_models_failure_preserves_last_native_mapping() -> None:
    respx.get("https://api.fireworks.ai/inference/v1/models").mock(
        return_value=httpx.Response(503)
    )
    provider = FireworksUpstreamProvider(api_key="fw-test")
    provider._native_model_names = {"z-ai/glm-5": "accounts/fireworks/models/glm-5"}

    with patch.object(provider, "_fetch_openrouter_models", AsyncMock(return_value=[])):
        models = await provider.fetch_models()

    assert models == []
    assert provider.transform_model_name("z-ai/glm-5") == (
        "accounts/fireworks/models/glm-5"
    )


def test_restore_catalog_state_round_trips_snapshot() -> None:
    source = Model(
        **_or_model("z-ai/glm-5"),
        alias_ids=["accounts/fireworks/models/glm-5"],
    )
    deserialized = Model.parse_obj(json.loads(json.dumps(source.dict())))

    worker = FireworksUpstreamProvider(api_key="fw-test")
    worker._restore_catalog_state([deserialized])
    assert worker.transform_model_name("z-ai/glm-5") == (
        "accounts/fireworks/models/glm-5"
    )

    worker._restore_catalog_state([])
    assert worker.transform_model_name("z-ai/glm-5") == "z-ai/glm-5"


# ---------------------------------------------------------------------------
# Routing, overrides, and outbound request forwarding
# ---------------------------------------------------------------------------


def _discovered_provider() -> FireworksUpstreamProvider:
    provider = FireworksUpstreamProvider(api_key="fw-test")
    provider.db_id = 7
    model = Model(
        **_or_model("z-ai/glm-5"),
        alias_ids=["accounts/fireworks/models/glm-5", "fireworks/glm-5"],
    )
    provider._models_cache = [model]
    provider._restore_catalog_state([model])
    return provider


def test_discovered_model_aliases_and_request_bodies_send_native_id() -> None:
    provider = _discovered_provider()
    _, provider_map, public_models = create_model_mappings([provider], {}, set())

    assert list(public_models) == ["glm-5"]
    for alias in [
        "glm-5",
        "z-ai/glm-5",
        "accounts/fireworks/models/glm-5",
        "fireworks/glm-5",
    ]:
        model, _ = provider_map[alias][0]
        body = json.dumps({"model": alias, "messages": []}).encode()
        assert _sent_model(provider.prepare_request_body(body, model)) == (
            "accounts/fireworks/models/glm-5"
        )
        assert _sent_model(provider.prepare_responses_request_body(body, model)) == (
            "accounts/fireworks/models/glm-5"
        )


@pytest.mark.parametrize(
    ("requested", "routes"),
    [
        ("z-ai/glm-5", True),
        ("glm-5", True),
        ("GLM-5", True),
        ("accounts/fireworks/models/glm-5", True),
        ("Accounts/Fireworks/Models/GLM-5", True),
        ("fireworks/glm-5", True),
        ("accounts/fireworks/routers/glm-5", False),
        ("accounts/fireworks/models/glm-5/", False),
        ("accounts/fireworks/models/", False),
        ("fireworks/", False),
        ("unknown-model", False),
    ],
)
def test_client_model_names_route_to_discovered_model(
    requested: str, routes: bool
) -> None:
    from routstr import proxy

    provider = _discovered_provider()
    _, provider_map, _ = create_model_mappings([provider], {}, set())

    with patch.object(proxy, "_provider_map", provider_map):
        candidates = proxy.get_candidates(requested)

    if not routes:
        assert candidates is None
        return
    assert candidates is not None
    model, upstream = candidates[0]
    body = json.dumps({"model": requested, "messages": []}).encode()
    assert _sent_model(upstream.prepare_request_body(body, model)) == (
        "accounts/fireworks/models/glm-5"
    )


def test_saved_override_keeps_client_alias_and_sends_native_id() -> None:
    provider = _discovered_provider()
    raw = _or_model("z-ai/glm-5", prompt=2e-7)
    raw["architecture"] = json.dumps(raw["architecture"])
    raw["pricing"] = json.dumps(raw["pricing"])
    override = ModelRow(**raw, upstream_provider_id=7, forwarded_model_id="my-glm")

    _, provider_map, public_models = create_model_mappings(
        [provider],
        overrides_by_key={("z-ai/glm-5", 7): (override, 1.0)},
        disabled_model_keys=set(),
    )

    assert len(public_models) == 1
    assert next(iter(public_models.values())).forwarded_model_id == "my-glm"
    for alias in [
        "my-glm",
        "z-ai/glm-5",
        "accounts/fireworks/models/glm-5",
        "fireworks/glm-5",
    ]:
        model, _ = provider_map[alias][0]
        assert model.pricing.prompt == 2e-7
        body = json.dumps({"model": alias, "messages": []}).encode()
        assert _sent_model(provider.prepare_request_body(body, model)) == (
            "accounts/fireworks/models/glm-5"
        )


def test_manual_model_preserves_full_fireworks_id_in_request_bodies() -> None:
    provider = FireworksUpstreamProvider(api_key="fw-test")
    manual_id = "accounts/fireworks/models/deepseek-v4-pro-0813"
    model = Model(**_or_model(manual_id))
    body = json.dumps({"model": manual_id, "messages": []}).encode()

    assert _sent_model(provider.prepare_request_body(body, model)) == manual_id
    assert _sent_model(provider.prepare_responses_request_body(body, model)) == (
        manual_id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slug", "listed", "multiplier"),
    [
        ("kimi-k2p6", (1.579, 1.5, 1.375), 1.579),
        ("glm-5p2", (1.25, 1.25, 1.25), 1.25),
        # LiteLLM has no price: the highest rate on Fireworks' list.
        ("unlisted", None, 1.5),
    ],
)
async def test_override_only_model_charges_the_fireworks_priority_rate(
    monkeypatch: pytest.MonkeyPatch,
    slug: str,
    listed: tuple[float, float, float] | None,
    multiplier: float,
) -> None:
    monkeypatch.setattr(
        "routstr.payment.cost_calculation.sats_usd_price", lambda: 0.001
    )
    model_id = f"accounts/fireworks/models/{slug}"
    if listed:
        fields = (
            "input_cost_per_token",
            "output_cost_per_token",
            "cache_read_input_token_cost",
        )
        entry = dict.fromkeys(fields, 1e-6) | {
            f"{field}_priority": ratio * 1e-6 for field, ratio in zip(fields, listed)
        }
        monkeypatch.setitem(litellm.model_cost, f"fireworks_ai/{model_id}", entry)
    raw = _or_model(model_id, prompt=0.001)
    raw["architecture"] = json.dumps(raw["architecture"])
    raw["pricing"] = json.dumps(raw["pricing"])
    override = ModelRow(**raw, upstream_provider_id=7)
    provider = FireworksUpstreamProvider(api_key="fw-test")
    provider.db_id = 7

    _, provider_map, _ = create_model_mappings(
        [provider],
        overrides_by_key={(model_id, 7): (override, 1.0)},
        disabled_model_keys=set(),
    )
    model, _ = provider_map[model_id][0]
    model.sats_pricing = model.pricing

    cost = await calculate_cost(
        {
            "model": model_id,
            "service_tier": "priority",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 0},
        },
        10**6,
        model,
    )
    assert isinstance(cost, CostData)
    assert cost.total_msats == 1000 * multiplier


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_id", "native_map", "expected_litellm_model"),
    [
        (
            "accounts/fireworks/models/glm-5",
            {},
            "fireworks_ai/accounts/fireworks/models/glm-5",
        ),
        (
            "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast",
            {},
            "fireworks_ai/accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast",
        ),
        (
            "z-ai/glm-5",
            {"z-ai/glm-5": "accounts/fireworks/models/glm-5"},
            "fireworks_ai/accounts/fireworks/models/glm-5",
        ),
    ],
)
async def test_messages_litellm_dispatch_preserves_fireworks_model_id(
    model_id: str,
    native_map: dict[str, str],
    expected_litellm_model: str,
) -> None:
    provider = FireworksUpstreamProvider(api_key="fw-key")
    provider._native_model_names = native_map
    model = Model(**_or_model(model_id))
    body = json.dumps(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 64,
            "stream": True,
        }
    ).encode()

    captured_kwargs: dict[str, Any] = {}

    async def empty_iter() -> AsyncIterator[dict]:
        if False:
            yield {}

    async def fake_acreate(**kwargs: Any) -> AsyncIterator[dict]:
        captured_kwargs.update(kwargs)
        return empty_iter()

    with patch(
        "litellm.anthropic.messages.acreate",
        new=AsyncMock(side_effect=fake_acreate),
    ):
        await provider._dispatch_anthropic_messages(request_body=body, model_obj=model)

    assert captured_kwargs["model"] == expected_litellm_model
    assert captured_kwargs["api_base"] == "https://api.fireworks.ai/inference/v1"
