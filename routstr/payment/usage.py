"""Vendor-agnostic normalization of upstream usage objects.

Upstream providers report token usage in vendor dialects that differ in field
names and in whether cached tokens are included in the input count:

* OpenAI / Azure / xAI / Groq / Moonshot / Qwen / Gemini-compat: cache reads in
  ``prompt_tokens_details.cached_tokens``, included in ``prompt_tokens``.
* OpenRouter: same as OpenAI plus cache *writes* in
  ``prompt_tokens_details.cache_write_tokens``, also included in
  ``prompt_tokens``.
* litellm-normalized: same nesting, but names the write field
  ``prompt_tokens_details.cache_creation_tokens`` (and additionally mirrors the
  Anthropic top-level fields), with ``prompt_tokens`` as the grand total.
* Anthropic native: ``cache_read_input_tokens`` / ``cache_creation_input_tokens``
  top-level, additive to (not included in) ``input_tokens``.
* DeepSeek: ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``, with
  ``prompt_tokens = hit + miss``.
* OpenAI Responses API: ``input_tokens_details.cached_tokens`` (and
  ``cache_write_tokens``), included in ``input_tokens`` — same inclusive
  semantics as ``prompt_tokens``, but under the Responses API field names.
* xAI: OpenAI field names, but reasoning tokens are left out of
  ``completion_tokens`` / ``output_tokens`` and only counted in ``total_tokens``.

What decides whether cached tokens must be subtracted out of the input count is
**which prompt field the vendor uses**, not which cache field appears:

* ``prompt_tokens`` present -> cached + cache-write tokens are *included* in it
  (OpenAI family, DeepSeek, OpenRouter, litellm); subtract both so
  ``input_tokens`` holds only the regular-rate portion.
* ``input_tokens_details`` present -> OpenAI Responses API; ``input_tokens``
  *includes* cached + cache-write tokens, so subtract both. This disambiguates
  the field-name collision with Anthropic native, which never sends
  ``input_tokens_details``.
* only ``input_tokens`` (Anthropic native) -> cached tokens are *additive*;
  leave ``input_tokens`` untouched.

``normalize_usage`` maps all of them onto one canonical ``NormalizedUsage``
shape so billing code needs no vendor knowledge. The known dialects' field
names do not collide, so a single union parser is safe; a vendor whose fields
would genuinely conflict needs a dedicated branch here.
"""

import math
from dataclasses import dataclass
from typing import TypedDict

from pydantic.v1 import BaseModel

from .usage_multipliers import pricing_dimensions


class UsageSources(TypedDict):
    input_source: str
    output_source: str
    cache_read_source: str
    cache_creation_source: str


@dataclass(frozen=True)
class UsageFieldPresence:
    """Where each canonical usage count came from: reported, estimated or missing."""

    input_source: str = "missing"
    output_source: str = "missing"
    cache_read_source: str = "missing"
    cache_creation_source: str = "missing"

    def sources_dict(self) -> UsageSources:
        return {
            "input_source": self.input_source,
            "output_source": self.output_source,
            "cache_read_source": self.cache_read_source,
            "cache_creation_source": self.cache_creation_source,
        }

    def merged(self, other: "UsageFieldPresence") -> "UsageFieldPresence":
        def stronger(a: str, b: str) -> str:
            for label in ("reported", "estimated"):
                if label in (a, b):
                    return label
            return "missing"

        return UsageFieldPresence(
            input_source=stronger(self.input_source, other.input_source),
            output_source=stronger(self.output_source, other.output_source),
            cache_read_source=stronger(self.cache_read_source, other.cache_read_source),
            cache_creation_source=stronger(
                self.cache_creation_source, other.cache_creation_source
            ),
        )


