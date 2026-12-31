"""Tests for Azure upstream provider request normalization."""

import json

from routstr.payment.models import Architecture, Model, Pricing
from routstr.upstream.azure import AzureUpstreamProvider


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


def test_responses_use_the_v1_api_with_the_deployment_in_the_body() -> None:
    provider = AzureUpstreamProvider(
        base_url="https://example.openai.azure.com/openai/v1",
        api_key="azure-key",
        api_version="2024-02-15-preview",
    )
    model = create_test_model("azure/gpt-4o", canonical_slug="openai/deploy-gpt4o")

    path = provider.normalize_request_path("v1/responses", model)
    body = provider.prepare_responses_request_body(b'{"model": "gpt-4o"}', model)

    assert provider.build_request_url(path, model) == (
        "https://example.openai.azure.com/openai/v1/responses"
    )
    assert provider.prepare_params(path, {"api-version": "2024-02-15-preview"}) == {}
    assert body is not None and json.loads(body)["model"] == "deploy-gpt4o"
    assert model.id == "azure/gpt-4o"


def test_responses_body_logic_sees_the_model_and_not_the_deployment() -> None:
    """Prices and tiers are looked up by model id; a deployment name has none."""
    seen: list[str] = []

    class Provider(AzureUpstreamProvider):
        def _apply_reasoning_effort(self, data: dict, model_obj: Model) -> bool:
            seen.append(model_obj.id)
            return False

    provider = Provider(
        base_url="https://example.openai.azure.com",
        api_key="azure-key",
        api_version="2024-02-15-preview",
    )
    model = create_test_model("azure/gpt-4o", canonical_slug="my-deployment")

    body = provider.prepare_responses_request_body(b'{"model": "gpt-4o"}', model)

    assert body is not None and json.loads(body)["model"] == "my-deployment"
    assert seen == ["azure/gpt-4o"]
    assert provider.prepare_responses_request_body(b"not json", model) == b"not json"
    assert provider.prepare_responses_request_body(None, model) is None
