import json
from typing import TYPE_CHECKING, Mapping

import httpx

from .base import BaseUpstreamProvider

if TYPE_CHECKING:
    from ..core.db import UpstreamProviderRow
    from ..payment.models import Model

DEFAULT_API_VERSION = "2024-02-15-preview"
DEPLOYMENT_TYPE_OPENAI = "openai"
DEPLOYMENT_TYPE_AI_FOUNDRY = "ai-foundry"


class AzureUpstreamProvider(BaseUpstreamProvider):
    """Upstream provider for Azure OpenAI Service and Azure AI Foundry."""

    provider_type = "azure"
    reads_max_completion_tokens = True
    default_base_url = None
    platform_url = "https://portal.azure.com/"
    litellm_provider_prefix = "azure/"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        api_version: str | None = None,
        provider_fee: float = 1.01,
        deployment_type: str = DEPLOYMENT_TYPE_OPENAI,
    ):
        """Initialize Azure provider with API key, version, and deployment mode.

        Args:
            base_url: Azure OpenAI or Azure AI Foundry endpoint base URL
            api_key: Azure API key for authentication
            api_version: Azure OpenAI API version (e.g., "2024-02-15-preview");
                optional when ``deployment_type="ai-foundry"``.
            provider_fee: Provider fee multiplier (default 1.01 for 1% fee)
            deployment_type: ``"openai"`` for legacy deployment-scoped paths or
                ``"ai-foundry"`` for unified ``/openai/v1/`` endpoints.
        """
        super().__init__(
            base_url=base_url,
            api_key=api_key,
            provider_fee=provider_fee,
        )
        self.api_version = api_version
        normalized_type = (deployment_type or "").strip().lower()
        self.deployment_type = normalized_type or DEPLOYMENT_TYPE_OPENAI

    @property
    def is_ai_foundry(self) -> bool:
        """Return True when configured for Azure AI Foundry unified v1 mode."""
        return self.deployment_type == DEPLOYMENT_TYPE_AI_FOUNDRY

    @classmethod
    def _build_from_row(
        cls, provider_row: "UpstreamProviderRow"
    ) -> "AzureUpstreamProvider | None":
        settings: dict[str, object] = {}
        raw_settings = getattr(provider_row, "provider_settings", None)
        if raw_settings:
            try:
                parsed = json.loads(raw_settings)
                if isinstance(parsed, dict):
                    settings = parsed
            except (TypeError, ValueError):
                settings = {}

        raw_deployment_type = settings.get("deployment_type")
        deployment_type = (
            raw_deployment_type.strip().lower()
            if isinstance(raw_deployment_type, str) and raw_deployment_type.strip()
            else DEPLOYMENT_TYPE_OPENAI
        )

        if (
            deployment_type != DEPLOYMENT_TYPE_AI_FOUNDRY
            and not provider_row.api_version
        ):
            return None

        return cls(
            base_url=provider_row.base_url,
            api_key=provider_row.api_key,
            api_version=provider_row.api_version,
            provider_fee=provider_row.provider_fee,
            deployment_type=deployment_type,
        )

    @classmethod
    def get_provider_metadata(cls) -> dict[str, object]:
        return {
            "id": cls.provider_type,
            "name": "Azure OpenAI",
            "default_base_url": "",
            "fixed_base_url": False,
            "platform_url": cls.platform_url,
        }

    def _endpoint_root(self) -> str:
        base_url = self.base_url.rstrip("/")
        marker = "/openai/v1"
        if marker in base_url:
            base_url = base_url.split(marker, 1)[0].rstrip("/")
        if base_url.endswith("/openai"):
            base_url = base_url.removesuffix("/openai").rstrip("/")
        return base_url

    def _resolved_api_version(self) -> str:
        version = (self.api_version or "").replace("\ufeff", "").strip()
        if not version or version.lower() == "v1":
            return DEFAULT_API_VERSION
        return version

    def prepare_headers(self, request_headers: dict) -> dict:
        """Prepare headers for Azure OpenAI, adding api-key."""
        headers = super().prepare_headers(request_headers)
        if self.api_key:
            headers["api-key"] = self.api_key
            headers.pop("Authorization", None)
            headers.pop("authorization", None)
        return headers

    def prepare_params(
        self, path: str, query_params: Mapping[str, str] | None
    ) -> Mapping[str, str]:
        """Prepare query parameters for Azure OpenAI or Azure AI Foundry."""
        params = dict(query_params or {})
        if self.is_ai_foundry:
            clean_path = path.lstrip("/").removeprefix("openai/").removeprefix("v1/")
            if (
                clean_path == "responses"
                or clean_path.startswith("responses/")
                or clean_path == "images/generations"
                or clean_path.startswith("images/")
            ):
                params.setdefault("api-version", "preview")
            return params

        params["api-version"] = self._resolved_api_version()
        return params

    def normalize_request_path(
        self, path: str, model_obj: "Model | None" = None
    ) -> str:
        """Build Azure request path (deployment-scoped for legacy, unified for Foundry)."""
        clean_path = (
            super().normalize_request_path(path.lstrip("/"), model_obj).lstrip("/")
        )
        if self.is_ai_foundry or model_obj is None:
            return clean_path

        deployment_id = getattr(
            model_obj, "canonical_slug", None
        ) or self.transform_model_name(model_obj.id)
        deployment_id = deployment_id.split("/")[-1]
        return f"openai/deployments/{deployment_id}/{clean_path}"

    def get_request_base_url(self, path: str, model_obj: "Model | None" = None) -> str:
        """Return endpoint root for legacy mode or unified /openai/v1 base for Foundry."""
        root = self._endpoint_root()
        if self.is_ai_foundry:
            return f"{root}/openai/v1"
        return root

    async def _fetch_provider_models(self) -> dict:
        """Fetch models using Azure api-key auth and mode-appropriate endpoint/params."""
        models_path = "models" if self.is_ai_foundry else "openai/models"
        url = self.build_request_url(models_path)
        headers = {"api-key": self.api_key} if self.api_key else None
        params = dict(self.prepare_params(models_path, None))
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                url,
                headers=headers,
                params=params or None,
            )
            response.raise_for_status()
            return response.json()

    def transform_model_name(self, model_id: str) -> str:
        """Extract deployment name from model ID."""
        if "/" in model_id:
            return model_id.split("/")[-1]
        return model_id
