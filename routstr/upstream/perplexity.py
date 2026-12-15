import json
import time
import uuid
from typing import TYPE_CHECKING, Any

from ..payment.models import Model, async_fetch_openrouter_models
from .base import BaseUpstreamProvider

if TYPE_CHECKING:
    from ..core.db import UpstreamProviderRow

# Perplexity retired Sonar on /chat/completions in favor of the Responses-shaped
# Agent API (/v1/agent) with the provider-qualified model id `perplexity/sonar`.
# Legacy models (e.g. sonar-pro, sonar-reasoning-pro) are not supported by the
# Agent API and stay on /chat/completions for backward compatibility.
PERPLEXITY_AGENT_API_PATH = "v1/agent"
PERPLEXITY_AGENT_API_MODEL_ID = "perplexity/sonar"
PERPLEXITY_AGENT_API_MODELS: frozenset[str] = frozenset(
    {"sonar", PERPLEXITY_AGENT_API_MODEL_ID}
)


def _is_agent_api_model_id(model_id: str | None) -> bool:
    """Return True when ``model_id`` routes through Perplexity's Agent API."""
    if not isinstance(model_id, str):
        return False
    return model_id.strip().lower() in PERPLEXITY_AGENT_API_MODELS


def _is_non_empty_text_part(part: Any) -> bool:
    """Perplexity's Agent API rejects empty text parts outright."""
    if not isinstance(part, dict):
        return True
    text = part.get("text")
    return not (isinstance(text, str) and text.strip() == "")


def _strip_empty_text_parts(items: list[Any]) -> list[Any]:
    """Drop empty text content parts and any message left with empty content."""
    cleaned: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            cleaned.append(item)
            continue
        content = item.get("content")
        if not isinstance(content, list):
            if isinstance(content, str) and content.strip() == "":
                continue
            cleaned.append(item)
            continue
        filtered_parts = [part for part in content if _is_non_empty_text_part(part)]
        if not filtered_parts:
            continue
        cleaned.append({**item, "content": filtered_parts})
    return cleaned


def _transform_content_for_agent_api(content: Any, role: str) -> list[dict[str, Any]]:
    """Convert Chat Completions message content into Responses/Agent API parts."""
    text_type = "output_text" if role == "assistant" else "input_text"

    if isinstance(content, str):
        if content.strip() == "":
            return []
        return [{"type": text_type, "text": content}]

    if isinstance(content, list):
        parts: list[dict[str, Any]] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            part_type = part.get("type")
            if part_type == "text":
                text = part.get("text")
                if isinstance(text, str) and text.strip() != "":
                    parts.append({"type": text_type, "text": text})
            elif part_type == "image_url":
                raw_image = part.get("image_url")
                if isinstance(raw_image, dict):
                    image_url = raw_image.get("url")
                    detail = raw_image.get("detail")
                else:
                    image_url = raw_image
                    detail = None
                if image_url:
                    image_part: dict[str, Any] = {
                        "type": "input_image",
                        "image_url": image_url,
                    }
                    if detail is not None:
                        image_part["detail"] = detail
                    parts.append(image_part)
            elif role == "tool":
                if part_type == "file" and isinstance(part.get("file"), dict):
                    parts.append({"type": "input_file", **part["file"]})
                else:
                    parts.append({"type": "input_text", "text": json.dumps(part)})
            elif _is_non_empty_text_part(part):
                parts.append(part)
        return parts

    return []


