"""Tests for Azure upstream provider request normalization and model discovery."""

import json

import httpx
import pytest
import respx

from routstr.core.db import UpstreamProviderRow
from routstr.payment.models import Architecture, Model, Pricing
from routstr.upstream.azure import AzureUpstreamProvider
from routstr.upstream.certification import probe_shape


def create_test_model(model_id: str, canonical_slug: str | None = None) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        created=0,
        description="test",
        context_length=8192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="test",
            instruct_type=None,
        ),
        pricing=Pricing(
            prompt=0.001,
            completion=0.001,
            request=0.0,
            image=0.0,
            web_search=0.0,
            internal_reasoning=0.0,
        ),
        canonical_slug=canonical_slug,
    )


def test_prepare_headers_uses_azure_api_key_header() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com",
        api_key="azure-key",
        api_version="2024-02-15-preview",
    )

    headers = provider.prepare_headers({"Authorization": "Bearer user-token"})

    assert headers["api-key"] == "azure-key"
    assert "Authorization" not in headers
    assert "authorization" not in headers


def test_prepare_params_normalizes_azure_api_version() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com",
        api_key="azure-key",
        api_version="\ufeff v1 ",
    )

    params = provider.prepare_params("chat/completions", {})

    assert params["api-version"] == "2024-02-15-preview"


def test_normalize_request_path_includes_deployment_id() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com/openai/v1",
        api_key="azure-key",
        api_version="2024-02-15-preview",
    )
    model = create_test_model("azure/gpt-4o", canonical_slug="deploy-gpt4o")

    path = provider.normalize_request_path("v1/chat/completions", model)

    assert path == "openai/deployments/deploy-gpt4o/chat/completions"


def test_get_request_base_url_strips_openai_v1_suffix() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com/openai/v1",
        api_key="azure-key",
        api_version="2024-02-15-preview",
    )
    model = create_test_model("azure/gpt-4o")

    base_url = provider.get_request_base_url("chat/completions", model)

    assert base_url == "https://example.openai.azure.com"


@pytest.mark.asyncio
@respx.mock
async def test_fetch_provider_models_legacy_uses_api_key_and_api_version() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com",
        api_key="azure-key",
        api_version="2024-10-21",
    )
    route = respx.get("https://example.openai.azure.com/openai/models").mock(
        return_value=httpx.Response(
            200, json={"object": "list", "data": [{"id": "gpt-4o"}]}
        )
    )

    payload = await provider._fetch_provider_models()

    assert payload == {"object": "list", "data": [{"id": "gpt-4o"}]}
    assert route.called
    request = route.calls[0].request
    assert request.headers["api-key"] == "azure-key"
    assert "authorization" not in {k.lower() for k in request.headers}
    assert request.url.params["api-version"] == "2024-10-21"


@pytest.mark.asyncio
@respx.mock
async def test_fetch_provider_models_legacy_strips_v1_and_normalizes_version() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com/openai/v1/",
        api_key="azure-key",
        api_version="\ufeff v1 ",
    )
    route = respx.get("https://example.openai.azure.com/openai/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}]})
    )

    payload = await provider._fetch_provider_models()

    assert payload == {"data": [{"id": "gpt-4o-mini"}]}
    assert route.called
    request = route.calls[0].request
    assert request.headers["api-key"] == "azure-key"
    assert "authorization" not in {k.lower() for k in request.headers}
    assert request.url.params["api-version"] == "2024-02-15-preview"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    [
        "https://example.services.ai.azure.com",
        "https://example.services.ai.azure.com/openai/v1",
        "https://example.services.ai.azure.com/openai/v1/",
    ],
)
@respx.mock
async def test_fetch_provider_models_ai_foundry_uses_openai_v1_models(
    base_url: str,
) -> None:
    provider = AzureUpstreamProvider(
        base_url=base_url,
        api_key="foundry-key",
        deployment_type="ai-foundry",
    )
    route = respx.get("https://example.services.ai.azure.com/openai/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "gpt-5"}]})
    )

    payload = await provider._fetch_provider_models()

    assert payload == {"data": [{"id": "gpt-5"}]}
    assert route.called
    request = route.calls[0].request
    assert request.headers["api-key"] == "foundry-key"
    assert "authorization" not in {k.lower() for k in request.headers}
    assert "api-version" not in request.url.params


