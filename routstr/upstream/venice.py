from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import TYPE_CHECKING, Any, cast

import httpx

from ..core.exceptions import UpstreamError
from ..core.logging import get_logger
from ..payment.helpers import tool_choice_disables_tools
from ..payment.image_pricing import (
    ImagePriceTier,
    ImagePricing,
    ImageRequestRefused,
    requested_image_count,
    resolution_label,
)
from ..payment.models import Architecture, Model, Pricing, Reasoning, TopProvider
from . import messages_dispatch
from .base import BaseUpstreamProvider
from .reasoning_effort import EFFORT_RANK, apply_reasoning_effort
from .stream_ownership import aclose_if_needed

if TYPE_CHECKING:
    from ..core.db import UpstreamProviderRow

logger = get_logger(__name__)

# ``GET /models`` defaults to ``type=text``, which is why a Venice account
# configured as a generic upstream never sees the rest of its catalog.
_MODELS_TYPE_PARAM = "all"

# Families this proxy can both route and price. Audio, music and video are
# billed per clip or per second and return no usage object to settle against,
# so exposing them would hand out unpriced inference.
_SUPPORTED_TYPES = frozenset({"text", "image", "inpaint", "upscale", "embedding"})

_IMAGE_TYPES = frozenset({"image", "inpaint", "upscale"})

# Venice prices text in USD per million tokens; Routstr prices per token.
_USD_PER_MILLION = 1_000_000.0

_ARCHITECTURES: dict[str, tuple[str, list[str], list[str]]] = {
    "text": ("text->text", ["text"], ["text"]),
    "image": ("text->image", ["text"], ["image"]),
    "inpaint": ("text+image->image", ["text", "image"], ["image"]),
    "upscale": ("image->image", ["image"], ["image"]),
    "embedding": ("text->embedding", ["text"], ["embedding"]),
}

# Image options Venice bills as extra, unpublished credits.
_UNPRICED_IMAGE_OPTIONS = ("enhance_prompt", "enable_web_search")

# Venice's OpenAI-style images route makes one picture at the model's default
# tier: it takes no resolution and ignores quality. A model's price book is the
# native route's, so a request naming a priced tier or a batch is sent there
# and answered in the OpenAI shape.
_OPENAI_IMAGES_PATH = "images/generations"
_NATIVE_IMAGES_PATH = "image/generate"
_MAX_VARIANTS = 4
# OpenAI fields the native route takes in another form or not at all.
_OPENAI_IMAGE_FIELDS = frozenset(
    {
        "n",
        "size",
        "output_format",
        "background",
        "moderation",
        "output_compression",
        "quality",
        "response_format",
        "style",
        "user",
    }
)


def _is_openai_images(path: str) -> bool:
    return path.rstrip("/").endswith(_OPENAI_IMAGES_PATH)


def _native_image_request(request: dict, book: ImagePricing | None) -> dict | None:
    """``request`` for the native route, or ``None`` if the OpenAI route makes it."""
    quality = request.get("quality")
    quality = quality.lower() if isinstance(quality, str) else None
    count = requested_image_count(request)
    resolutions = {r.upper() for r in book.resolutions} if book else set()
    qualities = set(book.qualities) if book else set()
    label = resolution_label(request)
    priced = (label in resolutions and "resolution" in request) or quality in qualities
    if not (count > 1 or priced):
        return None

    native = {k: v for k, v in request.items() if k not in _OPENAI_IMAGE_FIELDS}
    if count > 1:
        native["variants"] = count
    if quality in qualities:
        native["quality"] = quality
    size = request.get("size")
    width, _, height = (
        size.lower().partition("x") if isinstance(size, str) else ("",) * 3
    )
    if width.isdigit() and height.isdigit():
        native["width"], native["height"] = int(width), int(height)
    if label in resolutions:
        # Venice tiers a size by its long edge, the node by its area: name the
        # tier billed so it is the one made.
        native["resolution"] = label
    native["format"] = request.get("output_format") or "png"
    if request.get("background") == "transparent":
        native["transparent_background"] = True
    if request.get("moderation") == "low":
        native["safe_mode"] = False
    return native