def _transform_messages_for_agent_api(messages: list[Any]) -> list[dict[str, Any]]:
    """Convert OpenAI Chat Completions messages into Agent API ``input`` items."""
    items: list[dict[str, Any]] = []
    pending_calls: list[tuple[str, str | None]] = []

    def _resolve_call_id(msg: dict[str, Any]) -> str:
        explicit_id = msg.get("tool_call_id")
        if isinstance(explicit_id, str) and explicit_id:
            for idx, (cid, _) in enumerate(pending_calls):
                if cid == explicit_id:
                    pending_calls.pop(idx)
                    break
            return explicit_id
        msg_name = msg.get("name")
        if isinstance(msg_name, str) and msg_name:
            matches = [
                idx for idx, (_, name) in enumerate(pending_calls) if name == msg_name
            ]
            if len(matches) == 1:
                return pending_calls.pop(matches[0])[0]
        if len(pending_calls) == 1:
            return pending_calls.pop(0)[0]
        return ""

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if not isinstance(role, str) or not role:
            continue

        if role in ("tool", "function"):
            call_id = _resolve_call_id(msg)
            raw_content = msg.get("content")
            if isinstance(raw_content, str):
                output: Any = raw_content
            elif isinstance(raw_content, list) and any(
                isinstance(part, dict) and part.get("type") == "image_url"
                for part in raw_content
            ):
                output = _transform_content_for_agent_api(raw_content, "tool")
            elif raw_content is not None:
                output = json.dumps(raw_content)
            else:
                output = ""
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output,
                }
            )
            continue

        tool_calls = msg.get("tool_calls")
        if role == "assistant" and isinstance(tool_calls, list) and tool_calls:
            content_parts = _transform_content_for_agent_api(
                msg.get("content"), "assistant"
            )
            if content_parts:
                items.append({"role": "assistant", "content": content_parts})
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                fn = tool_call.get("function")
                fn_dict = fn if isinstance(fn, dict) else {}
                call_id = str(tool_call.get("id") or "")
                fn_name = str(fn_dict.get("name") or "")
                raw_args = fn_dict.get("arguments")
                if isinstance(raw_args, str):
                    arguments = raw_args
                elif raw_args is not None:
                    arguments = json.dumps(raw_args)
                else:
                    arguments = ""
                items.append(
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": fn_name,
                        "arguments": arguments,
                    }
                )
                pending_calls.append((call_id, fn_name or None))
            continue

        # Responses/Agent API input items only accept `role`/`content` (not `name`).
        parts = _transform_content_for_agent_api(msg.get("content"), role)
        if not parts:
            continue
        items.append({"role": role, "content": parts})

    return items


def _build_web_search_tool(data: dict[str, Any]) -> dict[str, Any]:
    """Build the Agent API ``web_search`` tool definition from chat options."""
    web_search: dict[str, Any] = {"type": "web_search"}
    domain_filter: list[str] = []

    # Preserve any caller-supplied web_search tool configuration.
    raw_tools = data.get("tools")
    if isinstance(raw_tools, list):
        for tool in raw_tools:
            if isinstance(tool, dict) and tool.get("type") == "web_search":
                for key in ("max_results", "user_location", "search_context_size"):
                    if tool.get(key) is not None:
                        web_search[key] = tool[key]
                tool_filters = tool.get("filters")
                if isinstance(tool_filters, dict) and isinstance(
                    tool_filters.get("search_domain_filter"), list
                ):
                    domain_filter.extend(
                        str(d) for d in tool_filters["search_domain_filter"] if d
                    )

    options = data.get("web_search_options")
    if isinstance(options, dict):
        max_results = options.get("max_results")
        if max_results is None:
            max_results = options.get("max_uses")
        if max_results is not None:
            web_search["max_results"] = max_results
        if options.get("user_location") is not None:
            web_search["user_location"] = options["user_location"]
        if options.get("search_context_size") is not None:
            web_search["search_context_size"] = options["search_context_size"]
        allowed = options.get("allowed_domains")
        if isinstance(allowed, list):
            domain_filter.extend(str(d) for d in allowed if d)
        blocked = options.get("blocked_domains")
        if isinstance(blocked, list):
            for domain in blocked:
                if not domain:
                    continue
                domain_str = str(domain)
                domain_filter.append(
                    domain_str if domain_str.startswith("-") else f"-{domain_str}"
                )

    legacy_domains = data.get("search_domain_filter")
    if isinstance(legacy_domains, list):
        domain_filter.extend(str(d) for d in legacy_domains if d)

    if domain_filter:
        web_search["filters"] = {"search_domain_filter": domain_filter}

    return web_search


