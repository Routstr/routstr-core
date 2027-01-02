import asyncio
import hashlib
import json
import math
from contextlib import contextmanager
from contextvars import ContextVar
from io import BytesIO
from itertools import islice
from typing import TYPE_CHECKING, Any, Iterator

import httpx
from fastapi import HTTPException, Response
from fastapi.requests import Request
from PIL import Image
from sqlmodel.ext.asyncio.session import AsyncSession

from ..core import get_logger
from ..core.error_scope import (
    ERROR_SCOPE_HEADER,
    ERROR_SCOPE_NODE,
    ERROR_SCOPE_UPSTREAM,
    client_code_for_upstream_error,
    client_status_for_upstream_error,
    upstream_status_details,
)
from ..core.errors import build_payment_required_error
from ..core.exceptions import UpstreamError
from ..core.lifecycle import request_lifetime
from ..core.redaction import redact_org_ids
from ..core.settings import settings
from ..net_guard import validated_fetch_target as _validated_fetch_target
from ..wallet import (
    UntrustedSourceMintError,
    classify_redemption_error,
    deserialize_token_from_string,
    is_trusted_source_mint,
)
from .image_pricing import image_reservation_msats
from .inline_images import inline_pictures, picture_size
from .responses_input import (
    FILE_ID_URL_PREFIX,
    count_input_images,
    input_image_part_to_image_url,
    responses_input_to_messages,
)
from .usage_multipliers import (
    pricing_dimensions,
    sanitize_request_service_tier,
    usage_multiplier,
)
from .vision_tokens import tile_tokens, vision_tokens

if TYPE_CHECKING:
    from ..upstream.base import BaseUpstreamProvider

logger = get_logger(__name__)

# A completion cap's spellings, and the ones each text endpoint reads. An
# upstream drops a spelling its API does not have (OpenRouter ignores fields
# it does not know), so a cap only bounds it when the upstream reads one.
# On chat, ``max_completion_tokens`` counts only for an upstream that reads it
# (``reads_max_completion_tokens``) or gets it as ``max_tokens``
# (``translates_completion_cap``): Ollama, DeepSeek and others read only that.
_COMPLETION_CAP_FIELDS = ("max_tokens", "max_completion_tokens", "max_output_tokens")
_ENDPOINT_CAP_FIELDS: dict[str, tuple[str, ...]] = {
    "chat/completions": ("max_tokens",),
    "completions": ("max_tokens",),
    "responses": ("max_output_tokens",),
    "messages": ("max_tokens",),
}


def is_valid_completion_cap(cap: object) -> bool:
    """A positive 64-bit integer; no upstream takes a larger count."""
    return type(cap) is int and 0 < cap < 2**63


def check_token_balance(
    headers: dict, body: dict, max_cost_for_model: int, *, pricing: dict | None = None
) -> int | None:
    if x_cashu := headers.get("x-cashu", None):
        cashu_token = x_cashu
        logger.debug(
            "Using X-Cashu token",
            extra={
                "token_preview": cashu_token[:20] + "..."
                if len(cashu_token) > 20
                else cashu_token
            },
        )
    elif auth := headers.get("authorization", None):
        logger.debug(
            "Skipping preflight token balance check for Authorization header",
            extra={
                "auth_preview": auth[:20] + "..." if len(auth) > 20 else auth,
            },
        )
        return None
    else:
        logger.error("No authentication token provided")
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Handle empty token
    if not cashu_token:
        logger.error("Empty token provided")
        raise HTTPException(
            status_code=401,
            detail={
                "error": {
                    "message": "API key or Cashu token required",
                    "type": "invalid_request_error",
                    "code": "missing_api_key",
                }
            },
        )

    # Handle regular API keys (sk-*)
    if cashu_token.startswith("sk-"):
        return None

    try:
        token_obj = deserialize_token_from_string(cashu_token)
    except Exception:
        # Invalid token format - let the auth system handle it
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token format",
        )

    if not is_trusted_source_mint(token_obj.mint):
        classified = classify_redemption_error(
            UntrustedSourceMintError(f"Untrusted source mint: {token_obj.mint}")
        )
        assert classified is not None
        error_type, status_code, message, error_code = classified
        raise HTTPException(
            status_code=status_code,
            detail={
                "error": {"message": message, "type": error_type, "code": error_code}
            },
        )

    amount_msat = (
        token_obj.amount if token_obj.unit == "msat" else token_obj.amount * 1000
    )

    if max_cost_for_model > amount_msat:
        raise HTTPException(
            status_code=402,
            detail={
                **build_payment_required_error(
                    code="minimum_balance_required",
                    message="Insufficient balance",
                    required_msats=max_cost_for_model,
                    balance_msats=amount_msat,
                    model=body.get("model", "unknown"),
                    pricing=pricing,
                ),
                "reason": "Insufficient balance",
                "amount_required_msat": max_cost_for_model,
                "model": body.get("model", "unknown"),
                "type": "minimum_balance_required",
            },
        )

    return amount_msat