class NormalizedUsage(BaseModel):
    """Canonical token usage: input_tokens never includes cached tokens."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cache_write_1h_tokens: int = 0
    web_search_requests: int = 0
    # Price-relevant variants the response reported, e.g. {"speed": "fast"}.
    pricing_dimensions: dict[str, str] = {}


def parse_token_count(value: object) -> int:
    """Parse a token count from various formats (int, float, str, bool).

    ``json.loads`` accepts bare ``Infinity``/``NaN`` and overflows ``1e999`` to
    ``inf``, so an upstream can put them on the wire. ``int()`` raises on both,
    which would turn a billing path into a 500; reject them like
    ``is_usable_rate`` does instead.
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if math.isfinite(value) else 0
    if isinstance(value, str):
        try:
            parsed = float(value)
        except (ValueError, OverflowError):
            return 0
        return max(0, int(parsed)) if math.isfinite(parsed) else 0
    return 0


def _is_parseable_token_count(value: object) -> bool:
    """Return whether a value is a usable non-negative token count."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    if isinstance(value, float):
        return math.isfinite(value) and value >= 0
    if isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError:
            return False
        return math.isfinite(parsed) and parsed >= 0
    return False


def _has_parseable_field(data: object, *fields: str) -> bool:
    if not isinstance(data, dict):
        return False
    return any(
        field in data and _is_parseable_token_count(data[field]) for field in fields
    )


def usage_field_presence(usage_data: object) -> UsageFieldPresence:
    """Label each raw usage count before numeric normalization.

    Explicit zero is reported, while an absent or unusable value is missing.
    """
    if not isinstance(usage_data, dict):
        return UsageFieldPresence()

    found = "estimated" if usage_data.get("estimated") is True else "reported"

    def source(present: bool) -> str:
        return found if present else "missing"

    prompt_details = usage_data.get("prompt_tokens_details")
    input_details = usage_data.get("input_tokens_details")
    return UsageFieldPresence(
        input_source=source(
            _has_parseable_field(usage_data, "prompt_tokens", "input_tokens")
        ),
        output_source=source(
            _has_parseable_field(usage_data, "completion_tokens", "output_tokens")
        ),
        cache_read_source=source(
            _has_parseable_field(usage_data, "cache_read_input_tokens")
            or _has_parseable_field(prompt_details, "cached_tokens")
            or _has_parseable_field(input_details, "cached_tokens")
            or _has_parseable_field(usage_data, "prompt_cache_hit_tokens")
        ),
        cache_creation_source=source(
            _has_parseable_field(usage_data, "cache_creation_input_tokens")
            or _has_parseable_field(
                prompt_details, "cache_creation_tokens", "cache_write_tokens"
            )
            or _has_parseable_field(input_details, "cache_write_tokens")
        ),
    )


def _first_token_count(usage_data: dict, *fields: str) -> int:
    """Return the first positive token count among the given fields."""
    for field in fields:
        value = parse_token_count(usage_data.get(field, 0))
        if value > 0:
            return value
    return 0


def _extract_cache_tokens(usage_data: dict) -> tuple[int, int]:
    """Pull (cache_read, cache_write) across all known dialects.

    Precedence (highest first), independent for reads and writes:

    * Anthropic top-level: ``cache_read_input_tokens`` /
      ``cache_creation_input_tokens``.
    * Nested ``prompt_tokens_details``: ``cached_tokens`` for reads;
      ``cache_creation_tokens`` (litellm), ``cache_write_tokens``
      (OpenRouter) or ``cache_creation_input_tokens`` (Venice) for writes.
    * Nested ``input_tokens_details`` (OpenAI Responses API): ``cached_tokens``
      for reads, ``cache_write_tokens`` for writes.
    * DeepSeek: ``prompt_cache_hit_tokens`` for reads (no write concept).
    """
    cache_read = parse_token_count(usage_data.get("cache_read_input_tokens", 0))
    cache_write = parse_token_count(usage_data.get("cache_creation_input_tokens", 0))

    prompt_details = usage_data.get("prompt_tokens_details")
    if isinstance(prompt_details, dict):
        if not cache_read:
            cache_read = parse_token_count(prompt_details.get("cached_tokens", 0))
        if not cache_write:
            cache_write = _first_token_count(
                prompt_details,
                "cache_creation_tokens",
                "cache_write_tokens",
                "cache_creation_input_tokens",
            )

    input_details = usage_data.get("input_tokens_details")
    if isinstance(input_details, dict):
        if not cache_read:
            cache_read = parse_token_count(input_details.get("cached_tokens", 0))
        if not cache_write:
            cache_write = parse_token_count(input_details.get("cache_write_tokens", 0))

    if not cache_read:
        # DeepSeek: prompt_tokens = prompt_cache_hit_tokens + prompt_cache_miss_tokens
        cache_read = parse_token_count(usage_data.get("prompt_cache_hit_tokens", 0))

    if not cache_read:
        # Together may report cached reads directly on the usage object.
        cache_read = parse_token_count(usage_data.get("cached_tokens", 0))

    return cache_read, cache_write


def _unfolded_reasoning_tokens(usage_data: dict, output_tokens: int) -> int:
    """Reasoning tokens the output count leaves out, or 0 when it has them.

    OpenAI counts reasoning inside the output tokens; xAI reports it beside
    them. Only the grand total tells the two apart, so reasoning is added just
    when ``total = prompt + output + reasoning`` holds exactly.
    """
    reasoning = 0
    for field in ("completion_tokens_details", "output_tokens_details"):
        details = usage_data.get(field)
        if isinstance(details, dict) and not reasoning:
            reasoning = parse_token_count(details.get("reasoning_tokens"))
    if not reasoning:
        return 0

    prompt_field = "prompt_tokens" if "prompt_tokens" in usage_data else "input_tokens"
    prompt_tokens = parse_token_count(usage_data.get(prompt_field))
    total_tokens = parse_token_count(usage_data.get("total_tokens"))
    if total_tokens != prompt_tokens + output_tokens + reasoning:
        return 0
    return reasoning


def normalize_usage(usage_data: object) -> NormalizedUsage | None:
    """Map a vendor usage dict onto the canonical shape, or None if absent.

    Cached reads and writes are subtracted from the input count exactly once,
    only for dialects whose input grand total already includes them: the
    ``prompt_tokens`` family (OpenAI chat completions, DeepSeek, OpenRouter,
    litellm) and the OpenAI Responses API (``input_tokens`` inclusive,
    identified by the presence of ``input_tokens_details``). Anthropic native
    reports them additively under ``input_tokens`` and is left untouched.

    Reasoning tokens reported outside the output count (xAI) are added to it,
    because they are billed at the output rate.
    """
    if not isinstance(usage_data, dict):
        return None

    output_tokens = _first_token_count(usage_data, "completion_tokens", "output_tokens")
    output_tokens += _unfolded_reasoning_tokens(usage_data, output_tokens)
    cache_read, cache_write = _extract_cache_tokens(usage_data)

    # ``prompt_tokens`` is the inclusive grand total; ``input_tokens`` (Anthropic
    # native) excludes cached tokens. The field chosen decides whether to subtract.
    if "prompt_tokens" in usage_data:
        input_tokens = parse_token_count(usage_data.get("prompt_tokens", 0))
        input_tokens = max(0, input_tokens - cache_read - cache_write)
    elif isinstance(usage_data.get("input_tokens_details"), dict):
        # OpenAI Responses API: ``input_tokens`` is also an inclusive grand
        # total (cached tokens are a subset of it), signalled by the nested
        # ``input_tokens_details`` object Anthropic native never sends.
        input_tokens = parse_token_count(usage_data.get("input_tokens", 0))
        input_tokens = max(0, input_tokens - cache_read - cache_write)
    else:
        input_tokens = parse_token_count(usage_data.get("input_tokens", 0))

    cache_creation = usage_data.get("cache_creation")
    cache_write_1h_tokens = (
        parse_token_count(cache_creation.get("ephemeral_1h_input_tokens"))
        if isinstance(cache_creation, dict)
        else 0
    )
    server_tool_use = usage_data.get("server_tool_use")
    web_search_requests = (
        parse_token_count(server_tool_use.get("web_search_requests"))
        if isinstance(server_tool_use, dict)
        else 0
    )

    return NormalizedUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        cache_write_1h_tokens=cache_write_1h_tokens,
        web_search_requests=web_search_requests,
        pricing_dimensions=pricing_dimensions(usage_data),
    )