def _build_agent_request_body(
    data: dict[str, Any], model_name: str
) -> dict[str, Any]:
    """Translate an OpenAI Chat Completions request body to Perplexity ``/v1/agent``."""
    messages = data.get("messages")
    agent_input = (
        _transform_messages_for_agent_api(messages)
        if isinstance(messages, list)
        else []
    )

    agent_body: dict[str, Any] = {
        "model": model_name,
        "input": agent_input,
        # Sonar searched on every request; the Agent API leaves web search to
        # the model unless forced via tool_choice="required".
        "tools": [_build_web_search_tool(data)],
        "tool_choice": "required",
    }

    if data.get("stream") is True:
        agent_body["stream"] = True

    if data.get("temperature") is not None:
        agent_body["temperature"] = data["temperature"]

    if data.get("top_p") is not None:
        agent_body["top_p"] = data["top_p"]

    max_tokens = data.get("max_tokens")
    max_completion_tokens = data.get("max_completion_tokens")
    if max_tokens is not None and max_completion_tokens is not None:
        try:
            agent_body["max_output_tokens"] = max(
                int(max_tokens), int(max_completion_tokens)
            )
        except (TypeError, ValueError):
            agent_body["max_output_tokens"] = max_completion_tokens
    elif max_completion_tokens is not None:
        agent_body["max_output_tokens"] = max_completion_tokens
    elif max_tokens is not None:
        agent_body["max_output_tokens"] = max_tokens

    response_format = data.get("response_format")
    if isinstance(response_format, dict):
        fmt_type = response_format.get("type")
        if fmt_type == "json_schema" and isinstance(
            response_format.get("json_schema"), dict
        ):
            json_schema = response_format["json_schema"]
            agent_body["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": json_schema.get("name") or "response",
                    "schema": json_schema.get("schema") or {},
                }
            }
        elif fmt_type == "json_object":
            agent_body["text"] = {"format": {"type": "json_object"}}

    return agent_body


