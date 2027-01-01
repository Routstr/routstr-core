from typing import TYPE_CHECKING

from ..payment.models import Model, async_fetch_openrouter_models
from .base import BaseUpstreamProvider
from .image_catalog import attach_image_books

if TYPE_CHECKING:
    from ..core.db import UpstreamProviderRow


class XAIUpstreamProvider(BaseUpstreamProvider):
    """Upstream provider specifically configured for XAI API."""

    provider_type = "x-ai"
    reads_max_completion_tokens = True
    default_base_url = "https://api.x.ai/v1"
    platform_url = "https://console.x.ai/"
    litellm_provider_prefix = "xai/"

    def __init__(self, api_key: str, provider_fee: float = 1.01):
        super().__init__(
            base_url=self.default_base_url, api_key=api_key, provider_fee=provider_fee
        )

    @classmethod
    def _build_from_row(
        cls, provider_row: "UpstreamProviderRow"
    ) -> "XAIUpstreamProvider":
        return cls(
            api_key=provider_row.api_key,
            provider_fee=provider_row.provider_fee,
        )

    @classmethod
    def get_provider_metadata(cls) -> dict[str, object]:
        return {
            "id": cls.provider_type,
            "name": "xAI",
            "default_base_url": cls.default_base_url,
            "fixed_base_url": True,
            "platform_url": cls.platform_url,
        }

    def transform_model_name(self, model_id: str) -> str:
        """Strip 'xai/' prefix for XAI API compatibility."""
        return model_id.removeprefix("x-ai/")

    def attach_tier_pricing(self, model: Model) -> None:
        super().attach_tier_pricing(model)
        # xAI bills priority at 2x on every token rate, which LiteLLM does not list:
        # https://docs.x.ai/developers/pricing
        if model.usage_multipliers is None:
            model.usage_multipliers = {"service_tier": {"priority": 2.0}}

    async def fetch_models(self) -> list[Model]:
        """Fetch XAI models from OpenRouter API filtered by xai source."""
        models_data = await async_fetch_openrouter_models(source_filter="x-ai")
        models = [Model(**model) for model in models_data]  # type: ignore
        # The OpenRouter feed prices Grok Imagine per token; without a per-image
        # book those models would reserve and bill a fraction of a sat.
        return attach_image_books(models, {}, source="xAI")
