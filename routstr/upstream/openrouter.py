import json
import math
from typing import TYPE_CHECKING

import httpx

from ..core.logging import get_logger
from ..payment.image_pricing import produces_images
from ..payment.models import Model, async_fetch_openrouter_models
from .base import BaseUpstreamProvider, _reported_provider
from .image_catalog import (
    attach_image_books,
    fetch_openrouter_image_books,
)
from .model_paths import public_provider_url

if TYPE_CHECKING:
    from ..core.db import UpstreamProviderRow

logger = get_logger(__name__)

_UNKNOWN_SUB_PROVIDER = "unknown"


def _carries_usage(payload: dict) -> bool:
    """Whether a payload holds usage, at top level or in the Anthropic
    ``message`` / Responses ``response`` envelope."""
    return any(
        isinstance(obj, dict) and isinstance(obj.get("usage"), dict)
        for obj in (payload, payload.get("message"), payload.get("response"))
    )


def _capped_at_listed_price(
    body: bytes | None, model: Model, provider_fee: float
) -> bytes | None:
    """Let OpenRouter serve a text request only from an endpoint priced within
    the model's listed price, keeping the client's own ``max_price`` where lower.
    A fee of 0 or less lists nothing to recover the seller's price from, and
    the node bills nothing for it, so the request goes out uncapped."""
    if not body or provider_fee <= 0 or produces_images(model):
        return body
    try:
        data = json.loads(body)
    except Exception:
        return body
    if not isinstance(data, dict):
        return body
    listed_usd = {
        "prompt": model.pricing.prompt * 1_000_000,
        "completion": model.pricing.completion * 1_000_000,
        "request": model.pricing.request,
        "image": model.pricing.image,
    }
    routing = data.get("provider")
    routing = dict(routing) if isinstance(routing, dict) else {}
    caps = routing.get("max_price")
    caps = dict(caps) if isinstance(caps, dict) else {}
    for field, usd in listed_usd.items():
        cap = math.ceil(usd / provider_fee * 1e9) / 1e9
        own = caps.get(field)
        if not isinstance(own, (int, float)) or isinstance(own, bool) or own > cap:
            caps[field] = cap
    routing["max_price"] = caps
    data["provider"] = routing
    return json.dumps(data).encode()