def _extract_search_results(
    results: list[Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Normalize Agent API ``search_results`` entries and build ``url_citation`` annotations."""
    search_results: list[dict[str, Any]] = []
    annotations: list[dict[str, Any]] = []

    for result in results:
        if not isinstance(result, dict):
            continue
        url = result.get("url")
        if not isinstance(url, str) or not url:
            continue

        entry: dict[str, Any] = {"url": url}
        for field in ("title", "snippet", "date", "last_updated", "source"):
            val = result.get(field)
            if val:
                entry[field] = val
        search_results.append(entry)

        url_citation: dict[str, Any] = {"url": url}
        for field in ("title", "date", "last_updated"):
            if field in entry:
                url_citation[field] = entry[field]
        annotations.append({"type": "url_citation", "url_citation": url_citation})

    return search_results, annotations


def _as_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    return None


def _translate_agent_usage(agent_usage: dict[str, Any]) -> dict[str, Any]:
    """Translate Agent API ``usage`` into OpenAI Chat Completions ``usage``."""
    prompt_tokens = _as_non_negative_int(agent_usage.get("input_tokens")) or 0
    completion_tokens = _as_non_negative_int(agent_usage.get("output_tokens")) or 0
    total_tokens = _as_non_negative_int(agent_usage.get("total_tokens"))
    if total_tokens is None:
        total_tokens = prompt_tokens + completion_tokens

    usage: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }

    input_details = agent_usage.get("input_tokens_details")
    if isinstance(input_details, dict):
        prompt_details: dict[str, int] = {}
        cached = _as_non_negative_int(input_details.get("cached_tokens"))
        if cached:
            prompt_details["cached_tokens"] = cached
        cache_write = _as_non_negative_int(
            input_details.get("cache_creation_input_tokens")
        )
        if cache_write is None:
            cache_write = _as_non_negative_int(input_details.get("cache_write_tokens"))
        if cache_write:
            prompt_details["cache_creation_tokens"] = cache_write
        if prompt_details:
            usage["prompt_tokens_details"] = prompt_details

    output_details = agent_usage.get("output_tokens_details")
    if isinstance(output_details, dict):
        reasoning = _as_non_negative_int(output_details.get("reasoning_tokens"))
        if reasoning:
            usage["completion_tokens_details"] = {"reasoning_tokens": reasoning}

    tool_calls_details = agent_usage.get("tool_calls_details")
    if isinstance(tool_calls_details, dict):
        usage["tool_calls_details"] = tool_calls_details
        search_web = tool_calls_details.get("search_web")
        if isinstance(search_web, dict):
            invocations = _as_non_negative_int(search_web.get("invocation"))
            if invocations:
                usage["server_tool_use"] = {"web_search_requests": invocations}

    return usage


def _map_incomplete_finish_reason(incomplete_details: Any) -> str:
    reason = (
        incomplete_details.get("reason")
        if isinstance(incomplete_details, dict)
        else None
    )
    if reason == "max_output_tokens":
        return "length"
    if reason == "content_filter":
        return "content_filter"
    return "stop"


def _translate_agent_response(
    response_json: dict[str, Any], model_name: str
) -> dict[str, Any]:
    """Translate a non-streaming Perplexity Agent API response to OpenAI shape."""
    output_items = response_json.get("output")
    items = output_items if isinstance(output_items, list) else []

    text_parts: list[str] = []
    search_results: list[dict[str, Any]] = []
    annotations: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []

    for item in items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "message":
            content_list = item.get("content")
            if isinstance(content_list, list):
                for part in content_list:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])
        elif item_type == "search_results":
            results = item.get("results")
            if isinstance(results, list):
                extracted_results, extracted_annotations = _extract_search_results(
                    results
                )
                search_results.extend(extracted_results)
                annotations.extend(extracted_annotations)
        elif item_type == "function_call":
            tool_calls.append(
                {
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "type": "function",
                    "index": len(tool_calls),
                    "function": {
                        "name": str(item.get("name") or ""),
                        "arguments": str(item.get("arguments") or ""),
                    },
                }
            )

    content: str | None = "".join(text_parts) if text_parts else None
    if tool_calls:
        finish_reason = "tool_calls"
    elif response_json.get("status") == "incomplete":
        finish_reason = _map_incomplete_finish_reason(
            response_json.get("incomplete_details")
        )
    else:
        finish_reason = "stop"

    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    if annotations:
        message["annotations"] = annotations

    created_raw = response_json.get("created_at")
    created = (
        int(created_raw)
        if isinstance(created_raw, (int, float)) and not isinstance(created_raw, bool)
        else int(time.time())
    )
    response_id = response_json.get("id")
    if not isinstance(response_id, str) or not response_id:
        response_id = f"chatcmpl-{uuid.uuid4()}"

    translated: dict[str, Any] = {
        "id": response_id,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
    }

    raw_usage = response_json.get("usage")
    if isinstance(raw_usage, dict):
        translated["usage"] = _translate_agent_usage(raw_usage)

    if search_results:
        translated["search_results"] = search_results
        translated["citations"] = [entry["url"] for entry in search_results]

    return translated


def _translate_agent_stream_event(
    event_obj: dict[str, Any],
    default_model: str,
    state: dict[str, Any],
) -> dict[str, Any] | None:
    """Translate one Perplexity Agent API SSE event to an OpenAI stream chunk."""
    event_type = event_obj.get("type")
    if not isinstance(event_type, str):
        return None

    resp = event_obj.get("response")
    resp_dict = resp if isinstance(resp, dict) else {}

    resp_id = resp_dict.get("id")
    if isinstance(resp_id, str) and resp_id:
        state["id"] = resp_id
    chunk_id = str(state.get("id") or f"chatcmpl-{uuid.uuid4()}")
    state["id"] = chunk_id

    resp_created = resp_dict.get("created_at")
    if isinstance(resp_created, (int, float)) and not isinstance(resp_created, bool):
        state["created"] = int(resp_created)
    created = int(state.get("created") or int(time.time()))
    state["created"] = created

    resp_model = resp_dict.get("model")
    if isinstance(resp_model, str) and resp_model and "model" not in state:
        state["model"] = resp_model
    model = str(default_model or state.get("model") or PERPLEXITY_AGENT_API_MODEL_ID)

    def _chunk(
        delta: dict[str, Any],
        *,
        finish_reason: str | None = None,
        usage: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                }
            ],
        }
        if usage is not None:
            payload["usage"] = usage
        if extra:
            payload.update(extra)
        return payload

    # Drop keepalives and intermediate Perplexity search-progress events; full
    # sources arrive on response.output_item.done.
    if event_type in (
        "keepalive",
        "response.reasoning.search_queries",
        "response.reasoning.search_results",
    ):
        return None

    if event_type in ("response.created", "response.in_progress"):
        return _chunk({"role": "assistant"})

    if event_type == "response.output_item.added":
        item = event_obj.get("item")
        if isinstance(item, dict) and item.get("type") == "function_call":
            output_index = _as_non_negative_int(event_obj.get("output_index")) or 0
            return _chunk(
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": output_index,
                            "id": str(
                                item.get("call_id")
                                or item.get("id")
                                or f"call_{uuid.uuid4().hex[:12]}"
                            ),
                            "type": "function",
                            "function": {
                                "name": str(item.get("name") or ""),
                                "arguments": "",
                            },
                        }
                    ],
                }
            )
        return _chunk({"role": "assistant"})

    if event_type == "response.output_item.done":
        item = event_obj.get("item")
        if not isinstance(item, dict):
            return None
        item_type = item.get("type")
        if item_type == "search_results":
            results = item.get("results")
            if not isinstance(results, list):
                return None
            search_results, annotations = _extract_search_results(results)
            if not search_results:
                return None
            return _chunk(
                {"role": "assistant", "annotations": annotations},
                extra={
                    "search_results": search_results,
                    "citations": [entry["url"] for entry in search_results],
                },
            )
        if item_type == "web_search_call":
            action = item.get("action")
            sources = action.get("sources") if isinstance(action, dict) else None
            if isinstance(sources, list):
                url_annotations: list[dict[str, Any]] = [
                    {"type": "url_citation", "url_citation": {"url": src["url"]}}
                    for src in sources
                    if isinstance(src, dict)
                    and src.get("type") == "url"
                    and isinstance(src.get("url"), str)
                    and src["url"]
                ]
                if url_annotations:
                    return _chunk({"role": "assistant", "annotations": url_annotations})
        return None

    if event_type in ("response.output_text.delta", "response.text.delta"):
        delta_text = event_obj.get("delta")
        text = delta_text if isinstance(delta_text, str) else ""
        return _chunk({"role": "assistant", "content": text})

    if event_type == "response.content_part.added":
        part = event_obj.get("part")
        part_text = (
            part.get("text")
            if isinstance(part, dict) and isinstance(part.get("text"), str)
            else ""
        )
        if not part_text:
            return None
        return _chunk({"role": "assistant", "content": part_text})

    if event_type in (
        "response.reasoning_summary_text.delta",
        "response.reasoning_text.delta",
    ):
        delta_text = event_obj.get("delta")
        text = delta_text if isinstance(delta_text, str) else ""
        return _chunk({"role": "assistant", "reasoning": text})

    if event_type == "response.reasoning_summary_part.added":
        part = event_obj.get("part")
        part_text = (
            part.get("text")
            if isinstance(part, dict) and isinstance(part.get("text"), str)
            else ""
        )
        if not part_text:
            return None
        return _chunk({"role": "assistant", "reasoning": part_text})

    if event_type == "response.function_call_arguments.delta":
        output_index = _as_non_negative_int(event_obj.get("output_index")) or 0
        delta_args = event_obj.get("delta")
        return _chunk(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": output_index,
                        "function": {
                            "arguments": delta_args
                            if isinstance(delta_args, str)
                            else ""
                        },
                    }
                ],
            }
        )

    if event_type in (
        "response.output_text.annotation.added",
        "response.output_item.annotations.added",
        "response.content_part.annotations.added",
    ):
        raw_annotations: list[Any]
        if isinstance(event_obj.get("annotation"), dict):
            raw_annotations = [event_obj["annotation"]]
        elif isinstance(event_obj.get("annotations"), list):
            raw_annotations = event_obj["annotations"]
        elif isinstance(event_obj.get("part"), dict) and isinstance(
            event_obj["part"].get("annotations"), list
        ):
            raw_annotations = event_obj["part"]["annotations"]
        else:
            raw_annotations = []

        mapped_annotations: list[dict[str, Any]] = []
        for ann in raw_annotations:
            if not isinstance(ann, dict) or ann.get("type") != "url_citation":
                continue
            nested_raw = ann.get("url_citation")
            nested: dict[str, Any] = (
                nested_raw if isinstance(nested_raw, dict) else {}
            )
            url = ann.get("url") or nested.get("url")
            if not isinstance(url, str) or not url:
                continue
            citation: dict[str, Any] = {"url": url}
            for field in (
                "title",
                "start_index",
                "end_index",
                "date",
                "last_updated",
            ):
                val = ann.get(field) if field in ann else nested.get(field)
                if val is not None:
                    citation[field] = val
            mapped_annotations.append(
                {"type": "url_citation", "url_citation": citation}
            )
        if not mapped_annotations:
            return None
        return _chunk({"role": "assistant", "annotations": mapped_annotations})

    if event_type == "response.completed":
        output_items = resp_dict.get("output")
        has_tool_calls = isinstance(output_items, list) and any(
            isinstance(item, dict) and item.get("type") == "function_call"
            for item in output_items
        )
        raw_usage = resp_dict.get("usage")
        usage = _translate_agent_usage(raw_usage) if isinstance(raw_usage, dict) else None
        state["done"] = True
        return _chunk(
            {},
            finish_reason="tool_calls" if has_tool_calls else "stop",
            usage=usage,
        )

    if event_type == "response.incomplete":
        finish_reason = _map_incomplete_finish_reason(
            resp_dict.get("incomplete_details")
        )
        raw_usage = resp_dict.get("usage")
        usage = _translate_agent_usage(raw_usage) if isinstance(raw_usage, dict) else None
        state["done"] = True
        return _chunk({}, finish_reason=finish_reason, usage=usage)

    if event_type in ("response.failed", "error"):
        error_payload = event_obj.get("error") or resp_dict.get("error")
        if error_payload is not None:
            return {"error": error_payload}
        return None

    # Ignore other lifecycle completion events (content_part.done, output_text.done,
    # function_call_arguments.done, web_search_call.*, etc.).
    return None


class PerplexityUpstreamProvider(BaseUpstreamProvider):
    """Upstream provider specifically configured for Perplexity API."""

    provider_type = "perplexity"
    default_base_url = "https://api.perplexity.ai/"
    platform_url = "https://www.perplexity.ai/account/api/keys"
    litellm_provider_prefix = "perplexity/"

    def __init__(self, api_key: str, provider_fee: float = 1.01):
        super().__init__(
            base_url=self.default_base_url,
            api_key=api_key,
            provider_fee=provider_fee,
        )

    @classmethod
    def _build_from_row(
        cls, provider_row: "UpstreamProviderRow"
    ) -> "PerplexityUpstreamProvider":
        return cls(
            api_key=provider_row.api_key,
            provider_fee=provider_row.provider_fee,
        )

    @classmethod
    def get_provider_metadata(cls) -> dict[str, object]:
        return {
            "id": cls.provider_type,
            "name": "Perplexity",
            "default_base_url": cls.default_base_url,
            "fixed_base_url": True,
            "platform_url": cls.platform_url,
        }

    def uses_agent_api(self, model: Model | str | None) -> bool:
        """Return True when ``model`` should route to Perplexity's ``/v1/agent`` API."""
        if isinstance(model, str):
            return _is_agent_api_model_id(model)
        if model is None:
            return False
        return _is_agent_api_model_id(model.id) or _is_agent_api_model_id(
            getattr(model, "forwarded_model_id", None)
        )

    def transform_model_name(self, model_id: str) -> str:
        """Return ``perplexity/sonar`` for Agent API models; strip prefix for legacy Sonar."""
        if _is_agent_api_model_id(model_id):
            return PERPLEXITY_AGENT_API_MODEL_ID
        return model_id.removeprefix("perplexity/")

    def normalize_request_path(
        self, path: str, model_obj: Model | None = None
    ) -> str:
        """Route Agent API models to ``/v1/agent`` and keep legacy models on ``/chat/completions``."""
        clean_path = super().normalize_request_path(path, model_obj).lstrip("/")
        if clean_path in ("agent", PERPLEXITY_AGENT_API_PATH):
            return PERPLEXITY_AGENT_API_PATH
        if self.uses_agent_api(model_obj) and clean_path in (
            "chat/completions",
            "responses",
        ):
            return PERPLEXITY_AGENT_API_PATH
        return clean_path

    def prepare_request_body(
        self,
        body: bytes | None,
        model_obj: Model,
        include_stream_usage: bool = False,
    ) -> bytes | None:
        """Translate Chat Completions payloads to ``/v1/agent`` for Agent API models."""
        if not self.uses_agent_api(model_obj):
            return super().prepare_request_body(
                body, model_obj, include_stream_usage=include_stream_usage
            )

        if not body:
            return body
        try:
            data = json.loads(body)
        except Exception:
            return body
        if not isinstance(data, dict):
            return body

        target_model = self.transform_model_name(
            model_obj.forwarded_model_id or model_obj.id
        )
        if isinstance(data.get("messages"), list):
            agent_body = _build_agent_request_body(data, target_model)
            return json.dumps(agent_body).encode()

        # Already Agent API / Responses-shaped input payload.
        updated = dict(data)
        updated["model"] = target_model
        if isinstance(updated.get("input"), list):
            updated["input"] = _strip_empty_text_parts(updated["input"])
        return json.dumps(updated).encode()

    def prepare_responses_request_body(
        self, body: bytes | None, model_obj: Model
    ) -> bytes | None:
        """Prepare Responses API payloads, stripping empty text parts for ``/v1/agent``."""
        body = super().prepare_responses_request_body(body, model_obj)
        if not body or not self.uses_agent_api(model_obj):
            return body
        try:
            data = json.loads(body)
        except Exception:
            return body
        if isinstance(data, dict):
            changed = False
            target_model = self.transform_model_name(
                model_obj.forwarded_model_id or model_obj.id
            )
            if data.get("model") != target_model:
                data["model"] = target_model
                changed = True
            if isinstance(data.get("input"), list):
                data["input"] = _strip_empty_text_parts(data["input"])
                changed = True
            if changed:
                return json.dumps(data).encode()
        return body

    def adapt_chat_completion_response(
        self,
        response_json: dict[str, Any],
        model_obj: Model | None = None,
        *,
        requested_model: str | None = None,
    ) -> dict[str, Any]:
        """Translate Agent API responses into OpenAI Chat Completions format."""
        if "choices" in response_json or not isinstance(
            response_json.get("output"), list
        ):
            return response_json

        model_name = (
            requested_model
            or (
                response_json.get("model")
                if isinstance(response_json.get("model"), str)
                else None
            )
            or (model_obj.id if model_obj else PERPLEXITY_AGENT_API_MODEL_ID)
        )
        return _translate_agent_response(response_json, model_name)

    def adapt_chat_completion_stream_event(
        self,
        event_obj: dict[str, Any],
        model_obj: Model | None = None,
        *,
        requested_model: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Translate Agent API ``response.*`` SSE events into OpenAI stream chunks."""
        if "choices" in event_obj or not isinstance(event_obj.get("type"), str):
            return event_obj

        stream_state = state if state is not None else {}
        default_model = (
            requested_model
            or (model_obj.id if model_obj else "")
        )
        return _translate_agent_stream_event(event_obj, default_model, stream_state)

    def prepare_headers(self, request_headers: dict[str, str]) -> dict[str, str]:
        """Add Routstr attribution unless the caller supplied its own."""
        headers = super().prepare_headers(request_headers)
        if not any(name.lower() == "x-pplx-integration" for name in headers):
            headers["X-Pplx-Integration"] = "routstr"
        return headers

    async def fetch_models(self) -> list[Model]:
        """Fetch Perplexity models from OpenRouter API filtered by perplexity source."""
        models_data = await async_fetch_openrouter_models(source_filter="perplexity")
        return [Model(**model) for model in models_data]  # type: ignore
