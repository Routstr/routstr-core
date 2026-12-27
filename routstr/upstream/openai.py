import json
from typing import TYPE_CHECKING

from ..payment.models import Model, async_fetch_openrouter_models
from .base import BaseUpstreamProvider
from .completion_cap import rejects_max_tokens
from .image_catalog import attach_image_books, openai_image_book

if TYPE_CHECKING:
    from ..core.db import UpstreamProviderRow


class OpenAIUpstreamProvider(BaseUpstreamProvider):
    """Upstream provider specifically configured for OpenAI API."""

    provider_type = "openai"
    reads_max_completion_tokens = True
    default_base_url = "https://api.openai.com/v1"
    platform_url = "https://platform.openai.com/api-keys"
    supports_decisions = True

    def __init__(self, api_key: str, provider_fee: float = 1.01):
        super().__init__(
            base_url=self.default_base_url, api_key=api_key, provider_fee=provider_fee
        )

    @classmethod
    def _build_from_row(
        cls, provider_row: "UpstreamProviderRow"
    ) -> "OpenAIUpstreamProvider":
        return cls(
            api_key=provider_row.api_key,
            provider_fee=provider_row.provider_fee,
        )

    @classmethod
    def get_provider_metadata(cls) -> dict[str, object]:
        return {
            "id": cls.provider_type,
            "name": "OpenAI",
            "default_base_url": cls.default_base_url,
            "fixed_base_url": True,
            "platform_url": cls.platform_url,
        }

    def transform_model_name(self, model_id: str) -> str:
        """Strip 'openai/' prefix for OpenAI API compatibility."""
        return model_id.removeprefix("openai/")

    def prepare_request_body(
        self,
        body: bytes | None,
        model_obj: Model,
        include_stream_usage: bool = False,
    ) -> bytes | None:
        body = super().prepare_request_body(body, model_obj, include_stream_usage)
        if not body:
            return body
        try:
            data = json.loads(body)
        except ValueError:
            return body
        if not isinstance(data, dict) or "messages" not in data:
            return body
        changed = self._pin_standard_tier(data)
        # Reasoning models 400 on max_tokens; renaming up front saves the
        # reject-and-retry round trip. Names litellm doesn't know yet still
        # fall through to request_correction's reactive rename.
        if (
            "max_tokens" in data
            and "max_completion_tokens" not in data
            and rejects_max_tokens(self.transform_model_name(model_obj.id))
        ):
            data["max_completion_tokens"] = data.pop("max_tokens")
            changed = True
        return json.dumps(data).encode() if changed else body

    def prepare_responses_request_body(
        self, body: bytes | None, model_obj: Model
    ) -> bytes | None:
        body = super().prepare_responses_request_body(body, model_obj)
        if not body:
            return body
        try:
            data = json.loads(body)
        except ValueError:
            return body
        if isinstance(data, dict) and self._pin_standard_tier(data):
            return json.dumps(data).encode()
        return body

    def adapt_messages_request(self, body: dict, model_obj: Model) -> str:
        suffix = super().adapt_messages_request(body, model_obj)
        self._pin_standard_tier(body)
        return suffix

    @staticmethod
    def _pin_standard_tier(data: dict) -> bool:
        """Ask for standard processing unless the client chose a tier.

        ``auto``, also OpenAI's default, runs the tier set in the operator's
        project, which can cost more than the client asked for and was held for.
        """
        if data.get("service_tier", "auto") != "auto":
            return False
        data["service_tier"] = "default"
        return True

    async def fetch_models(self) -> list[Model]:
        """Fetch OpenAI models from OpenRouter API filtered by openai source.

        GPT Image models are metered in image output tokens, which the
        images API reports in ``usage``; their book carries that rate and
        the documented per-image estimates for the reservation.
        """
        models_data = await async_fetch_openrouter_models(source_filter="openai")
        books = {}
        for entry in models_data:
            pricing = entry.get("pricing")
            book = (
                openai_image_book(str(entry.get("id", "")), pricing)
                if isinstance(pricing, dict)
                else None
            )
            if book is not None:
                books[str(entry["id"])] = book
        models = [Model(**model) for model in models_data]  # type: ignore
        return attach_image_books(models, books, source="OpenAI")