# Venice runs search itself and reports it back through ``venice_parameters``;
# it has no Anthropic-shaped server tool and rejects the ``web_search_options``
# that litellm's Anthropic adapter derives from one. ``auto`` leaves the decision
# to the model, as declaring the tool does at Anthropic. ``on`` is for a request
# that can only mean a search: under ``auto`` Venice sometimes skips it and the
# model invents the results (issue #992).
# Sources are asked for "as documents" because Venice then opens the stream with
# them as a tool call, which litellm passes on; it drops the ``venice_parameters``
# they would otherwise arrive in.
_WEB_SEARCH_SUFFIX = (
    ":enable_web_search={mode}&enable_web_citations=true"
    "&return_search_results_as_documents=true"
)

# The id Venice gives that tool call.
_SEARCH_DOCUMENTS_CALL_ID = "web_search_call"

# Anthropic web-search constraints with no Venice equivalent. Honouring the
# request means enforcing them, so a request that sets one is refused rather
# than answered by a search that ignored it. ``max_uses`` is absent on purpose:
# Venice runs at most one search per request, so any cap of 1 or more is
# already met, while domain filters and location would be silently ignored.
# Only ``max_uses: 0``, a request for no search at all, cannot be honoured.
_UNENFORCEABLE_WEB_SEARCH_KEYS = frozenset(
    {"allowed_domains", "blocked_domains", "user_location"}
)

# Venice streams OpenAI reasoning models' encrypted reasoning as a trailing
# ``reasoning_content`` delta carrying this marker. litellm turns it into a
# plaintext ``thinking`` block after the answer, which clients render as
# gibberish and which makes Claude Code report an empty final result.
_ENCRYPTED_REASONING_MARKER = "__ENCRYPTED_REASONING__"


async def _drop_encrypted_reasoning(
    upstream: AsyncIterator[Any],
) -> AsyncGenerator[bytes, None]:
    """A thinking block's start carries no text, so it is held until its first
    delta shows whether it is the encrypted payload; later indices shift down
    to close the gap."""
    encode = messages_dispatch.encode_sse
    sse_buffer = b""
    dropped: set[int] = set()
    held: list[dict] | None = None
    held_index: int | None = None

    def shift(event: dict) -> dict:
        index = event.get("index")
        if not isinstance(index, int):
            return event
        gap = sum(1 for d in dropped if d < index)
        return {**event, "index": index - gap} if gap else event

    try:
        async for chunk in upstream:
            events, sse_buffer = messages_dispatch.events_from_chunk(chunk, sse_buffer)
            for event in events:
                etype = event.get("type")
                index = event.get("index")
                if held is not None:
                    delta = event.get("delta") or {}
                    is_own_delta = (
                        index == held_index and etype == "content_block_delta"
                    )
                    thinking = str(delta.get("thinking") or "")
                    if is_own_delta and thinking.startswith(
                        _ENCRYPTED_REASONING_MARKER
                    ):
                        dropped.add(cast(int, index))
                        held = None
                        continue
                    if is_own_delta and not thinking:
                        held.append(event)
                        continue
                    for pending in held:
                        yield encode(shift(pending))
                    held = None
                if index in dropped:
                    continue
                block = event.get("content_block") or {}
                if (
                    etype == "content_block_start"
                    and block.get("type") == "thinking"
                    and not block.get("thinking")
                ):
                    held, held_index = [event], index
                    continue
                yield encode(shift(event))
        if held is not None:
            for pending in held:
                yield encode(shift(pending))
    finally:
        await aclose_if_needed(upstream)