async def get_max_cost_for_model(
    model: str,
    session: AsyncSession,
    model_obj: Any | None = None,
) -> int:
    """Get the maximum cost for a specific model from providers with overrides."""
    logger.debug(
        "Getting max cost for model",
        extra={
            "model": model,
            "fixed_pricing": settings.fixed_pricing,
        },
    )

    if settings.fixed_pricing:
        default_cost_msats = settings.fixed_cost_per_request * 1000
        logger.debug(
            "Using fixed cost pricing",
            extra={"cost_msats": default_cost_msats, "model": model},
        )
        return max(settings.min_request_msat, default_cost_msats)

    if not model_obj:
        from ..proxy import get_model_instance

        model_obj = get_model_instance(model)

    if not model_obj:
        fallback_msats = settings.fixed_cost_per_request * 1000
        logger.warning(
            "Model not found in providers or overrides",
            extra={
                "requested_model": model,
                "using_default_cost": fallback_msats,
            },
        )
        return max(settings.min_request_msat, fallback_msats)

    if model_obj.sats_pricing:
        try:
            max_cost = (
                model_obj.sats_pricing.max_cost
                * 1000
                * (1 - settings.tolerance_percentage / 100)
            )
            logger.debug(
                "Found model-specific max cost",
                extra={"model": model, "max_cost_msats": max_cost},
            )
            calculated_msats = int(max_cost)
            return max(settings.min_request_msat, calculated_msats)
        except Exception as e:
            logger.error(
                "Error calculating max cost from model pricing",
                extra={"model": model, "error": str(e)},
            )

    logger.warning(
        "Model pricing not found, using fixed cost",
        extra={
            "model": model,
            "default_cost_msats": settings.fixed_cost_per_request * 1000,
        },
    )
    return max(settings.min_request_msat, settings.fixed_cost_per_request * 1000)


# Dimensions, requested detail and whether the picture was inline.
_Image = tuple[tuple[int, int] | None, str, bool]


class RequestBodyEstimateCache:
    """Request-local memoization for candidate-independent body estimates."""

    def __init__(self, body: dict) -> None:
        self._body = body
        self._estimate_task: asyncio.Task[tuple[int, list[_Image]]] | None = None

    async def get(self, model: str) -> tuple[int, int]:
        if self._estimate_task is None:
            self._estimate_task = asyncio.create_task(
                _estimate_request_prompt_and_image_tokens(self._body)
            )
        text, pictures = await self._estimate_task
        images = sum(
            _image_tokens(model, picture, reserve=True) for picture in pictures
        )
        return text + images, images


_request_body_estimates: ContextVar[RequestBodyEstimateCache | None] = ContextVar(
    "request_body_estimates", default=None
)


@contextmanager
def use_request_body_estimates(
    estimates: RequestBodyEstimateCache,
) -> Iterator[None]:
    """Make request-local estimates available without changing call signatures."""
    token = _request_body_estimates.set(estimates)
    try:
        yield
    finally:
        _request_body_estimates.reset(token)


