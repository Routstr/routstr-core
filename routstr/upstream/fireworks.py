import asyncio
from typing import TYPE_CHECKING

from ..core.logging import get_logger
from ..payment.models import Model
from ..payment.usage_multipliers import UsageMultipliers, litellm_tier_multipliers
from .base import BaseUpstreamProvider

if TYPE_CHECKING:
    from ..core.db import UpstreamProviderRow

logger = get_logger(__name__)

_FIREWORKS_PREFIX = "fireworks/"
# Fireworks lists priority at 1.25x or 1.5x standard for most models and does not
# say which in its catalog, so bill the higher one when LiteLLM has no price.
_PRIORITY_MULTIPLIER = 1.5
_FIREWORKS_MODELS_PREFIX = "accounts/fireworks/models/"


def _native_id_preference(native_id: str) -> int:
    """Rank Fireworks-owned models, then other accounts' models, then routers."""
    if "/routers/" in native_id:
        return 2
    if native_id.startswith(_FIREWORKS_MODELS_PREFIX):
        return 0
    return 1


class FireworksUpstreamProvider(BaseUpstreamProvider):
    """Upstream provider specifically configured for Fireworks.ai API."""

    provider_type = "fireworks"
    reads_max_completion_tokens = True
    default_base_url = "https://api.fireworks.ai/inference/v1"
    platform_url = "https://app.fireworks.ai/settings/users/api-keys"
    litellm_provider_prefix = "fireworks_ai/"

    def __init__(self, api_key: str, provider_fee: float = 1.01):
        super().__init__(
            base_url=self.default_base_url, api_key=api_key, provider_fee=provider_fee
        )
        self._native_model_names: dict[str, str] = {}

    @classmethod
    def _build_from_row(
        cls, provider_row: "UpstreamProviderRow"
    ) -> "FireworksUpstreamProvider":
        return cls(
            api_key=provider_row.api_key,
            provider_fee=provider_row.provider_fee,
        )

    @classmethod
    def get_provider_metadata(cls) -> dict[str, object]:
        return {
            "id": cls.provider_type,
            "name": "Fireworks",
            "default_base_url": cls.default_base_url,
            "fixed_base_url": True,
            "platform_url": cls.platform_url,
        }

    def default_usage_multipliers(self, model_id: str) -> UsageMultipliers:
        listed = litellm_tier_multipliers(
            f"{self.litellm_provider_prefix}{self.transform_model_name(model_id)}",
            "priority",
        )
        # A model multiplier covers every rate, so take the dearest one.
        return {
            "service_tier": {
                "priority": max(listed) if listed else _PRIORITY_MULTIPLIER
            }
        }

    def _restore_catalog_state(self, models: list[Model]) -> None:
        # Native discovery stores the exact Fireworks resource ID as the first alias.
        self._native_model_names = {
            model.id.lower(): model.alias_ids[0] for model in models if model.alias_ids
        }

    def _match_model(self, model_id: str, or_models: list[dict]) -> dict | None:
        """Match Fireworks resource IDs to OpenRouter models via trailing slug."""
        slug = model_id.rsplit("/", 1)[-1]
        if not slug:
            return None
        model_id_lower = model_id.lower()
        slug_lower = slug.lower()

        def _field_matches(value: object, target_lower: str) -> bool:
            if not isinstance(value, str) or not value:
                return False
            value_lower = value.lower()
            return (
                value_lower == target_lower
                or value_lower.rsplit("/", 1)[-1] == target_lower
            )

        targets = (
            (model_id_lower, slug_lower)
            if slug_lower != model_id_lower
            else (model_id_lower,)
        )
        for target in targets:
            match = next(
                (m for m in or_models if _field_matches(m.get("id"), target)),
                None,
            )
            if match is not None:
                return match
            match = next(
                (
                    m
                    for m in or_models
                    if _field_matches(m.get("canonical_slug"), target)
                ),
                None,
            )
            if match is not None:
                return match
        return None

    async def fetch_models(self) -> list[Model]:
        """Fetch Fireworks models, match OpenRouter pricing, and preserve native IDs."""
        try:
            or_models, provider_models_response = await asyncio.gather(
                self._fetch_openrouter_models(),
                self._fetch_provider_models(),
            )

            provider_model_ids = [
                mid
                for mid in self._parse_model_ids(provider_models_response)
                if isinstance(mid, str) and mid
            ]
            # When several resources share a trailing slug that resolves to the
            # same OpenRouter model, keep the first by this order.
            ordered_model_ids = sorted(provider_model_ids, key=_native_id_preference)

            found_models: list[Model] = []
            seen_model_ids: set[str] = set()
            not_found_models: list[str] = []

            for native_id in ordered_model_ids:
                or_model = self._match_model(native_id, or_models)
                if or_model:
                    try:
                        model = Model(**or_model)
                    except Exception as e:
                        logger.warning(
                            f"Failed to parse model {native_id}",
                            extra={"error": str(e), "error_type": type(e).__name__},
                        )
                        continue
                    if model.id in seen_model_ids:
                        continue
                    seen_model_ids.add(model.id)
                    slug = native_id.rsplit("/", 1)[-1]
                    model.alias_ids = [native_id, f"{_FIREWORKS_PREFIX}{slug}"]
                    model.usage_multipliers = self.default_usage_multipliers(native_id)
                    found_models.append(model)
                else:
                    not_found_models.append(native_id)

            if not_found_models:
                logger.debug(
                    f"({len(not_found_models)}/{len(provider_model_ids)}) unmatched models for {self.provider_type or self.base_url}",
                    extra={"not_found_models": not_found_models},
                )

            self._restore_catalog_state(found_models)
            return found_models

        except Exception as e:
            logger.error(
                f"Error fetching models for {self.provider_type or self.base_url}",
                extra={"error": str(e), "error_type": type(e).__name__},
            )
            return []

    def transform_model_name(self, model_id: str) -> str:
        """Strip leading 'fireworks/' prefix and map discovered IDs to native Fireworks IDs."""
        # OpenRouter lists some Fireworks-made models as "fireworks/<slug>", so
        # a discovered ID is looked up before the prefix is stripped.
        if native_id := self._native_model_names.get(model_id.lower()):
            return native_id
        stripped = model_id[len(_FIREWORKS_PREFIX) :]
        # A bare "fireworks/" has no model after the prefix; never send "".
        if model_id[: len(_FIREWORKS_PREFIX)].lower() == _FIREWORKS_PREFIX and stripped:
            model_id = stripped
        return self._native_model_names.get(model_id.lower(), model_id)
