"""Local handling of Anthropic ``/v1/messages/count_tokens`` for upstreams
that do not natively expose the endpoint.

Most non-Anthropic upstreams (OpenAI-compat, Gemini OpenAI-compat,
OpenRouter chat-completions, generic providers) return 400/404 when asked
to ``POST /messages/count_tokens``. Claude Code and other Anthropic SDK
clients call this endpoint before each turn to size context windows and
trigger compaction, so a failure breaks the whole chat.

We answer locally. ``litellm.token_counter`` understands the Anthropic
message shape and the per-model tokenizers, so we prefer it. If it raises
(unknown model, encoding lookup failure, ...), we fall back to the
project's own ``estimate_tokens`` heuristic, which is always defined and
never raises.
"""

from __future__ import annotations

import json
from typing import Any

import litellm
from fastapi.responses import Response
from litellm.constants import DEFAULT_IMAGE_TOKEN_COUNT
from litellm.litellm_core_utils.token_counter import calculate_img_tokens

from ..core import get_logger
from ..payment.cost_calculation import _resolve_usd_cost
from ..payment.helpers import (
    _count_prompt_token_ids,
    estimate_prompt_tokens,
    estimate_tokens,
)
from ..payment.inline_images import inline_pictures
from ..payment.models import Model
from ..payment.usage_multipliers import response_pricing_dimensions

logger = get_logger(__name__)


def _parse_request_body(request_body: bytes | None) -> dict[str, Any]:
    if not request_body:
        return {}
    try:
        parsed = json.loads(request_body)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _model_name(model_obj: Model | None, body: dict[str, Any]) -> str:
    if model_obj is not None:
        return model_obj.forwarded_model_id or model_obj.id or ""
    body_model = body.get("model")
    return body_model if isinstance(body_model, str) else ""


def _count_with_litellm(
    model: str, body: dict[str, Any], include_legacy_prompt: bool = False
) -> int:
    messages = body.get("messages")
    if not isinstance(messages, list):
        messages = []

    if "input" in body:
        response_input = body["input"]
        if isinstance(response_input, str):
            messages = [{"role": "user", "content": response_input}]
        elif isinstance(response_input, list):
            messages = []
            for item in response_input:
                if not isinstance(item, dict) or "role" not in item:
                    raise ValueError(
                        "Responses input requires fallback token estimation"
                    )
                content = item.get("content", "")
                if isinstance(content, list):
                    parts = []
                    for part in content:
                        if not isinstance(part, dict) or part.get("type") not in (
                            "input_text",
                            "output_text",
                            "text",
                        ):
                            raise ValueError(
                                "Non-text Responses input requires fallback token estimation"
                            )
                        parts.append({"type": "text", "text": part.get("text", "")})
                    content = parts
                messages.append({"role": item["role"], "content": content})
        else:
            raise ValueError("Unsupported Responses input")
        if body.get("instructions"):
            messages.insert(0, {"role": "system", "content": body["instructions"]})

    prompt_token_ids = 0
    if include_legacy_prompt:
        prompt = body.get("prompt")
        if isinstance(prompt, str):
            prompt_texts = [prompt]
        elif isinstance(prompt, list):
            prompt_texts = [item for item in prompt if isinstance(item, str)]
        else:
            prompt_texts = []
        prompt_token_ids = _count_prompt_token_ids(prompt)
        messages = [
            *({"role": "user", "content": text} for text in prompt_texts if text),
            *messages,
        ]

    system = body.get("system")
    if isinstance(system, str) and system:
        messages = [{"role": "system", "content": system}, *messages]
    elif isinstance(system, list):
        text = "".join(
            block.get("text", "")
            for block in system
            if isinstance(block, dict) and block.get("type") == "text"
        )
        if text:
            messages = [{"role": "system", "content": text}, *messages]

    tools = body.get("tools") if isinstance(body.get("tools"), list) else None

    return prompt_token_ids + int(
        litellm.token_counter(
            model=model,
            messages=messages,
            tools=tools,
        )
    )


def _count_text_with_litellm(model: str, text: str) -> int:
    return int(
        litellm.token_counter(
            model=model,
            text=text,
            count_response_tokens=True,
        )
    )


def _generated_text(
    value: object, *, count_native_tool_output: bool = False
) -> list[str]:
    """Extract generated text/tool arguments without counting response metadata."""
    generated_keys = {
        "arguments",
        "content",
        "delta",
        "output_text",
        "partial_json",
        "reasoning",
        "reasoning_content",
        "text",
        "thinking",
    }
    parts: list[str] = []

    def walk(item: object, key: str | None = None) -> None:
        if isinstance(item, str):
            if key in generated_keys:
                parts.append(item)
            return
        if isinstance(item, list):
            for child in item:
                walk(child, key)
            return
        if isinstance(item, dict):
            if count_native_tool_output and item.get("type") == "tool_use":
                # A tool invocation is output even when its arguments are empty.
                parts.append(str(item.get("name", "")))
                parts.append(json.dumps(item.get("input", {})))
                return
            for child_key, child in item.items():
                walk(child, child_key)

    walk(value)
    return parts