class OpenRouterUpstreamProvider(BaseUpstreamProvider):
    """Upstream provider specifically configured for OpenRouter API."""

    provider_type = "openrouter"
    reads_max_completion_tokens = True
    default_base_url = "https://openrouter.ai/api/v1"
    platform_url = "https://openrouter.ai/settings/keys"
    supports_anthropic_messages = True
    reports_usd_cost = True
    litellm_provider_prefix = "openrouter/"

    def _apply_provider_field(self, response_json: object) -> None:
        """Stamp the ``provider`` field for OpenRouter responses.

        OpenRouter is a router, not the real serving provider, so a bare
        ``"openrouter"`` value carries no useful information. Rules:

        - Real upstream sub-provider (e.g. ``"GMICloud"``) -> ``"openrouter:GMICloud"``.
        - Missing sub-provider, or one that merely echoes ``"openrouter"`` ->
          ``"openrouter:unknown"``: the router is still known even when the
          serving provider is not (e.g. the Responses API never reports it).
        - Idempotent: re-stamping never produces ``"openrouter:openrouter:..."``;
          the ``openrouter:`` prefix appears at most once.
        """
        if not isinstance(response_json, dict):
            return
        response_json["provider_url"] = public_provider_url(self.base_url)
        provider_type = (self.provider_type or "").strip()
        sub = _reported_provider(response_json) or ""
        # Strip any already-applied "openrouter:" prefixes (idempotency).
        prefix = f"{provider_type}:"
        while sub.lower().startswith(prefix.lower()):
            sub = sub[len(prefix) :].strip()
        # Already stamped as unknown on an earlier pass; keep it without
        # warning again.
        if sub.lower() == _UNKNOWN_SUB_PROVIDER:
            response_json["provider"] = f"{provider_type}:{_UNKNOWN_SUB_PROVIDER}"
            return
        # No real sub-provider, or it just echoes our own router name.
        if not sub or sub.lower() == provider_type.lower():
            # Warn only on the billed payload, not on every stream chunk.
            if _carries_usage(response_json):
                logger.warning(
                    "OpenRouter did not report the serving provider",
                    extra={
                        "model": response_json.get("model"),
                        "response_id": response_json.get("id"),
                    },
                )
            response_json["provider"] = f"{provider_type}:{_UNKNOWN_SUB_PROVIDER}"
            return
        response_json["provider"] = f"{provider_type}:{sub}"

    def __init__(self, api_key: str, provider_fee: float = 1.06):
        """Initialize OpenRouter provider with API key.

        Args:
            api_key: OpenRouter API key for authentication
            provider_fee: Provider fee multiplier (default 1.06 for 6% fee)
        """
        super().__init__(
            base_url=self.default_base_url, api_key=api_key, provider_fee=provider_fee
        )

    def normalize_request_path(self, path: str, model_obj: Model | None = None) -> str:
        path = super().normalize_request_path(path, model_obj)
        # OpenRouter documents only its native Images API, so map the
        # OpenAI-compatible route onto it instead of relying on an alias.
        return "images" if path == "images/generations" else path

    def prepare_request_body(
        self,
        body: bytes | None,
        model_obj: Model,
        include_stream_usage: bool = False,
    ) -> bytes | None:
        body = super().prepare_request_body(body, model_obj, include_stream_usage)
        if not body or not produces_images(model_obj):
            return _capped_at_listed_price(body, model_obj, self.provider_fee)
        # Pin the endpoint the request was quoted on. OpenRouter would
        # otherwise pick one with other prices, or re-route a failed
        # generation to another provider, buying twice for one settlement.
        try:
            data = json.loads(body)
        except Exception:
            return body
        if not isinstance(data, dict):
            return body
        book = model_obj.image_pricing
        tag = book.endpoint_tag if book is not None else None
        if tag:
            data["provider"] = {"only": [tag], "allow_fallbacks": False}
        else:
            routing = data.get("provider")
            routing = dict(routing) if isinstance(routing, dict) else {}
            routing["allow_fallbacks"] = False
            data["provider"] = routing
        return json.dumps(data).encode()

    def prepare_responses_request_body(
        self, body: bytes | None, model_obj: Model
    ) -> bytes | None:
        body = super().prepare_responses_request_body(body, model_obj)
        return _capped_at_listed_price(body, model_obj, self.provider_fee)

    @classmethod
    def _build_from_row(
        cls, provider_row: "UpstreamProviderRow"
    ) -> "OpenRouterUpstreamProvider":
        return cls(
            api_key=provider_row.api_key,
            provider_fee=provider_row.provider_fee,
        )

    @classmethod
    def get_provider_metadata(cls) -> dict[str, object]:
        return {
            "id": cls.provider_type,
            "name": "OpenRouter",
            "default_base_url": cls.default_base_url,
            "fixed_base_url": True,
            "platform_url": cls.platform_url,
            "can_show_balance": True,
        }

    async def fetch_models(self) -> list[Model]:
        """Fetch all OpenRouter models.

        Image models are priced from the Image API's per-endpoint billable
        lines. One with no endpoint whose prices bound a request, or whose
        listing is unavailable, has no book and is not listed; the response's
        ``usage.cost`` settles the charge on the endpoint it was pinned to.
        """
        models_data = await async_fetch_openrouter_models()
        models = [Model(**model) for model in models_data]  # type: ignore
        # manual alias for openai/text-embedding-ada-002 due to openrouter api bug
        for model in models:
            if model.id == "openai/text-embedding-ada-002":
                model.alias_ids = ["text-embedding-ada-002-v2"]
                break

        image_ids = [
            m.id for m in models if m.architecture.output_modalities == ["image"]
        ]
        books = await fetch_openrouter_image_books(
            image_ids, base_url=self.base_url, api_key=self.api_key
        )
        return attach_image_books(models, books, source="OpenRouter")

    async def get_balance(self) -> float | None:
        """Get the current account balance from OpenRouter.

        Returns:
            Float representing the balance amount (in credits/USD), or None if unavailable.
        """
        url = f"{self.base_url}/credits"
        headers = {"Authorization": f"Bearer {self.api_key}"}

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                data = response.json()

                credits_data = data.get("data", {})
                total_credits = float(credits_data.get("total_credits", 0.0))
                total_usage = float(credits_data.get("total_usage", 0.0))

                return total_credits - total_usage
        except Exception:
            return None