@pytest.mark.parametrize(
    "base_url",
    [
        "https://example.services.ai.azure.com",
        "https://example.services.ai.azure.com/",
        "https://example.services.ai.azure.com/openai",
        "https://example.services.ai.azure.com/openai/v1",
        "https://example.services.ai.azure.com/openai/v1/",
    ],
)
def test_ai_foundry_request_urls_use_unified_openai_v1(base_url: str) -> None:
    provider = AzureUpstreamProvider(
        base_url=base_url,
        api_key="foundry-key",
        deployment_type="ai-foundry",
    )
    model = create_test_model("azure/gpt-4o", canonical_slug="deploy-gpt4o")

    chat_path = provider.normalize_request_path("v1/chat/completions", model)
    responses_path = provider.normalize_request_path("v1/responses", model)
    images_path = provider.normalize_request_path("v1/images/generations", model)

    assert chat_path == "chat/completions"
    assert responses_path == "responses"
    assert images_path == "images/generations"
    assert (
        provider.build_request_url(chat_path, model)
        == "https://example.services.ai.azure.com/openai/v1/chat/completions"
    )
    assert (
        provider.build_request_url(responses_path, model)
        == "https://example.services.ai.azure.com/openai/v1/responses"
    )
    assert (
        provider.build_request_url(images_path, model)
        == "https://example.services.ai.azure.com/openai/v1/images/generations"
    )


def test_ai_foundry_prepare_params() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.services.ai.azure.com",
        api_key="foundry-key",
        api_version="2024-10-21",
        deployment_type="ai-foundry",
    )

    assert provider.prepare_params("chat/completions", None) == {}
    assert provider.prepare_params("v1/chat/completions", {"foo": "bar"}) == {
        "foo": "bar"
    }
    assert provider.prepare_params("models", None) == {}
    assert provider.prepare_params("responses", None) == {"api-version": "preview"}
    assert provider.prepare_params("v1/responses", None) == {"api-version": "preview"}
    assert provider.prepare_params("images/generations", None) == {
        "api-version": "preview"
    }
    assert provider.prepare_params(
        "v1/images/generations", {"api-version": "2025-04-01-preview"}
    ) == {"api-version": "2025-04-01-preview"}


def test_build_from_row_supports_ai_foundry_without_api_version() -> None:
    foundry_row = UpstreamProviderRow(
        provider_type="azure",
        base_url="https://example.services.ai.azure.com/openai/v1",
        api_key="foundry-key",
        api_version=None,
        provider_settings=json.dumps({"deployment_type": "ai-foundry"}),
    )
    provider = AzureUpstreamProvider._build_from_row(foundry_row)

    assert provider is not None
    assert provider.is_ai_foundry is True
    assert provider.deployment_type == "ai-foundry"
    assert (
        provider.get_request_base_url("chat/completions")
        == "https://example.services.ai.azure.com/openai/v1"
    )


def test_build_from_row_legacy_requires_api_version() -> None:
    missing_version_row = UpstreamProviderRow(
        provider_type="azure",
        base_url="https://example.openai.azure.com",
        api_key="azure-key",
        api_version=None,
        provider_settings=None,
    )
    assert AzureUpstreamProvider._build_from_row(missing_version_row) is None

    invalid_settings_row = UpstreamProviderRow(
        provider_type="azure",
        base_url="https://example.openai.azure.com",
        api_key="azure-key",
        api_version="2024-10-21",
        provider_settings="{not-json",
    )
    legacy_provider = AzureUpstreamProvider._build_from_row(invalid_settings_row)
    assert legacy_provider is not None
    assert legacy_provider.is_ai_foundry is False
    assert legacy_provider.deployment_type == "openai"


def test_probe_shape_ai_foundry_uses_openai_v1_models_and_chat() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.services.ai.azure.com",
        api_key="foundry-key",
        deployment_type="ai-foundry",
    )
    model = create_test_model("azure/gpt-4o")

    probe = probe_shape(
        provider.base_url,
        provider.api_key,
        upstream=provider,
        model=model,
    )

    assert probe.models_url == "https://example.services.ai.azure.com/openai/v1/models"
    assert (
        probe.chat_url
        == "https://example.services.ai.azure.com/openai/v1/chat/completions"
    )
    assert probe.headers["api-key"] == "foundry-key"
    assert probe.models_params == {}
    assert probe.chat_params == {}