def _search_result_blocks(arguments: str) -> list[dict]:
    """Venice's search documents as Anthropic's server-tool block pair."""
    content: list[dict] | dict
    try:
        content = [
            {
                "type": "web_search_result",
                "url": document["url"],
                "title": document.get("title") or document["url"],
                "encrypted_content": "",
                "page_age": document.get("published_at"),
            }
            for document in json.loads(arguments)["documents"]
            if document.get("url")
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.warning("Unreadable Venice search documents")
        content = {"type": "web_search_tool_result_error", "error_code": "unavailable"}
    search_id = f"srvtoolu_{uuid.uuid4().hex}"
    return [
        # Venice does not report the query it ran.
        {"type": "server_tool_use", "id": search_id, "name": "web_search", "input": {}},
        {
            "type": "web_search_tool_result",
            "tool_use_id": search_id,
            "content": content,
        },
    ]


async def _surface_search_results(
    upstream: AsyncIterator[Any],
) -> AsyncGenerator[bytes, None]:
    """Turn Venice's search-documents call into search result blocks.

    Left alone it reaches the client as a call to a tool to run. One block
    becomes two, so later indices shift up. Venice ends such a turn as one that
    calls a tool, which holds only if the model also called one of the client's.
    """
    encode = messages_dispatch.encode_sse
    sse_buffer = b""
    search_index: int | None = None
    arguments = ""
    searches = 0
    client_tool_called = False

    try:
        async for chunk in upstream:
            events, sse_buffer = messages_dispatch.events_from_chunk(chunk, sse_buffer)
            for event in events:
                etype = event.get("type")
                index = event.get("index")
                block = event.get("content_block") or {}
                if (
                    etype == "content_block_start"
                    and block.get("type") == "tool_use"
                    and block.get("id") == _SEARCH_DOCUMENTS_CALL_ID
                ):
                    search_index, arguments = index, ""
                    continue
                if search_index is not None and index == search_index:
                    if etype == "content_block_delta":
                        delta = event.get("delta") or {}
                        arguments += delta.get("partial_json") or ""
                    elif etype == "content_block_stop":
                        first = search_index + searches
                        for offset, result in enumerate(
                            _search_result_blocks(arguments)
                        ):
                            position = {"index": first + offset}
                            yield encode(
                                {
                                    "type": "content_block_start",
                                    **position,
                                    "content_block": result,
                                }
                            )
                            yield encode({"type": "content_block_stop", **position})
                        searches += 1
                        search_index = None
                    continue
                if block.get("type") == "tool_use":
                    client_tool_called = True
                if searches and isinstance(index, int):
                    event = {**event, "index": index + searches}
                if searches and etype == "message_delta":
                    usage = {
                        **(event.get("usage") or {}),
                        "server_tool_use": {"web_search_requests": searches},
                    }
                    delta = event.get("delta") or {}
                    if (
                        delta.get("stop_reason") == "tool_use"
                        and not client_tool_called
                    ):
                        delta = {**delta, "stop_reason": "end_turn"}
                    event = {**event, "delta": delta, "usage": usage}
                yield encode(event)
    finally:
        await aclose_if_needed(upstream)


def _is_web_search_tool(tool: Any) -> bool:
    """An Anthropic server-side web-search tool, by either of its markers.

    Matches litellm's own detection (``litellm/llms/anthropic/
    experimental_pass_through/adapters/transformation.py``), so every tool it
    would turn into ``web_search_options`` is caught here first.
    """
    if not isinstance(tool, dict):
        return False
    tool_type = tool.get("type")
    return (
        isinstance(tool_type, str) and tool_type.startswith("web_search")
    ) or tool.get("name") == "web_search"


def _merge_cache_marked_system(body: dict) -> None:
    """Venice rejects an OpenAI ``system`` message with two or more text parts
    when any part carries ``cache_control`` (``400 system: text content blocks
    must contain non-whitespace text``), even though every part is non-blank.
    Claude Code always sends that shape. A single marked block is accepted and
    still caches, so the prefix stays cacheable under the last marker.
    """
    system = body.get("system")
    if not isinstance(system, list) or len(system) < 2:
        return
    if not all(
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        for block in system
    ):
        return
    markers = [block["cache_control"] for block in system if block.get("cache_control")]
    if not markers:
        return
    body["system"] = [
        {
            "type": "text",
            "text": "\n\n".join(block["text"] for block in system),
            "cache_control": markers[-1],
        }
    ]


def _usd(entry: Any) -> float | None:
    """Read the USD leg of a Venice ``{usd, diem}`` price pair."""
    if isinstance(entry, dict):
        value = entry.get("usd")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _max_usd(entry: Any) -> float | None:
    """Worst-case USD price across a nested Venice price table."""
    direct = _usd(entry)
    if direct is not None:
        return direct
    if not isinstance(entry, dict):
        return None
    prices = [p for p in (_max_usd(value) for value in entry.values()) if p is not None]
    return max(prices) if prices else None


def _prices(table: Any, case: Callable[[str], str]) -> dict[str, float]:
    """A Venice ``{label: {usd, diem}}`` table as ``{label: usd}``."""
    if not isinstance(table, dict):
        return {}
    priced = ((case(str(label)), _usd(entry)) for label, entry in table.items())
    return {label: usd for label, usd in priced if usd is not None}


def _tables(table: Any) -> dict[str, dict]:
    """The nested sub-tables of a Venice price table, keyed by their label."""
    if not isinstance(table, dict):
        return {}
    return {
        str(label): entry for label, entry in table.items() if isinstance(entry, dict)
    }


def _label(value: Any, case: Callable[[str], str]) -> str | None:
    return case(value) if isinstance(value, str) else None


def _labels(values: Any, case: Callable[[str], str]) -> list[str]:
    if not isinstance(values, list):
        return []
    return [case(str(value)) for value in values]


_EFFORT_RANK_INDEX = {effort: index for index, effort in enumerate(EFFORT_RANK)}


def _reasoning(capabilities: Any) -> Reasoning | None:
    """Translate Venice's capability flags into ``Reasoning`` metadata.

    Venice publishes the effort ladder a model accepts in
    ``reasoningEffortOptions`` and the level it runs when a request names none
    in ``defaultReasoningEffort``. Those values are the same vocabulary
    ``routstr.upstream.reasoning_effort`` snaps requests onto, so the ladder is
    published as ``supported_efforts``, sorted highest-first as OpenRouter
    publishes the same field.

    ``mandatory`` is never set. The shared request rewriter treats it as
    "inject an effort into every request and rewrite ``none``", which would
    change bodies Venice accepts today (bare requests, ``none``) and, without
    a valid default, inject the top of the ladder. Requests that
    name an effort are still snapped onto the ladder.

    A plain reasoning toggle (``supportsReasoning`` without
    ``supportsReasoningEffort``) publishes nothing: the flag does not say which
    levels the model takes, so nothing is guessed. Neither does a ladder that
    only offers ``none``, which would snap every reasoning request to off.
    """
    if not isinstance(capabilities, dict):
        return None
    if not capabilities.get("supportsReasoning") or not capabilities.get(
        "supportsReasoningEffort"
    ):
        return None

    options = capabilities.get("reasoningEffortOptions")
    if not isinstance(options, list):
        return None

    allowed: list[str] = []
    for option in options:
        if not isinstance(option, str):
            continue
        level = option.strip().lower()
        if level in _EFFORT_RANK_INDEX and level not in allowed:
            allowed.append(level)
    if not allowed or allowed == ["none"]:
        return None

    allowed.sort(key=_EFFORT_RANK_INDEX.__getitem__)

    default = capabilities.get("defaultReasoningEffort")
    default_effort = default.strip().lower() if isinstance(default, str) else None
    if default_effort not in allowed:
        default_effort = None

    return Reasoning(
        default_enabled=(
            default_effort != "none" if default_effort is not None else None
        ),
        supported_efforts=allowed,
        default_effort=default_effort,
    )


class VeniceUpstreamProvider(BaseUpstreamProvider):
    """Upstream provider for the Venice.ai API.

    Venice publishes a complete price book on its own catalog, so models are
    built from that rather than matched against OpenRouter, which has never
    heard of most of Venice's catalog.
    """

    provider_type = "venice"
    reads_max_completion_tokens = True
    default_base_url = "https://api.venice.ai/api/v1"
    platform_url = "https://venice.ai/settings/api"

    def __init__(self, api_key: str, provider_fee: float = 1.01):
        super().__init__(
            base_url=self.default_base_url, api_key=api_key, provider_fee=provider_fee
        )

    @classmethod
    def _build_from_row(
        cls, provider_row: "UpstreamProviderRow"
    ) -> "VeniceUpstreamProvider":
        return cls(
            api_key=provider_row.api_key,
            provider_fee=provider_row.provider_fee,
        )

    @classmethod
    def get_provider_metadata(cls) -> dict[str, object]:
        return {
            "id": cls.provider_type,
            "name": "Venice AI",
            "default_base_url": cls.default_base_url,
            "fixed_base_url": True,
            "platform_url": cls.platform_url,
        }

    def transform_model_name(self, model_id: str) -> str:
        return model_id.removeprefix("venice/")

    def _apply_reasoning_effort(self, data: dict, model_obj: Model) -> bool:
        """Venice's chat schema rejects unknown keys, Anthropic ``thinking``
        included, so it is never forwarded.

        A disabled ``thinking`` with no explicit effort becomes
        ``reasoning.enabled: false``, the off switch Venice recommends. Venice
        ignores that switch whenever an effort is sent, so none is added.
        Any other ``thinking`` has its effort lifted onto ``reasoning_effort``.
        """
        thinking = data.get("thinking")
        reasoning = data.get("reasoning")
        if (
            isinstance(thinking, dict)
            and thinking.get("type") == "disabled"
            and not thinking.get("effort")
            and "reasoning_effort" not in data
            and not (isinstance(reasoning, dict) and reasoning.get("effort"))
        ):
            del data["thinking"]
            data["reasoning"] = {
                **(reasoning if isinstance(reasoning, dict) else {}),
                "enabled": False,
            }
            return True
        return apply_reasoning_effort(data, model_obj, drop_thinking=True)

    def normalize_image_request_body(self, path: str, body: dict) -> dict:
        quality = body.get("quality")
        if (
            _is_openai_images(path)
            and isinstance(quality, str)
            and quality.lower() == "auto"
        ):
            normalized = body.copy()
            del normalized["quality"]
            return normalized
        return body

    def check_image_request(self, body: dict, model: Model) -> None:
        enabled = sorted(
            field
            for field in _UNPRICED_IMAGE_OPTIONS
            if body.get(field) not in (None, False)
        )
        if enabled:
            raise ImageRequestRefused(
                f"Unsupported image request fields: {', '.join(enabled)}"
            )
        if requested_image_count(body) > _MAX_VARIANTS:
            raise ImageRequestRefused(f"Venice makes at most {_MAX_VARIANTS} images")
        # A quality the book does not list is held at the ceiling, but Venice
        # makes it at the model's default.
        qualities = model.image_pricing.qualities if model.image_pricing else []
        quality = body.get("quality")
        if (
            qualities
            and quality is not None
            and (not isinstance(quality, str) or quality.lower() not in qualities)
        ):
            raise ImageRequestRefused(f"quality must be one of: {', '.join(qualities)}")

    def adapt_image_request(
        self, path: str, body: bytes | None, model_obj: Model | None
    ) -> tuple[str, bytes | None]:
        if not _is_openai_images(path) or not body:
            return path, body
        try:
            request = json.loads(body)
        except ValueError:
            return path, body
        native = (
            _native_image_request(
                request, model_obj.image_pricing if model_obj else None
            )
            if isinstance(request, dict)
            else None
        )
        if native is None:
            return path, body
        return _NATIVE_IMAGES_PATH, json.dumps(native).encode()

    def adapt_image_response(
        self, client_path: str, request_body: bytes | None, content: bytes
    ) -> bytes:
        if not _is_openai_images(client_path):
            return content
        try:
            images = json.loads(content).get("images")
            request = json.loads(request_body or b"{}")
        except (ValueError, AttributeError):
            return content
        if not isinstance(images, list) or not isinstance(request, dict):
            return content
        if request.get("response_format") == "url":
            # As the OpenAI route answers a url: the picture inline.
            mime = f"image/{request.get('output_format') or 'png'}"
            data = [{"url": f"data:{mime};base64,{image}"} for image in images]
        else:
            data = [{"b64_json": image} for image in images]
        return json.dumps({"created": int(time.time()), "data": data}).encode()

    def transform_messages_stream(
        self, stream: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        return _surface_search_results(_drop_encrypted_reasoning(stream))

    def adapt_messages_request(self, body: dict, model_obj: Model) -> str:
        _merge_cache_marked_system(body)
        return self._adapt_web_search(body)

    def _adapt_web_search(self, body: dict) -> str:
        """Trade an Anthropic web-search tool for Venice's own search switch.

        Left in the body, litellm's Anthropic adapter rewrites the tool into a
        top-level ``web_search_options``, which Venice answers with a 400. The
        tool is lifted out here and the same intent re-expressed as a model
        feature suffix, the one form of ``venice_parameters`` that survives
        that adapter.
        """
        tools = body.get("tools")
        if not isinstance(tools, list):
            return ""
        search_tools = [tool for tool in tools if _is_web_search_tool(tool)]
        if not search_tools:
            return ""

        tool_choice = body.get("tool_choice")
        search_disabled = tool_choice_disables_tools(tool_choice)
        if not search_disabled:
            unenforceable = sorted(
                {
                    key
                    for tool in search_tools
                    for key, value in tool.items()
                    if (
                        key in _UNENFORCEABLE_WEB_SEARCH_KEYS
                        and value is not None
                        and value != []
                    )
                    or (
                        key == "max_uses"
                        and value is not None
                        and not (
                            isinstance(value, int)
                            and not isinstance(value, bool)
                            and value >= 1
                        )
                    )
                }
            )
            if unenforceable:
                raise UpstreamError(
                    "Venice web search cannot honour these Anthropic web_search "
                    f"options: {', '.join(unenforceable)}",
                    status_code=400,
                    code="UNSUPPORTED_WEB_SEARCH_OPTION",
                    details={"unsupported_options": unenforceable},
                )

        search_forced = (
            isinstance(tool_choice, dict) and tool_choice.get("name") == "web_search"
        )
        remaining = [tool for tool in tools if not _is_web_search_tool(tool)]
        if remaining:
            # A caller's ``tool_choice: any`` is kept and litellm maps it to
            # OpenAI ``required``, so one of the remaining function tools must
            # now be called where Anthropic would have let a search satisfy it.
            # Deliberate: OpenRouter never rewrites tool_choice for web search
            # either, and guessing an alternative would change caller intent.
            body["tools"] = remaining
            if search_forced:
                # Venice's switch does the forcing; the tool it names is gone.
                body.pop("tool_choice", None)
        else:
            body.pop("tools", None)
            # tool_choice without tools is rejected by OpenAI-shaped upstreams.
            body.pop("tool_choice", None)

        if search_disabled:
            return ""
        mode = "on" if search_forced or not remaining else "auto"
        return _WEB_SEARCH_SUFFIX.format(mode=mode)

    async def _fetch_provider_models(self) -> dict:
        url = f"{self.base_url.rstrip('/')}/models"
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                url, params={"type": _MODELS_TYPE_PARAM}, headers=headers
            )
            response.raise_for_status()
            return response.json()

    async def fetch_models(self) -> list[Model]:
        try:
            payload = await self._fetch_provider_models()
        except Exception as e:
            logger.error(
                "Error fetching Venice models",
                extra={"error": str(e), "error_type": type(e).__name__},
            )
            return []

        models: list[Model] = []
        skipped: list[str] = []
        for entry in payload.get("data", []):
            if not isinstance(entry, dict):
                continue
            try:
                model = self._parse_model(entry)
            except Exception as e:
                logger.warning(
                    "Failed to parse Venice model",
                    extra={
                        "model_id": entry.get("id", "unknown"),
                        "error": str(e),
                        "error_type": type(e).__name__,
                    },
                )
                continue
            if model is None:
                skipped.append(str(entry.get("id", "unknown")))
                continue
            models.append(model)

        if skipped:
            logger.debug(
                f"({len(skipped)}) Venice models skipped as unsupported or unpriced",
                extra={"skipped_models": skipped},
            )
        return models

    def _parse_model(self, entry: dict[str, Any]) -> Model | None:
        model_type = entry.get("type")
        model_id = entry.get("id")
        spec = entry.get("model_spec")
        if not model_id or model_type not in _SUPPORTED_TYPES:
            return None
        if not isinstance(spec, dict) or spec.get("offline"):
            return None

        pricing = self._parse_pricing(spec.get("pricing"), str(model_type))
        if pricing is None:
            return None
        image_pricing = (
            self._build_image_pricing(spec.get("pricing"), spec)
            if model_type in _IMAGE_TYPES
            else None
        )

        modality, input_modalities, output_modalities = _ARCHITECTURES[str(model_type)]
        capabilities = spec.get("capabilities")
        if (
            model_type == "text"
            and isinstance(capabilities, dict)
            and capabilities.get("supportsVision")
        ):
            input_modalities = [*input_modalities, "image"]
            modality = "text+image->text"

        context_length = spec.get("availableContextTokens")
        max_completion_tokens = spec.get("maxCompletionTokens")
        name = spec.get("name") or str(model_id)

        return Model(
            id=str(model_id),
            name=str(name),
            created=int(entry.get("created") or 0),
            description=str(spec.get("description") or f"Venice {model_type} model"),
            context_length=int(context_length) if context_length else 0,
            architecture=Architecture(
                modality=modality,
                input_modalities=input_modalities,
                output_modalities=output_modalities,
                tokenizer="Unknown",
                instruct_type=None,
            ),
            pricing=pricing,
            image_pricing=image_pricing,
            top_provider=TopProvider(
                context_length=int(context_length) if context_length else None,
                max_completion_tokens=int(max_completion_tokens)
                if max_completion_tokens
                else None,
            ),
            reasoning=_reasoning(capabilities),
        )

    def _parse_pricing(self, raw: Any, model_type: str) -> Pricing | None:
        if not isinstance(raw, dict):
            return None

        if model_type in _IMAGE_TYPES:
            per_image = self._per_image_usd(raw)
            if per_image is None:
                return None
            return Pricing(
                prompt=0.0,
                completion=0.0,
                image=self._input_image_usd(raw),
                image_output=per_image,
            )

        # The ``extended`` tier some models charge past a context threshold is
        # ignored: billing it would overcharge every request staying under it.
        input_usd = _usd(raw.get("input"))
        output_usd = _usd(raw.get("output"))
        # Embeddings produce no completion tokens, so only they may omit an
        # output price. Anywhere else a missing or all-zero price would serve
        # completions free and a negative one would credit the caller, the
        # same guards ``generic.py`` applies to this price book.
        if output_usd is None and model_type == "embedding":
            output_usd = 0.0
        if input_usd is None or output_usd is None:
            return None
        if input_usd < 0 or output_usd < 0 or (input_usd == 0 and output_usd == 0):
            return None
        return Pricing(
            prompt=input_usd / _USD_PER_MILLION,
            completion=output_usd / _USD_PER_MILLION,
            input_cache_read=(_usd(raw.get("cache_input")) or 0.0) / _USD_PER_MILLION,
            input_cache_write=(_usd(raw.get("cache_write")) or 0.0) / _USD_PER_MILLION,
        )

    def _build_image_pricing(
        self, raw: Any, spec: dict[str, Any]
    ) -> ImagePricing | None:
        """Venice's per-tier image prices as the model's own price book.

        ``constraints`` carries the resolution and quality applied when the
        request names neither, so a default request is priced at the default
        tier rather than the ceiling.
        """
        if not isinstance(raw, dict):
            return None
        max_usd = self._per_image_usd(raw)
        if max_usd is None:
            return None

        tiers = [
            ImagePriceTier(resolution=label, usd=price)
            for label, price in _prices(raw.get("resolutions"), str.upper).items()
        ]
        for label, steps in _tables(raw.get("quality")).items():
            tiers += [
                ImagePriceTier(resolution=label.upper(), quality=step, usd=price)
                for step, price in _prices(steps, str.lower).items()
            ]

        constraints = spec.get("constraints")
        constraints = constraints if isinstance(constraints, dict) else {}
        input_images = raw.get("inputImages")
        input_images = input_images if isinstance(input_images, dict) else {}
        included = input_images.get("included")

        return ImagePricing(
            max_usd=max_usd,
            tiers=tiers,
            default_resolution=_label(constraints.get("defaultResolution"), str.upper),
            default_quality=_label(constraints.get("defaultQuality"), str.lower),
            resolutions=_labels(constraints.get("resolutions"), str.upper),
            qualities=_labels(constraints.get("qualities"), str.lower),
            upscale=_prices(raw.get("upscale"), str.lower),
            input_image_usd=self._input_image_usd(raw),
            input_images_included=included
            if isinstance(included, int) and not isinstance(included, bool)
            else 0,
        )

    @staticmethod
    def _input_image_usd(raw: dict[str, Any]) -> float:
        """Venice's per-extra-reference-image surcharge, ``inputImages.additional``."""
        input_images = raw.get("inputImages")
        if not isinstance(input_images, dict):
            return 0.0
        return _usd(input_images.get("additional")) or 0.0

    @staticmethod
    def _per_image_usd(raw: dict[str, Any]) -> float | None:
        """Worst-case USD for one generation.

        ``upscale`` and ``inputImages`` price a separate call and a per-extra-
        image surcharge, so folding them in would inflate every reservation.
        """
        candidates = [
            _usd(raw.get("generation")),
            _usd(raw.get("inpaint")),
            _max_usd(raw.get("resolutions")),
            _max_usd(raw.get("quality")),
        ]
        priced = [c for c in candidates if c is not None]
        return max(priced) if priced else None