def _is_decision_request(body: dict[str, Any]) -> bool:
    return (
        isinstance(body.get("questions"), (dict, list))
        and "messages" not in body
        and "input" not in body
    )


def decision_image_tokens(image: object) -> int:
    """litellm's high-detail tile count for one base64 image.

    URLs are never passed on: litellm would fetch them from the node.
    """
    if not isinstance(image, str):
        return DEFAULT_IMAGE_TOKEN_COUNT
    data = image.strip()
    if not data or data.lower().startswith(("http://", "https://")):
        return DEFAULT_IMAGE_TOKEN_COUNT
    if not data.startswith("data:"):
        # litellm sniffs the real format from the bytes.
        data = f"data:image/png;base64,{data}"
    try:
        return int(calculate_img_tokens(data, mode="high"))
    except Exception:
        return DEFAULT_IMAGE_TOKEN_COUNT


def _estimate_decision_input_tokens(body: dict[str, Any]) -> int:
    """Text tokens plus per-image tiles; base64 counted as text overbills ~50x."""
    images = body.get("images")
    if isinstance(images, str):
        images = [images]
    image_tokens = (
        sum(decision_image_tokens(image) for image in images)
        if isinstance(images, list)
        else 0
    )
    text_body = {key: value for key, value in body.items() if key != "images"}
    return estimate_prompt_tokens(text_body) + image_tokens


def _is_input_only_response(response_data: object) -> bool:
    """Decision and embedding responses, which never carry generated text."""
    if not isinstance(response_data, dict):
        return False
    if isinstance(response_data.get("answers"), (dict, list)):
        return True
    data = response_data.get("data")
    return (
        response_data.get("object") == "list"
        and isinstance(data, list)
        and any(isinstance(item, dict) and "embedding" in item for item in data)
    )


