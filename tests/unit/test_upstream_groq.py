"""Unit tests for Groq upstream model discovery and name forwarding."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from routstr.algorithm import create_model_mappings
from routstr.core.db import ModelRow
from routstr.payment.models import Model
from routstr.upstream.azure import AzureUpstreamProvider
from routstr.upstream.gemini import GeminiUpstreamProvider
from routstr.upstream.groq import GroqUpstreamProvider
from routstr.upstream.openrouter import OpenRouterUpstreamProvider


def _openrouter_model(
    model_id: str,
    *,
    canonical_slug: str | None = None,
    prompt: float = 1e-7,
    completion: float = 2e-7,
) -> dict:
    return {
        "id": model_id,
        "name": model_id,
        "created": 0,
        "description": "",
        "context_length": 131072,
        "architecture": {
            "modality": "text->text",
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "tokenizer": "Llama3",
            "instruct_type": None,
        },
        "pricing": {
            "prompt": prompt,
            "completion": completion,
            "request": 0.0,
            "image": 0.0,
            "web_search": 0.0,
            "internal_reasoning": 0.0,
        },
        "canonical_slug": canonical_slug,
    }


def _sent_model(body: bytes | None) -> str:
    assert body is not None
    return str(json.loads(body)["model"])


@pytest.mark.asyncio
async def test_fetch_models_preserves_bare_and_namespaced_groq_ids() -> None:
    provider = GroqUpstreamProvider(api_key="gsk-test")
    or_models = [
        _openrouter_model(
            "meta-llama/llama-3.1-8b-instant",
            canonical_slug="meta-llama/llama-3.1-8b-instant",
        ),
        _openrouter_model(
            "openai/gpt-oss-120b",
            canonical_slug="openai/gpt-oss-120b",
        ),
    ]
    provider_response = {
        "data": [
            {"id": "llama-3.1-8b-instant"},
            {"id": "openai/gpt-oss-120b"},
        ]
    }

    with (
        patch.object(
            provider, "_fetch_openrouter_models", AsyncMock(return_value=or_models)
        ),
        patch.object(
            provider,
            "_fetch_provider_models",
            AsyncMock(return_value=provider_response),
        ),
    ):
        models = await provider.fetch_models()

    by_id = {m.id: m for m in models}
    assert set(by_id) == {"meta-llama/llama-3.1-8b-instant", "openai/gpt-oss-120b"}

    bare_model = by_id["meta-llama/llama-3.1-8b-instant"]
    assert bare_model.forwarded_model_id is None
    assert bare_model.alias_ids == ["llama-3.1-8b-instant"]
    assert provider.transform_model_name(bare_model.id) == "llama-3.1-8b-instant"
    assert (
        provider.transform_model_name("groq/meta-llama/llama-3.1-8b-instant")
        == "llama-3.1-8b-instant"
    )

    namespaced_model = by_id["openai/gpt-oss-120b"]
    assert namespaced_model.forwarded_model_id is None
    assert namespaced_model.alias_ids is None
    assert provider.transform_model_name(namespaced_model.id) == "openai/gpt-oss-120b"
    assert (
        provider.transform_model_name("groq/openai/gpt-oss-120b")
        == "openai/gpt-oss-120b"
    )

    # Chat completions and Responses API bodies both forward the native Groq ID.
    for client_model, model_obj, expected_upstream in [
        ("llama-3.1-8b-instant", bare_model, "llama-3.1-8b-instant"),
        ("meta-llama/llama-3.1-8b-instant", bare_model, "llama-3.1-8b-instant"),
        ("gpt-oss-120b", namespaced_model, "openai/gpt-oss-120b"),
        ("openai/gpt-oss-120b", namespaced_model, "openai/gpt-oss-120b"),
    ]:
        chat_body = json.dumps({"model": client_model, "messages": []}).encode()
        assert (
            _sent_model(provider.prepare_request_body(chat_body, model_obj))
            == expected_upstream
        )

        responses_body = json.dumps({"model": client_model, "input": "hi"}).encode()
        assert (
            _sent_model(
                provider.prepare_responses_request_body(responses_body, model_obj)
            )
            == expected_upstream
        )


@pytest.mark.asyncio
async def test_fetch_models_preserves_canonical_slug_match_without_duplicate_catalog_entries() -> (
    None
):
    groq = GroqUpstreamProvider(api_key="gsk-test")
    groq.db_id = 1
    openrouter = OpenRouterUpstreamProvider(api_key="or-test")
    openrouter.db_id = 2

    or_models = [
        _openrouter_model(
            "meta-llama/llama-3.1-8b-instant",
            canonical_slug="meta-llama/llama-3.1-8b-instant",
        ),
        _openrouter_model(
            "openai/gpt-oss-120b",
            canonical_slug="openai/gpt-oss-120b",
        ),
        _openrouter_model(
            "meta-llama/llama-3.3-70b-instruct",
            canonical_slug="meta-llama/llama-3.3-70b-versatile",
        ),
    ]
    provider_response = {
        "data": [
            {"id": "llama-3.1-8b-instant"},
            {"id": "openai/gpt-oss-120b"},
            {"id": "llama-3.3-70b-versatile"},
        ]
    }

    with (
        patch.object(
            groq, "_fetch_openrouter_models", AsyncMock(return_value=or_models)
        ),
        patch.object(
            groq, "_fetch_provider_models", AsyncMock(return_value=provider_response)
        ),
    ):
        groq._models_cache = await groq.fetch_models()

    openrouter._models_cache = [Model(**m) for m in or_models]

    _, provider_map, unique_models = create_model_mappings(
        [groq, openrouter], overrides_by_key={}, disabled_model_keys=set()
    )

    # No duplicate /v1/models entries across Groq and OpenRouter.
    assert set(unique_models) == {
        "llama-3.1-8b-instant",
        "gpt-oss-120b",
        "llama-3.3-70b-instruct",
    }

    # Every alias routed to Groq forwards Groq's native model ID.
    for alias, expected_upstream in [
        ("llama-3.1-8b-instant", "llama-3.1-8b-instant"),
        ("meta-llama/llama-3.1-8b-instant", "llama-3.1-8b-instant"),
        ("gpt-oss-120b", "openai/gpt-oss-120b"),
        ("openai/gpt-oss-120b", "openai/gpt-oss-120b"),
        ("llama-3.3-70b-instruct", "llama-3.3-70b-versatile"),
        ("llama-3.3-70b-versatile", "llama-3.3-70b-versatile"),
    ]:
        groq_candidate = next(
            (m for m, p in provider_map[alias] if p is groq),
            None,
        )
        assert groq_candidate is not None, f"Groq missing for alias {alias}"
        body = json.dumps({"model": alias, "messages": []}).encode()
        assert (
            _sent_model(groq.prepare_request_body(body, groq_candidate))
            == expected_upstream
        )


@pytest.mark.asyncio
async def test_fetch_models_deduplicates_multiple_provider_ids_matching_same_or_model() -> (
    None
):
    provider = GroqUpstreamProvider(api_key="gsk-test")
    or_models = [
        _openrouter_model(
            "meta-llama/llama-3.3-70b-instruct",
            canonical_slug="meta-llama/llama-3.3-70b-versatile",
        )
    ]
    # Canonical-slug match appears before direct id-suffix match.
    provider_response = {
        "data": [
            {"id": "llama-3.3-70b-versatile"},
            {"id": "llama-3.3-70b-instruct"},
        ]
    }

    with (
        patch.object(
            provider, "_fetch_openrouter_models", AsyncMock(return_value=or_models)
        ),
        patch.object(
            provider,
            "_fetch_provider_models",
            AsyncMock(return_value=provider_response),
        ),
    ):
        models = await provider.fetch_models()

    assert len(models) == 1
    assert models[0].id == "meta-llama/llama-3.3-70b-instruct"
    assert models[0].alias_ids == ["llama-3.3-70b-instruct"]
    assert (
        provider.transform_model_name("meta-llama/llama-3.3-70b-instruct")
        == "llama-3.3-70b-instruct"
    )


@pytest.mark.asyncio
async def test_match_model_prefers_exact_id_over_earlier_canonical_slug_match() -> None:
    provider = GroqUpstreamProvider(api_key="gsk-test")
    or_models = [
        _openrouter_model(
            "vendor/aliased-model",
            canonical_slug="openai/gpt-oss-120b",
        ),
        _openrouter_model("openai/gpt-oss-120b"),
    ]
    matched = provider._match_model("openai/gpt-oss-120b", or_models)
    assert matched is not None
    assert matched["id"] == "openai/gpt-oss-120b"


@pytest.mark.asyncio
async def test_restore_catalog_state_recovers_native_ids_from_snapshot() -> None:
    worker1 = GroqUpstreamProvider(api_key="gsk-test")
    or_models = [
        _openrouter_model("meta-llama/llama-3.1-8b-instant"),
        _openrouter_model("openai/gpt-oss-120b"),
    ]
    provider_response = {
        "data": [
            {"id": "llama-3.1-8b-instant"},
            {"id": "openai/gpt-oss-120b"},
        ]
    }
    with (
        patch.object(
            worker1, "_fetch_openrouter_models", AsyncMock(return_value=or_models)
        ),
        patch.object(
            worker1,
            "_fetch_provider_models",
            AsyncMock(return_value=provider_response),
        ),
    ):
        fetched = await worker1.fetch_models()

    # Simulate another worker loading serialized models from UpstreamModelSnapshot.
    restored = [Model.parse_obj(m.dict()) for m in fetched]
    worker2 = GroqUpstreamProvider(api_key="gsk-test")
    worker2._restore_catalog_state(restored)

    assert (
        worker2.transform_model_name("meta-llama/llama-3.1-8b-instant")
        == "llama-3.1-8b-instant"
    )
    assert worker2.transform_model_name("openai/gpt-oss-120b") == "openai/gpt-oss-120b"


@pytest.mark.asyncio
async def test_failed_fetch_keeps_existing_native_model_names() -> None:
    provider = GroqUpstreamProvider(api_key="gsk-test")
    provider._native_model_names = {
        "meta-llama/llama-3.1-8b-instant": "llama-3.1-8b-instant"
    }

    with patch.object(
        provider,
        "_fetch_openrouter_models",
        AsyncMock(side_effect=RuntimeError("down")),
    ):
        models = await provider.fetch_models()

    assert models == []
    assert (
        provider.transform_model_name("meta-llama/llama-3.1-8b-instant")
        == "llama-3.1-8b-instant"
    )


def test_saved_override_preserves_client_alias_and_forwards_native_groq_id() -> None:
    provider = GroqUpstreamProvider(api_key="gsk-test")
    provider.db_id = 7
    model = Model(
        **_openrouter_model("meta-llama/llama-3.1-8b-instant"),
        alias_ids=["llama-3.1-8b-instant"],
    )
    provider._models_cache = [model]
    provider._restore_catalog_state(provider._models_cache)

    raw = _openrouter_model("meta-llama/llama-3.1-8b-instant", prompt=5e-7)
    raw["architecture"] = json.dumps(raw["architecture"])
    raw["pricing"] = json.dumps(raw["pricing"])
    override = ModelRow(
        **raw,
        upstream_provider_id=7,
        forwarded_model_id="fast-llama",
    )

    _, provider_map, unique_models = create_model_mappings(
        [provider],
        overrides_by_key={("meta-llama/llama-3.1-8b-instant", 7): (override, 1.0)},
        disabled_model_keys=set(),
    )

    assert len(unique_models) == 1
    assert next(iter(unique_models.values())).forwarded_model_id == "fast-llama"
    for alias in (
        "fast-llama",
        "llama-3.1-8b-instant",
        "meta-llama/llama-3.1-8b-instant",
    ):
        routed_model, _ = provider_map[alias][0]
        assert routed_model.pricing.prompt == 5e-7
        body = json.dumps({"model": alias, "messages": []}).encode()
        assert (
            _sent_model(provider.prepare_request_body(body, routed_model))
            == "llama-3.1-8b-instant"
        )


def test_openrouter_restore_catalog_state_does_not_remap_manual_aliases() -> None:
    openrouter = OpenRouterUpstreamProvider(api_key="or-test")
    embedding = Model(
        **_openrouter_model("openai/text-embedding-ada-002"),
        alias_ids=["text-embedding-ada-002-v2"],
    )
    openrouter._restore_catalog_state([embedding])

    assert (
        openrouter.transform_model_name("openai/text-embedding-ada-002")
        == "openai/text-embedding-ada-002"
    )


@pytest.mark.asyncio
async def test_gemini_and_azure_remain_compatible_with_base_fetch_models() -> None:
    gemini = GeminiUpstreamProvider(api_key="gem-key")
    gemini_or = [_openrouter_model("google/gemini-2.5-pro")]
    with (
        patch.object(
            gemini, "_fetch_openrouter_models", AsyncMock(return_value=gemini_or)
        ),
        patch.object(
            gemini,
            "_fetch_provider_models",
            AsyncMock(return_value={"data": [{"id": "gemini-2.5-pro"}]}),
        ),
    ):
        gemini_models = await gemini.fetch_models()

    assert len(gemini_models) == 1
    assert gemini_models[0].id == "google/gemini-2.5-pro"
    assert gemini.transform_model_name(gemini_models[0].id) == "gemini-2.5-pro"

    azure = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com",
        api_key="az-key",
        api_version="2024-02-15-preview",
    )
    azure_or = [_openrouter_model("openai/gpt-4o", canonical_slug="deploy-gpt4o")]
    with (
        patch.object(
            azure, "_fetch_openrouter_models", AsyncMock(return_value=azure_or)
        ),
        patch.object(
            azure,
            "_fetch_provider_models",
            AsyncMock(return_value={"data": [{"id": "gpt-4o"}]}),
        ),
    ):
        azure_models = await azure.fetch_models()

    assert len(azure_models) == 1
    assert azure_models[0].id == "openai/gpt-4o"
    assert (
        azure.normalize_request_path("v1/chat/completions", azure_models[0])
        == "openai/deployments/deploy-gpt4o/chat/completions"
    )