async def calculate_discounted_max_cost(
    max_cost_for_model: int,
    body: dict,
    model_obj: Any | None = None,
    path: str = "",
    *,
    pricing_trail: dict | None = None,
    upstream: "BaseUpstreamProvider | None" = None,
) -> int:
    """Calculate the discounted max cost for a request using model pricing when available.

    Completion discounts are trimmed from the largest declared cap among
    ``max_tokens``, ``max_completion_tokens`` and ``max_output_tokens``, when
    ``upstream`` reads one of those sent on this endpoint or is sent it under
    the name it reads.
    """

    def finish(required: int, adjusted: int | None = None) -> int:
        if pricing_trail is not None:
            pricing_trail["required_msats"] = required
            if adjusted is not None:
                pricing_trail["min_request_applied"] = (
                    pricing_trail.get("min_request_applied", False)
                    or adjusted < settings.min_request_msat
                )
        return required

    discounts = pricing_trail["discounts"] if pricing_trail is not None else {}
    if settings.fixed_pricing:
        return finish(max_cost_for_model)

    model = body.get("model", "unknown")

    endpoint = path.strip("/").removeprefix("v1/")
    # Settlement scales every token rate when the response reports fast mode,
    # US-only inference, or a paid service tier, so the hold scales by the
    # same factor up front.
    dimensions = pricing_dimensions(body)
    if (
        endpoint == "messages"
        and upstream is not None
        and not upstream.supports_anthropic_messages
    ):
        # Translating Messages to chat completions drops the tier.
        dimensions.pop("service_tier", None)
    elif upstream is not None:
        # A tier that is not forwarded is not billed either.
        sanitize_request_service_tier(
            dimensions, model_obj, upstream.reports_usd_cost
        )
    multiplier = usage_multiplier(
        getattr(model_obj, "usage_multipliers", None),
        dimensions,
        model,
        warn=False,
    )

    model_pricing = model_obj.sats_pricing if model_obj else None
    if not model_pricing:
        if multiplier != 1.0 and max_cost_for_model > 0:
            scaled = math.ceil(max_cost_for_model * multiplier)
            return finish(max(settings.min_request_msat, scaled), scaled)
        return finish(max_cost_for_model)

    image_reservation = image_reservation_msats(body, model_obj, path)
    if image_reservation is not None:
        if pricing_trail is not None:
            pricing_trail["min_request_applied"] = (
                image_reservation < settings.min_request_msat
            )
        discounts["image_reservation_msats"] = image_reservation
        return finish(
            max(settings.min_request_msat, image_reservation), image_reservation
        )

    tol = settings.tolerance_percentage
    tol_factor = max(0.0, 1 - float(tol) / 100.0)

    max_prompt_allowed_sats = model_pricing.max_prompt_cost * tol_factor
    max_completion_allowed_sats = model_pricing.max_completion_cost * tol_factor

    if model_obj:
        prompt_token_limit: int | None = None
        if model_obj.top_provider and (
            model_obj.top_provider.context_length
            or model_obj.top_provider.max_completion_tokens
        ):
            cl = model_obj.top_provider.context_length
            mct = model_obj.top_provider.max_completion_tokens
            if cl and mct:
                prompt_token_limit = max(0, cl - mct)
            elif cl:
                prompt_token_limit = cl
            elif mct:
                prompt_token_limit = 0
        elif model_obj.context_length:
            prompt_token_limit = model_obj.context_length

        if prompt_token_limit is not None:
            max_prompt_allowed_sats = (
                prompt_token_limit * model_pricing.prompt * tol_factor
            )

    adjusted = max_cost_for_model

    # Prompt and image estimates depend only on the provider-bound request body.
    # Candidate pricing remains below, but remote image fetches must share the
    # proxy request's single fetch budget rather than restarting per candidate.
    request_estimates = _request_body_estimates.get()
    if request_estimates is None:
        request_estimates = RequestBodyEstimateCache(body)
    forwarded = getattr(model_obj, "forwarded_model_id", None) or getattr(
        model_obj, "id", None
    )
    prompt_tokens, image_tokens = await request_estimates.get(
        forwarded if isinstance(forwarded, str) else str(model)
    )
    if image_tokens > 0:
        logger.debug(
            "Found images in request",
            extra={
                "model": model,
                "image_tokens": image_tokens,
            },
        )

    discounts.update(
        prompt_tokens_estimated=prompt_tokens,
        image_tokens_estimated=image_tokens,
        prompt_delta_msats=0,
        completion_delta_msats=0,
    )
    if prompt_tokens > 0:
        estimated_prompt_delta_sats = (
            max_prompt_allowed_sats - prompt_tokens * model_pricing.prompt
        )
        if estimated_prompt_delta_sats > 0:
            delta = math.floor(estimated_prompt_delta_sats * 1000)
            discounts["prompt_delta_msats"] = delta
            adjusted = adjusted - delta
        elif estimated_prompt_delta_sats < 0 and batched_prompt_count(body, path) > 1:
            # The prompt ceiling bounds one prompt by the context window, but a
            # batch sends every prompt separately and the upstream bills them
            # all. Hold the whole estimate so the batch cannot overrun it.
            delta = math.floor(estimated_prompt_delta_sats * 1000)
            discounts["prompt_delta_msats"] = delta
            adjusted = adjusted - delta

    # Completion caps arrive under several names: ``max_tokens`` (legacy
    # chat), ``max_completion_tokens`` (modern chat) and ``max_output_tokens``
    # (Responses API). When a request declares more than one, reserve against
    # the largest: upstream precedence between the fields varies by provider,
    # so the smaller cap may not be honored and the reservation must never
    # under-cover what the upstream could bill. For the same reason a cap
    # counts only when the upstream reads one of the names sent and every
    # value is a positive 64-bit integer (no upstream takes a larger count).
    read_fields = _ENDPOINT_CAP_FIELDS.get(endpoint, ())
    translated = False
    if endpoint == "chat/completions" and upstream is not None and model_obj:
        translated = upstream.translates_completion_cap(body, model_obj)
        if translated or upstream.reads_max_completion_tokens:
            read_fields += ("max_completion_tokens",)
    caps = [body[f] for f in _COMPLETION_CAP_FIELDS if body.get(f) is not None]
    valid = [cap for cap in caps if is_valid_completion_cap(cap)]
    read = any(body.get(f) is not None for f in read_fields)
    max_tokens_int = max(valid) if read and len(valid) == len(caps) else None

    discounts["completion_cap_used"] = max_tokens_int
    if max_tokens_int is not None:
        completion_sats = max_tokens_int * model_pricing.completion
        delta = max(
            0, math.floor((max_completion_allowed_sats - completion_sats) * 1000)
        )
        top_provider = model_obj.top_provider if model_obj else None
        limit = top_provider.max_completion_tokens if top_provider else None
        if translated or not limit:
            prompt_sats = prompt_tokens * model_pricing.prompt
            if limit and limit > 0:
                completion_sats = min(max_tokens_int, limit) * model_pricing.completion
            else:
                # Both discounts draw on one context. Even the prompt discount
                # alone can spend the answer's share at similar token rates.
                prompt_sats = min(prompt_sats, model_pricing.max_prompt_cost)
            floor = math.ceil((prompt_sats + completion_sats) * 1000)
            if not limit and floor > adjusted:
                adjusted = min(max_cost_for_model, floor)
                discounts["prompt_delta_msats"] = max_cost_for_model - adjusted
            delta = min(delta, max(0, adjusted - floor))
        discounts["completion_delta_msats"] = delta
        adjusted -= delta

    # ``n`` and ``best_of`` make the upstream generate (and bill) one completion
    # per choice. Legacy /completions additionally generates that set once for
    # every prompt in a prompt batch.
    choices = generated_completion_count(body, path)
    discounts["completion_choices"] = choices
    discounts["completion_prompt_count"] = legacy_completion_prompt_count(body, path)
    if choices > 1:
        per_choice_sats = max_completion_allowed_sats
        if max_tokens_int is not None:
            per_choice_sats = min(
                per_choice_sats, max(0, max_tokens_int) * model_pricing.completion
            )
        adjusted += math.ceil((choices - 1) * per_choice_sats * 1000)

    if multiplier != 1.0 and adjusted > 0:
        adjusted = math.ceil(adjusted * multiplier)

    # Searches are billed per request on top of tokens, so the token ceiling
    # alone lets a low balance run searches whose charge is then written off.
    web_searches = reserved_web_searches(body)
    if web_searches and model_pricing.web_search > 0:
        adjusted += math.ceil(
            web_searches * model_pricing.web_search * 1000 * tol_factor
        )

    logger.debug(
        "Discounted max cost computed",
        extra={
            "model": model,
            "original_msats": max_cost_for_model,
            "adjusted_msats": adjusted,
            "tolerance_pct": tol,
        },
    )

    return finish(max(settings.min_request_msat, adjusted), adjusted)