class MissingUsageEstimator:
    """Estimate billable usage when an upstream omits its usage trailer.

    The reservation is deliberately absent from this class: it is an
    authorization ceiling, not an input to usage measurement.
    """

    def __init__(
        self,
        request_body: bytes | None,
        model_obj: Model | None,
        *,
        count_native_tool_output: bool = False,
    ) -> None:
        # LiteLLM can synthesize identical zero usage for missing and measured
        # usage; only native Messages opts into structured tool estimation.
        self._count_native_tool_output = count_native_tool_output
        self.body = _parse_request_body(request_body)
        self.model_name = _model_name(model_obj, self.body)
        self._output_parts: list[str] = []
        self._input_tokens: int | None = None
        # Set by ``observe`` from the response shape: a decision request whose
        # 200 carries no ``answers`` (an error body) generated nothing to bill.
        self._input_only = False
        # Price-relevant dimensions reported by any observed chunk/response
        # (e.g. OpenAI's top-level ``service_tier`` on an earlier SSE chunk).
        self._observed_dimensions: dict[str, str] = {}
        # USD cost reported beside ``usage`` rather than inside it.
        self._envelope_usd = 0.0

    @property
    def observed_dimensions(self) -> dict[str, str]:
        return dict(self._observed_dimensions)

    @property
    def envelope_cost(self) -> dict[str, float]:
        return {"cost": self._envelope_usd} if self._envelope_usd > 0 else {}

    def _observe_envelope(self, response_data: dict[str, Any]) -> None:
        self._observed_dimensions.update(response_pricing_dimensions(response_data))
        for envelope in (response_data, response_data.get("response")):
            if isinstance(envelope, dict):
                self._envelope_usd = max(
                    self._envelope_usd, _resolve_usd_cost({}, envelope)
                )

    def _estimate_input_tokens(self) -> int:
        if self._input_tokens is not None:
            return self._input_tokens
        if _is_decision_request(self.body):
            # litellm counts only messages, so {state, questions} would be ~0.
            self._input_tokens = _estimate_decision_input_tokens(self.body)
            return self._input_tokens
        # LiteLLM's generic image counter uses 85 low-detail tokens even for
        # 4o-mini. Use the same model-specific rules as the reservation.
        if next(inline_pictures(self.body), None) is not None:
            self._input_tokens = estimate_prompt_tokens(self.body, self.model_name)
            return self._input_tokens
        try:
            self._input_tokens = _count_with_litellm(
                self.model_name, self.body, include_legacy_prompt=True
            )
        except Exception as exc:
            self._input_tokens = estimate_prompt_tokens(self.body, self.model_name)
            logger.debug(
                "litellm request token count failed; using local estimator",
                extra={
                    "model": self.model_name,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "estimated_tokens": self._input_tokens,
                },
            )
        return self._input_tokens

    @property
    def output_text(self) -> str:
        return "".join(self._output_parts)

    def observe(self, response_data: object) -> None:
        if isinstance(response_data, dict):
            self._observe_envelope(response_data)
            event_type = response_data.get("type")
            if event_type in (
                "response.completed",
                "response.incomplete",
                "response.failed",
            ):
                response = response_data.get("response")
                if isinstance(response, dict) and isinstance(
                    response.get("output"), list
                ):
                    # Terminal output is a snapshot, not another text delta.
                    self._output_parts = _generated_text(
                        response["output"],
                        count_native_tool_output=self._count_native_tool_output,
                    )
                    return
            if isinstance(event_type, str) and event_type.endswith(".done"):
                # Responses API ``*.done`` events repeat text already streamed
                # via ``*.delta`` events; counting both would double-bill.
                return
        if _is_input_only_response(response_data):
            self._input_only = True
        self._output_parts.extend(
            _generated_text(
                response_data,
                count_native_tool_output=self._count_native_tool_output,
            )
        )

    def estimated_usage(self, model: str | None = None) -> dict[str, Any] | None:
        """Local usage estimate, or None when a text upstream generated nothing."""
        if not self.output_text and not self._input_only:
            return None
        return self.response_data(model)["usage"]

    def billing_data(
        self,
        response_data: dict[str, Any] | None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Use measured usage when present, otherwise a local estimate (none
        when the upstream generated nothing)."""
        if isinstance(response_data, dict):
            self._observe_envelope(response_data)
            usage = response_data.get("usage")
            if not isinstance(usage, dict):
                nested = response_data.get("response")
                usage = nested.get("usage") if isinstance(nested, dict) else None
            if isinstance(usage, dict) and usage:
                observed = self._observed_dimensions
                billing_usage = usage
                usage_dims = {
                    k: v
                    for k, v in observed.items()
                    if k != "service_tier" and k not in usage
                }
                if usage_dims:
                    billing_usage = {**usage, **usage_dims}
                result: dict[str, Any] = {
                    "model": model or response_data.get("model") or self.model_name,
                    "usage": billing_usage,
                    **self.envelope_cost,
                }
                if "service_tier" in observed:
                    result["service_tier"] = observed["service_tier"]
                return result
            if not self._output_parts:
                self.observe(response_data)
        fallback: dict[str, Any] = {
            "model": model or self.model_name or "unknown",
            "usage": self.estimated_usage(model),
            **self.envelope_cost,
        }
        if "service_tier" in self._observed_dimensions:
            fallback["service_tier"] = self._observed_dimensions["service_tier"]
        return fallback

    def response_data(self, model: str | None = None) -> dict[str, Any]:
        text = self.output_text
        try:
            output_tokens = (
                _count_text_with_litellm(self.model_name, text) if text else 0
            )
        except Exception as exc:
            output_tokens = len(text) // 3
            logger.debug(
                "litellm response token count failed; using local estimator",
                extra={
                    "model": self.model_name,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "estimated_tokens": output_tokens,
                },
            )

        input_tokens = max(0, int(self._estimate_input_tokens()))
        output_tokens = max(0, int(output_tokens))
        usage: dict[str, Any] = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "estimated": True,
        }
        for dim_key, dim_val in self._observed_dimensions.items():
            if dim_key != "service_tier":
                usage[dim_key] = dim_val
        result: dict[str, Any] = {
            "model": model or self.model_name or "unknown",
            "usage": usage,
        }
        if "service_tier" in self._observed_dimensions:
            result["service_tier"] = self._observed_dimensions["service_tier"]
        return result

    def openai_response_data(self, model: str | None = None) -> dict[str, Any]:
        """Same estimate in the OpenAI chat-completions usage dialect."""
        data = self.response_data(model)
        usage = data["usage"]
        openai_usage: dict[str, Any] = {
            "prompt_tokens": usage["input_tokens"],
            "completion_tokens": usage["output_tokens"],
            "total_tokens": usage["total_tokens"],
            "estimated": True,
        }
        for dim_key, dim_val in self._observed_dimensions.items():
            if dim_key != "service_tier":
                openai_usage[dim_key] = dim_val
        result: dict[str, Any] = {
            "model": data["model"],
            "usage": openai_usage,
        }
        if "service_tier" in data:
            result["service_tier"] = data["service_tier"]
        return result


def count_tokens_locally(
    request_body: bytes | None,
    model_obj: Model | None,
) -> Response:
    """Return an Anthropic-compatible count_tokens response without
    touching the upstream. Always returns 200; never raises."""
    body = _parse_request_body(request_body)

    model_name = _model_name(model_obj, body)

    input_tokens: int
    try:
        input_tokens = _count_with_litellm(model_name, body)
    except Exception as exc:
        messages = body.get("messages")
        fallback_messages = messages if isinstance(messages, list) else []
        input_tokens = estimate_tokens(fallback_messages)
        logger.debug(
            "litellm token_counter failed; using local estimator",
            extra={
                "model": model_name,
                "error": str(exc),
                "error_type": type(exc).__name__,
                "estimated_tokens": input_tokens,
            },
        )

    payload = {"input_tokens": max(0, int(input_tokens))}
    return Response(
        content=json.dumps(payload).encode(),
        status_code=200,
        media_type="application/json",
    )
