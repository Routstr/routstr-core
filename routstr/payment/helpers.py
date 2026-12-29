import asyncio
import base64
import json
import math
from contextlib import contextmanager
from contextvars import ContextVar
from io import BytesIO
from itertools import chain, islice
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
from .responses_input import (
    FILE_ID_URL_PREFIX,
    count_input_images,
    input_image_part_to_image_url,
    responses_input_to_messages,
)
from .usage_multipliers import pricing_dimensions, usage_multiplier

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


_Picture = tuple[int, int, str]  # width, height, detail


class RequestBodyEstimateCache:
    """Share image reads across candidates, not their model-specific prices."""

    def __init__(self, body: dict) -> None:
        self._body = body
        self._estimate_task: asyncio.Task[tuple[int, int, list[_Picture]]] | None = None

    async def get(self, model: str) -> tuple[int, int]:
        if self._estimate_task is None:
            self._estimate_task = asyncio.create_task(
                _estimate_request_prompt_and_image_tokens(self._body)
            )
        text, images, pictures = await self._estimate_task
        images += sum(_picture_tokens(pic, model, reserve=True) for pic in pictures)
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

    model_pricing = model_obj.sats_pricing if model_obj else None
    if not model_pricing:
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

    request_estimates = _request_body_estimates.get()
    if request_estimates is None:
        request_estimates = RequestBodyEstimateCache(body)
    serving_model = getattr(model_obj, "forwarded_model_id", None) or getattr(
        model_obj, "id", None
    )
    prompt_tokens, image_tokens = await request_estimates.get(
        serving_model if isinstance(serving_model, str) else model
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

    # Completion caps arrive under several names: ``max_tokens`` (legacy
    # chat), ``max_completion_tokens`` (modern chat) and ``max_output_tokens``
    # (Responses API). When a request declares more than one, reserve against
    # the largest: upstream precedence between the fields varies by provider,
    # so the smaller cap may not be honored and the reservation must never
    # under-cover what the upstream could bill. For the same reason a cap
    # counts only when the upstream reads one of the names sent and every
    # value is a positive 64-bit integer (no upstream takes a larger count).
    endpoint = path.strip("/").removeprefix("v1/")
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
        estimated_completion_delta_sats = (
            max_completion_allowed_sats - max_tokens_int * model_pricing.completion
        )
        if estimated_completion_delta_sats > 0:
            delta = math.floor(estimated_completion_delta_sats * 1000)
            top_provider = model_obj.top_provider if model_obj else None
            limit = top_provider.max_completion_tokens if top_provider else None
            if translated or not limit:
                # Without a published output limit both discounts are taken off
                # one shared context, so together they can remove more than the
                # request may cost. Keep its worst case.
                prompt_sats = prompt_tokens * model_pricing.prompt
                output = max_tokens_int
                if limit and limit > 0:
                    output = min(output, limit)
                else:
                    # A file counts as text here, often more than the context.
                    prompt_sats = min(prompt_sats, model_pricing.max_prompt_cost)
                worst_case_sats = prompt_sats + output * model_pricing.completion
                delta = max(0, min(delta, adjusted - math.ceil(worst_case_sats * 1000)))
            discounts["completion_delta_msats"] = delta
            adjusted = adjusted - delta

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

    # Settlement scales every token rate when the response reports fast mode
    # or US-only inference, so the hold scales by the same factor up front.
    multiplier = usage_multiplier(
        getattr(model_obj, "usage_multipliers", None),
        pricing_dimensions(body),
        model,
        warn=False,
    )
    if multiplier != 1.0:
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

    prompt = body.get("prompt")
    if not isinstance(prompt, list) or not prompt:
        return 1
    if all(isinstance(token, int) and not isinstance(token, bool) for token in prompt):
        return 1
    if all(isinstance(item, (str, list)) for item in prompt):
        return len(prompt)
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


_PICTURE_PARTS = ("image_url", "input_image", "image", "computer_screenshot")
# Each one is opened, before the key is checked. More of them count as text.
_MAX_MEASURED_PICTURES = 1000


def _inline_pictures(content: Any) -> Iterator[tuple[str, str]]:
    """Yield the picture data in chat, Messages and Responses content.

    Only from where providers read a picture, and only if it is declared as one.
    In a tool call or a tool definition, or declared as a document, the same data
    reaches the model as text.
    """
    for part in content if isinstance(content, list) else [content]:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in _PICTURE_PARTS:
            source = part.get("source" if kind == "image" else "image_url")
            detail = part.get("detail")
            if isinstance(source, dict):
                detail = detail or source.get("detail")
                if source.get("type") == "base64" and str(
                    source.get("media_type")
                ).startswith("image/"):
                    data = source.get("data")
                    if isinstance(data, str):
                        yield data, "original"
                    continue
                source = source.get("url")
            if isinstance(source, str) and source.startswith("data:image/"):
                yield source, detail or "auto"
        elif kind in ("message", "tool_result") or (kind is None and "role" in part):
            yield from _inline_pictures(part.get("content"))
        elif kind in ("function_call_output", "computer_call_output"):
            yield from _inline_pictures(part.get("output"))


def _prompt_parts(body: dict) -> tuple[int, list[_Picture]]:
    chars = _sum_string_chars(body)
    pictures = []
    inline = chain(
        _inline_pictures(body.get("messages")), _inline_pictures(body.get("input"))
    )
    for data, detail in islice(inline, _MAX_MEASURED_PICTURES):
        try:
            raw = base64.b64decode(data[data.find(",") + 1 :], validate=True)
            with Image.open(
                BytesIO(raw), formats=("PNG", "JPEG", "GIF", "WEBP")
            ) as picture:
                pictures.append((*picture.size, detail))
        except Exception:
            continue  # Unreadable pictures retain their full text weight.
        chars -= len(data)
    tokens = chars // 3 + _count_prompt_token_ids(body.get("prompt"))
    return tokens + _count_prompt_token_ids(body.get("input")), pictures


def _picture_tokens(pic: _Picture, model: str, *, reserve: bool = False) -> int:
    width, height, detail = pic
    if detail == "original":
        return _calculate_original_image_tokens(width, height)
    # OpenAI's tile-based models bill low detail at a fixed base, not by area.
    name = model.rsplit("/", 1)[-1] if isinstance(model, str) else ""
    if (
        name == "gpt-4o"
        or name.startswith("gpt-4o-")
        or name == "gpt-4.1"
        or name.startswith("gpt-4.1-20")
    ):
        base, tile = (2833, 5667) if name.startswith("gpt-4o-mini") else (85, 170)
        if detail == "low":
            return base
        scale = min(1.0, 2048 / max(width, height), 768 / min(width, height))
        columns = max(1, math.ceil(int(width * scale) / 512))
        rows = max(1, math.ceil(int(height * scale) / 512))
        return base + tile * columns * rows
    tokens = _calculate_original_image_tokens(width, height)
    # Keep the cross-provider tile allowance out of estimated settlement.
    if reserve:
        tokens += _calculate_image_tokens(width, height, detail)
    return tokens


def estimate_prompt_tokens(body: dict, model: str | None = None) -> int:
    text, pictures = _prompt_parts(body)
    name = model or body.get("model", "")
    return text + sum(_picture_tokens(pic, name) for pic in pictures)


async def _estimate_request_prompt_and_image_tokens(
    body: dict,
) -> tuple[int, int, list[_Picture]]:
    prompt_tokens, pictures = _prompt_parts(body)
    image_tokens = 0

    messages = body.get("messages")
    if isinstance(messages, list):
        image_tokens += await estimate_image_tokens_in_messages(
            messages, include_inline=False
        )

    input_data = body.get("input")
    if isinstance(input_data, list):
        converted = responses_input_to_messages(input_data)
        if converted is None:
            image_tokens += (
                count_input_images(input_data, include_inline=False)
                * _MAX_ORIGINAL_IMAGE_TOKENS
            )
        else:
            image_tokens += await estimate_image_tokens_in_messages(
                converted, include_inline=False
            )

    return prompt_tokens, image_tokens, pictures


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
    if detail == "low":
        return 85

    if detail == "original":
        return _calculate_original_image_tokens(width, height)

    if width > 2048 or height > 2048:
        aspect_ratio = width / height
        if width > height:
            width = 2048
            height = int(width / aspect_ratio)
        else:
            height = 2048
            width = int(height * aspect_ratio)

    if width > 768 or height > 768:
        aspect_ratio = width / height
        if width > height:
            width = 768
            height = int(width / aspect_ratio)
        else:
            height = 768
            width = int(height * aspect_ratio)

    tiles_width = (width + 511) // 512
    tiles_height = (height + 511) // 512
    num_tiles = tiles_width * tiles_height

    return 85 + (170 * num_tiles)


async def estimate_image_tokens_in_messages(
    messages: list, *, include_inline: bool = True
) -> int:
    """Estimate total tokens for all images in messages.

    Supports both base64 encoded images and image URLs.
    """
    total_image_tokens = 0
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

            if not url:
                continue

            if url.startswith("data:image/"):
                if include_inline:
                    total_image_tokens += _data_url_image_tokens(url, detail)
            elif url.startswith(FILE_ID_URL_PREFIX):
                total_image_tokens += _worst_case_image_tokens(detail)
            elif fetches >= IMAGE_FETCH_MAX_PER_REQUEST:
                logger.warning(
                    "Skipping image URL fetch above per-request limit",
                    extra={"url": url[:100], "limit": IMAGE_FETCH_MAX_PER_REQUEST},
                )
                total_image_tokens += _worst_case_image_tokens(detail)
            else:
                fetches += 1
                image_bytes_or_none = await _fetch_image_from_url(url)
                total_image_tokens += _image_bytes_tokens(
                    image_bytes_or_none, detail, source=url[:100]
                )

    return total_image_tokens


def _worst_case_image_tokens(detail: str) -> int:
    """Dimensions unknown: reserve the most ``detail`` can bill."""
    if detail == "original":
        return _MAX_ORIGINAL_IMAGE_TOKENS
    return _calculate_image_tokens(2048, 2048, detail)


def _data_url_image_tokens(url: str, detail: str) -> int:
    try:
        _, base64_data = url.split(",", 1)
        image_bytes = base64.b64decode(base64_data, validate=True)
    except Exception as e:
        logger.warning("Failed to decode base64 image", extra={"error": str(e)})
        return _worst_case_image_tokens(detail)
    return _image_bytes_tokens(image_bytes, detail, source="data-url")


def _image_bytes_tokens(image_bytes: bytes | None, detail: str, source: str) -> int:
    if not image_bytes:
        return _worst_case_image_tokens(detail)
    try:
        width, height = Image.open(BytesIO(image_bytes)).size
    except Exception as e:
        logger.warning(
            "Failed to read image dimensions",
            extra={"error": str(e), "source": source},
        )
        return _worst_case_image_tokens(detail)
    tokens = _calculate_image_tokens(width, height, detail)
    logger.debug(
        "Calculated image tokens",
        extra={
            "source": source,
            "width": width,
            "height": height,
            "detail": detail,
            "tokens": tokens,
        },
    )
    return tokens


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