def tool_choice_disables_tools(tool_choice: object) -> bool:
    return tool_choice == "none" or (
        isinstance(tool_choice, dict) and tool_choice.get("type") == "none"
    )


def reserved_web_searches(body: dict) -> int:
    """Searches a request's web_search tools may run, for the reservation.

    When tools are enabled, a tool without a valid ``max_uses`` counts as
    ``web_search_default_max_uses`` because it is uncapped upstream.
    """
    if tool_choice_disables_tools(body.get("tool_choice")):
        return 0
    tools = body.get("tools")
    if not isinstance(tools, list):
        return 0
    total = 0
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_type = tool.get("type")
        if not (
            (isinstance(tool_type, str) and tool_type.startswith("web_search"))
            or tool.get("name") == "web_search"
        ):
            continue
        max_uses = tool.get("max_uses")
        if (
            isinstance(max_uses, int)
            and not isinstance(max_uses, bool)
            and max_uses > 0
        ):
            total += max_uses
        else:
            total += settings.web_search_default_max_uses
    return total


# Far above anything fundable; keeps float hold arithmetic finite for absurd ``n``.
MAX_COMPLETION_CHOICES = 2**20


def completion_choice_count(body: dict) -> int:
    """Number of completions the upstream may generate: the larger of ``n`` and ``best_of``."""
    count = 1
    for field in ("n", "best_of"):
        raw = body.get(field)
        if raw is None:
            continue
        try:
            # Round fractional values up so the hold never under-reserves.
            value = math.ceil(raw) if isinstance(raw, float) else int(raw)
            count = max(count, value)
        except (TypeError, ValueError, OverflowError):
            continue
    return min(count, MAX_COMPLETION_CHOICES)


def legacy_completion_prompt_count(body: dict, path: str) -> int:
    """Prompt count for legacy /completions, where prompt arrays may be batches."""
    canonical_path = path.strip("/")
    if canonical_path.startswith("v1/"):
        canonical_path = canonical_path[3:]
    if canonical_path != "completions":
        return 1

    return _prompt_batch_size(body.get("prompt"))


def _prompt_batch_size(prompt: object) -> int:
    """Items in a prompt array: a flat token-ID array is one prompt."""
    if not isinstance(prompt, list) or not prompt:
        return 1
    if all(isinstance(token, int) and not isinstance(token, bool) for token in prompt):
        return 1
    if all(isinstance(item, (str, list)) for item in prompt):
        return len(prompt)
    return 1


def batched_prompt_count(body: dict, path: str) -> int:
    """Prompts a request sends separately: legacy /completions ``prompt`` or
    /embeddings ``input`` arrays. Each fits the context window on its own, so
    together they can exceed the single-prompt ceiling."""
    endpoint = path.strip("/").removeprefix("v1/")
    if endpoint == "completions":
        return _prompt_batch_size(body.get("prompt"))
    if endpoint == "embeddings":
        return _prompt_batch_size(body.get("input"))
    return 1


def generated_completion_count(body: dict, path: str) -> int:
    """Total generated completions after choice and legacy prompt multiplicity."""
    return completion_choice_count(body) * legacy_completion_prompt_count(body, path)


def estimate_tokens(messages: list) -> int:
    """Estimate tokens for text content, excluding image_url fields."""
    total = 0
    for msg in messages:
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str):
                total += len(content)
            elif isinstance(content, list):
                total += sum(
                    len(item.get("text", ""))
                    for item in content
                    if isinstance(item, dict) and item.get("type") == "text"
                )
    return total // 3


def _sum_string_chars(node: Any) -> int:
    """Recursively sum the length of every string in the tree, keys included.

    Nothing is excluded. Keys count because JSON-schema property names are
    forwarded to the provider, and no exclusion rule can be trusted here: every
    part of the body is caller-controlled, so any carve-out (by key name or by
    value shape) is a place to hide prompt weight for free.
    """
    if isinstance(node, str):
        return len(node)
    if isinstance(node, dict):
        return sum(
            len(str(key)) + _sum_string_chars(value) for key, value in node.items()
        )
    if isinstance(node, list):
        return sum(_sum_string_chars(item) for item in node)
    return 0


def _count_prompt_token_ids(node: Any) -> int:
    if isinstance(node, int) and not isinstance(node, bool):
        return 1
    if isinstance(node, list):
        return sum(_count_prompt_token_ids(item) for item in node)
    return 0


_MAX_MEASURED_PICTURES = 1000


def _measure_prompt(body: dict) -> tuple[int, list[_Image], int]:
    """Keep every string in the text estimate except a measured inline picture."""
    chars = _sum_string_chars(body)
    pictures: list[_Image] = []
    lifetime = request_lifetime.get()
    sizes = lifetime.picture_sizes if lifetime else {}
    for data, detail in islice(inline_pictures(body), _MAX_MEASURED_PICTURES):
        # Avoid keeping another copy of a large request alive during streaming.
        if not data.isascii():
            continue
        key = hashlib.sha256(data.encode()).digest()
        if key not in sizes:
            if len(sizes) >= _MAX_MEASURED_PICTURES:
                continue
            sizes[key] = picture_size(data)
        size = sizes[key]
        if size is not None:
            chars -= len(data)
            pictures.append((size, detail, True))
    ids = _count_prompt_token_ids(body.get("prompt")) + _count_prompt_token_ids(
        body.get("input")
    )
    return chars // 3 + ids, pictures, _MAX_MEASURED_PICTURES - len(sizes)


def _image_tokens(model: str, picture: _Image, *, reserve: bool) -> int:
    size, detail, inline = picture
    known = vision_tokens(model, size, detail)
    if known is not None:
        return known
    if size is None:
        return _worst_case_image_tokens(detail)
    if not inline:
        return _calculate_image_tokens(*size, detail)
    # Keep the existing cross-provider allowance only for unknown model holds.
    patches = _calculate_original_image_tokens(*size)
    if reserve and detail != "original":
        patches += _calculate_image_tokens(*size, detail)
    return patches


def estimate_prompt_tokens(body: dict, model: str | None = None) -> int:
    """Estimate usage without the extra allowance used for authorization."""
    text, pictures, _ = _measure_prompt(body)
    name = model or str(body.get("model", ""))
    return text + sum(
        _image_tokens(name, picture, reserve=False) for picture in pictures
    )


async def _estimate_request_prompt_and_image_tokens(
    body: dict,
) -> tuple[int, list[_Image]]:
    """Measure once, then price separately for each candidate upstream."""
    text, pictures, remaining = _measure_prompt(body)
    messages = body.get("messages")
    remote_messages = list(messages) if isinstance(messages, list) else []
    input_data = body.get("input")
    if isinstance(input_data, list):
        converted = responses_input_to_messages(input_data)
        if converted is None:
            pictures.extend(
                [(None, "original", False)]
                * count_input_images(input_data, include_inline=False)
            )
        else:
            remote_messages.extend(converted)
    pictures.extend(
        await _message_images(
            remote_messages, include_inline=False, remaining=remaining
        )
    )
    return text, pictures


IMAGE_FETCH_TIMEOUT_SECONDS = 10.0
# Dimensions live in the header, so a prefix suffices and an endless body cannot
# pin memory.
IMAGE_FETCH_MAX_BYTES = 512 * 1024
# Fetches are sequential, so an unbounded URL list is a request-time amplifier.
IMAGE_FETCH_MAX_PER_REQUEST = 8


def _get_image_dimensions(image_data: bytes) -> tuple[int, int]:
    """Extract image dimensions from image bytes."""
    try:
        img = Image.open(BytesIO(image_data))
        return img.size
    except Exception as e:
        logger.warning(
            "Failed to get image dimensions, using default",
            extra={"error": str(e)},
        )
        return (512, 512)


async def _fetch_image_from_url(url: str) -> bytes | None:
    """Fetch the leading bytes of an image, enough to read its dimensions."""
    try:
        target, host_header = await _validated_fetch_target(url)
        async with httpx.AsyncClient(
            timeout=IMAGE_FETCH_TIMEOUT_SECONDS, follow_redirects=False
        ) as client:
            async with client.stream(
                "GET", target, headers={"Host": host_header}
            ) as response:
                response.raise_for_status()
                chunks: list[bytes] = []
                downloaded = 0
                async for chunk in response.aiter_bytes():
                    chunks.append(chunk)
                    downloaded += len(chunk)
                    if downloaded >= IMAGE_FETCH_MAX_BYTES:
                        break
                return b"".join(chunks)[:IMAGE_FETCH_MAX_BYTES]
    except Exception as e:
        logger.warning(
            "Failed to fetch image from URL",
            extra={"error": str(e), "url": url[:100]},
        )
        return None


# Patch-based image pricing (OpenAI ``detail: "original"``): the image is
# covered with 32x32px patches and billed as ceil(patches * multiplier)
# tokens, with no 512px-tile downscaling. The API rejects images above
# 30,000 patches, so at the 1.2x multiplier documented for the
# original-capable model families (gpt-5.4/5.5/5.6) the worst case a
# single image can bill is 36,000 tokens.
_IMAGE_PATCH_PX = 32
_MAX_IMAGE_PATCHES = 30_000
_MAX_ORIGINAL_IMAGE_TOKENS = (_MAX_IMAGE_PATCHES * 6 + 4) // 5  # 36,000


def _calculate_original_image_tokens(width: int, height: int) -> int:
    """Estimate tokens for an image billed at ``detail: "original"``.

    Patch-based models cover the image with 32x32px patches and bill
    ``ceil(patches * 1.2)`` tokens. The estimate is bounded by the
    30,000-patch rejection limit, which is more conservative than the
    per-model resizing patch budgets (e.g. 10,000 patches on gpt-5.4/5.5)
    so it never under-reserves.
    """
    patches = ((width + _IMAGE_PATCH_PX - 1) // _IMAGE_PATCH_PX) * (
        (height + _IMAGE_PATCH_PX - 1) // _IMAGE_PATCH_PX
    )
    bounded = min(patches, _MAX_IMAGE_PATCHES)
    return (bounded * 6 + 4) // 5  # ceil(bounded * 1.2) in exact integer math


def _calculate_image_tokens(width: int, height: int, detail: str = "auto") -> int:
    """Calculate image tokens based on OpenAI's vision pricing.

    For low detail: 85 tokens
    For high detail/auto: 85 base tokens + 170 tokens per 512px tile
    For original detail: patch-based pricing at the original resolution
    """
    if detail == "original":
        return _calculate_original_image_tokens(width, height)
    return tile_tokens(width, height, detail, 85, 170)


async def estimate_image_tokens_in_messages(messages: list) -> int:
    """Estimate total tokens for all images in messages.

    Supports both base64 encoded images and image URLs.
    """
    pictures = await _message_images(messages, include_inline=True)
    return sum(_image_tokens("", picture, reserve=True) for picture in pictures)


async def _message_images(
    messages: list, *, include_inline: bool, remaining: int = _MAX_MEASURED_PICTURES
) -> list[_Image]:
    pictures: list[_Image] = []
    fetches = 0

    for message in messages:
        if not isinstance(message, dict):
            continue

        content = message.get("content")
        if not content:
            continue

        if isinstance(content, str):
            continue

        if not isinstance(content, list):
            continue

        for content_item in content:
            if not isinstance(content_item, dict):
                continue

            content_type = content_item.get("type")
            if content_type == "input_image":
                content_item = input_image_part_to_image_url(content_item)
            elif content_type != "image_url":
                continue

            image_url_data = content_item.get("image_url")
            if not image_url_data:
                continue

            if isinstance(image_url_data, str):
                url = image_url_data
                detail = "auto"
            elif isinstance(image_url_data, dict):
                url = image_url_data.get("url", "")
                detail = image_url_data.get("detail") or "auto"
            else:
                continue

            if not isinstance(url, str) or not url:
                continue

            size = None
            if url.startswith("data:"):
                if not include_inline:
                    continue
                if remaining > 0:
                    remaining -= 1
                    size = picture_size(url)
            elif (
                remaining > 0
                and not url.startswith(FILE_ID_URL_PREFIX)
                and fetches < IMAGE_FETCH_MAX_PER_REQUEST
            ):
                fetches += 1
                raw = await _fetch_image_from_url(url)
                if raw:
                    remaining -= 1
                    try:
                        with Image.open(BytesIO(raw)) as image:
                            size = image.size
                    except Exception as exc:
                        logger.warning(
                            "Failed to read image dimensions", extra={"error": str(exc)}
                        )
            pictures.append((size, detail, False))
    return pictures


def _worst_case_image_tokens(detail: str) -> int:
    """Dimensions unknown: reserve the most ``detail`` can bill."""
    if detail == "original":
        return _MAX_ORIGINAL_IMAGE_TOKENS
    return _calculate_image_tokens(2048, 2048, detail)


def create_error_response(
    error_type: str,
    message: str,
    status_code: int,
    request: Request,
    token: str | None = None,
    code: str | int | None = None,
    details: dict[str, object] | None = None,
    error_scope: str | None = None,
) -> Response:
    """Create a standardized error response.

    ``code`` is a stable, machine-readable classification (e.g.
    ``UPSTREAM_RATE_LIMIT``); when omitted it defaults to the HTTP status code
    for backwards compatibility. ``details`` carries optional structured,
    redaction-safe context. ``error_scope`` is sent as the
    :data:`ERROR_SCOPE_HEADER` response header.
    """
    error_obj: dict[str, object] = {
        "message": redact_org_ids(message),
        "type": error_type,
        "code": code if code is not None else status_code,
    }
    if details is not None:
        error_obj["details"] = details
    headers: dict[str, str] = {}
    if token:
        headers["X-Cashu"] = token
    if error_scope is not None:
        headers[ERROR_SCOPE_HEADER] = error_scope
    return Response(
        content=json.dumps(
            {
                "error": error_obj,
                "request_id": getattr(request.state, "request_id", "unknown"),
            }
        ),
        status_code=status_code,
        media_type="application/json",
        headers=headers,
    )


def create_upstream_error_response(
    error: UpstreamError,
    request: Request,
    fallback_status: int = 502,
) -> Response:
    """Build an error response from an :class:`UpstreamError`.

    Upstream-scoped errors are mapped via :mod:`routstr.core.error_scope`;
    node-scoped errors keep their own status.
    """
    status_code = error.status_code or fallback_status
    code = getattr(error, "code", None)
    details = getattr(error, "details", None)
    if getattr(error, "scope", ERROR_SCOPE_UPSTREAM) == ERROR_SCOPE_NODE:
        return create_error_response(
            "upstream_error",
            str(error),
            status_code,
            request=request,
            code=code,
            details=details,
        )
    return create_error_response(
        "upstream_error",
        str(error),
        client_status_for_upstream_error(status_code, code),
        request=request,
        code=client_code_for_upstream_error(status_code, code),
        details=upstream_status_details(details, status_code),
        error_scope=ERROR_SCOPE_UPSTREAM,
    )
