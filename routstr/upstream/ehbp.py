from __future__ import annotations

import asyncio
import json
import math
import time
import traceback
from dataclasses import dataclass, field, replace
from typing import AsyncIterator, Awaitable, Mapping, TypedDict
from urllib.parse import urlsplit, urlunsplit

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from ..auth import (
    ROUTSTR_FEE_PERCENT,
    ReservationSnapshot,
    _charge_reservation_rows,
    _claim_reservation_for_charge,
    _stop_reservation_heartbeat,
    _validate_reservation_snapshot,
    get_reservation_snapshot,
    payments_logger,
    release_reservation,
)
from ..core import get_logger
from ..core.db import (
    ApiKey,
    AsyncSession,
    accumulate_routstr_fee,
)
from ..core.db import (
    store_cashu_transaction_with_retry as store_cashu_transaction,
)
from ..core.error_scope import (
    ERROR_SCOPE_HEADER,
    ERROR_SCOPE_NODE,
    ERROR_SCOPE_UPSTREAM,
    UPSTREAM_ERROR_STATUS,
    client_code_for_upstream_error,
    client_status_for_upstream_error,
)
from ..core.exceptions import (
    EhbpEncryptedUpstreamError,
    EhbpTimeoutError,
    UpstreamError,
)
from ..core.settings import settings
from ..core.terminal_outcomes import (
    TerminalOutcomeContext,
    cashu_retained_msats,
    mark_terminal_outcome_unknown,
    record_terminal_outcome,
)
from ..deposits import Deposit
from ..payment import x_cashu_settlement
from ..payment.cost_calculation import (
    CostData,
    MaxCostData,
    calculate_cost,
    flat_request_pricing_active,
    unpriced_cost,
)
from ..payment.helpers import create_error_response
from ..payment.models import Model
from ..payment.usage import UsageFieldPresence, usage_field_presence
from ..wallet import (
    SPENT_TOKEN_CODES,
    NoSpendableMint,
    classify_redemption_error,
    recieve_token,
    send_token,
)
from .base import X_ROUTSTR_REFUND_ERROR_HEADER
from .model_paths import exposed_model_id
from .terminal_outcome_tracking import (
    record_x_cashu_terminal_outcome,
    terminal_outcome_context,
)
from .tinfoil_trailer import (
    StreamedTrailerResponse,
    TrailerResponse,
    forward_with_trailer,
    stream_with_trailer,
)

logger = get_logger(__name__)

# Provider-neutral confidential-inference defaults.  Tinfoil is the first
# EHBP implementation, but provider-specific routing, usage extraction and
# header policy belong in a profile so future TEE providers do not inherit
# Tinfoil-only assumptions.
_ENCLAVE_URL_HEADER = "X-Tinfoil-Enclave-Url"
_REQUEST_USAGE_HEADER = "X-Tinfoil-Request-Usage-Metrics"
_RESPONSE_USAGE_HEADER = "X-Tinfoil-Usage-Metrics"
_TINFOIL_PROVIDER_TYPE = "tinfoil"
_TINFOIL_ALLOWED_ENCLAVE_HOST_SUFFIX = ".tinfoil.sh"
_TINFOIL_ALLOWED_ENCLAVE_HOSTS = frozenset({"tinfoil.sh"})


_KEY_CONFIG_PROBLEM_TYPE = "urn:ietf:params:ehbp:error:key-config"

# Present only when the enclave encrypted the response body; the EHBP client
# derives its response keys from this nonce, so it must survive the relay.
_EHBP_RESPONSE_NONCE_HEADER = "ehbp-response-nonce"

# Response headers that describe the upstream connection's framing, not the
# payload. The EHBP stream is re-framed for the client, so these are dropped.
_HOP_BY_HOP_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "transfer-encoding",
        "trailer",
        "content-length",
    }
)


def _is_ehbp_key_config_response(resp: TrailerResponse) -> bool:
    """Check whether an upstream EHBP response is a key-config mismatch.

    The enclave returns ``422 application/problem+json`` with
    ``type=urn:ietf:params:ehbp:error:key-config`` when it cannot decrypt the
    request body — meaning the client's HPKE key is stale (the enclave rotated
    keys).  The proxy must pass this response through with its original
    content type so EHBP clients can detect it and trigger re-attestation.
    """
    if resp.status_code != 422:
        return False
    ct = ""
    for k, v in resp.headers:
        if k.lower() == "content-type":
            ct = v.lower()
            break
    media_type = ct.split(";", 1)[0].strip()
    if media_type != "application/problem+json":
        return False
    try:
        body = json.loads(resp.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    return isinstance(body, dict) and body.get("type") == _KEY_CONFIG_PROBLEM_TYPE


def _passthrough_key_config_response(resp: TrailerResponse) -> Response:
    """Return the enclave's key-config 422 with its original body and content
    type so the EHBP client's ``KeyConfigMismatchError`` detection fires.

    Only the content type is forwarded. ``Ehbp-Response-Nonce`` must be
    dropped: a nonce only carries meaning for an *encrypted* response body,
    and the stock ``ehbp`` client (``shouldDecryptResponse``) checks for the
    nonce *before* checking for a key-config mismatch — forwarding it would
    send that client down the decrypt path on this plaintext error body, so
    the re-attestation loop would never fire. Content-length is recomputed
    from the body, and upstream-internal headers are filtered out.
    """
    return Response(
        content=resp.body,
        status_code=422,
        headers={"content-type": "application/problem+json"},
        media_type="application/problem+json",
    )


def _is_ehbp_encrypted_response(resp: TrailerResponse) -> bool:
    """Check whether an upstream response body is EHBP-encrypted.

    ``Ehbp-Response-Nonce`` is emitted only when the enclave encrypted the
    body — for successful responses and for error responses alike. Without the
    nonce the reply never reached an enclave (router/gateway/proxy rejection)
    and is plaintext, so it must keep the usual proxy-side error handling.
    """
    for key, value in resp.headers:
        if key.lower() == _EHBP_RESPONSE_NONCE_HEADER:
            return bool(value.strip())
    return False


def _passthrough_encrypted_response(resp: TrailerResponse) -> Response:
    """Reconstruct an encrypted enclave reply so the EHBP client can decrypt it.

    The client decrypts any response that carries ``Ehbp-Response-Nonce``, so
    the status, the ciphertext body and that header must be relayed verbatim.
    Connection-framing headers are dropped because the body is re-framed by
    this proxy; ``X-Routstr-Error-Scope`` is (re)set so callers and cooldown
    accounting still attribute the failure to the provider hop.
    """
    headers = {
        key: value
        for key, value in resp.headers
        if key.lower() not in _HOP_BY_HOP_RESPONSE_HEADERS
        and key.lower() != ERROR_SCOPE_HEADER.lower()
    }
    headers[ERROR_SCOPE_HEADER] = ERROR_SCOPE_UPSTREAM
    return Response(
        content=resp.body,
        status_code=resp.status_code,
        headers=headers,
    )


def _normalize_upstream_model_id(model_id: str | None) -> str:
    """Normalize casing and whitespace for upstream identity comparisons."""
    if not model_id:
        return ""
    return model_id.strip().lower()


# Headers that must not be forwarded to the upstream enclave.
_PROXY_ONLY_HEADERS = frozenset(
    {
        "x-routstr-model",
        "x-tinfoil-enclave-url",
        "x-tinfoil-request-usage-metrics",
    }
)

# Namespace prefix the routstr catalog applies to Tinfoil models
# (e.g. ``tinfoil-deepseek-v4-1-flash``). The SDK strips this prefix for the
# encrypted body (``getTinfoilUpstreamModelId`` in client/TinfoilSecure.ts), so
# the enclave always reports the *bare* upstream model id in the usage-metrics
# header even though the routstr model id and ``forwarded_model_id`` carry it.
TINFOIL_MODEL_PREFIX = "tinfoil-"


def parse_tinfoil_usage_metrics(
    header_value: str | None, *, allow_partial: bool = False
) -> dict | None:
    """Parse ``X-Tinfoil-Usage-Metrics`` into an OpenAI-style usage dict.

    The header format is::

        prompt=<n>,completion=<n>,total=<n>[,cached_prompt_tokens=<n>,
        uncached_prompt_tokens=<n>][,model=<name>][,cost_usd=<usd>]

    ``prompt`` is the inclusive prompt total and ``cached_prompt_tokens`` is
    the cache-read portion included within it. Routstr maps these to
    ``prompt_tokens`` and ``cache_read_input_tokens`` so ``normalize_usage``
    can subtract the cached read from the prompt total (OpenAI-family
    semantics). ``cost_usd`` is parsed as a float and kept for logging/
    cross-checking only — billing uses the token path.

    The ``model`` field (added in tinfoilsh/confidential-model-router PR #385)
    is extracted as a string so callers can compare the served model against
    the requested one and adjust pricing.

    Returns a dict suitable for :func:`calculate_cost`, or ``None`` when the
    header is absent or malformed.
    """
    if not header_value:
        return None

    int_parts: dict[str, int] = {}
    model: str | None = None
    cost_usd: float | None = None

    for item in header_value.split(","):
        key, sep, value = item.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if key == "model":
            model = value
            continue
        if key == "cost_usd":
            try:
                cost_usd = float(value)
            except (ValueError, TypeError):
                cost_usd = None
            continue
        try:
            int_parts[key] = int(value)
        except (ValueError, TypeError):
            continue

    prompt = int_parts.get("prompt")
    completion = int_parts.get("completion")
    if (prompt is None or completion is None) and not allow_partial:
        logger.warning(
            "Failed to parse X-Tinfoil-Usage-Metrics header",
            extra={
                "header_value": header_value,
                "parsed_parts": int_parts,
            },
        )
        return None

    result: dict[str, int | float | str] = {}
    if prompt is not None:
        result["prompt_tokens"] = prompt
    if completion is not None:
        result["completion_tokens"] = completion
    if "total" in int_parts:
        result["total_tokens"] = int_parts["total"]
    if "cached_prompt_tokens" in int_parts:
        result["cache_read_input_tokens"] = int_parts["cached_prompt_tokens"]
    if "uncached_prompt_tokens" in int_parts:
        result["uncached_prompt_tokens"] = int_parts["uncached_prompt_tokens"]
    if cost_usd is not None:
        result["cost_usd"] = cost_usd
    if model:
        result["model"] = model
    return result


def _tinfoil_usage_presence(header_value: str | None) -> UsageFieldPresence:
    return usage_field_presence(
        parse_tinfoil_usage_metrics(header_value, allow_partial=True)
    )


def _context_with_presence(
    context: TerminalOutcomeContext,
    presence: UsageFieldPresence,
) -> TerminalOutcomeContext:
    return replace(context, **presence.sources_dict())


def _context_with_served_model(
    context: TerminalOutcomeContext,
    cost_info: dict,
) -> TerminalOutcomeContext:
    identifier = cost_info.pop("actual_model_identifier", None)
    served_identifier = cost_info.pop("served_model_identifier", None)
    context = replace(
        context,
        served_model_identifier=served_identifier or context.served_model_identifier,
        pricing_source=cost_info.get("pricing_source", "missing"),
    )
    unresolved = bool(cost_info.pop("actual_model_unresolved", False))
    if identifier or unresolved:
        return replace(context, model_identifier=identifier)
    return context


def _cost_info_presence(cost_info: Mapping[str, object]) -> UsageFieldPresence:
    return UsageFieldPresence(
        input_source=str(cost_info.get("input_source", "missing")),
        output_source=str(cost_info.get("output_source", "missing")),
        cache_read_source=str(cost_info.get("cache_read_source", "missing")),
        cache_creation_source=str(cost_info.get("cache_creation_source", "missing")),
    )


def _get_header_case_insensitive(
    headers: Mapping[str, str], header_name: str
) -> str | None:
    header_name_lower = header_name.lower()
    for key, value in headers.items():
        if key.lower() == header_name_lower:
            return value
    return None


def _validated_tinfoil_enclave_base_url(enclave_url: str) -> str | None:
    """Validate and normalize a Tinfoil enclave base URL.

    ``X-Tinfoil-Enclave-Url`` is client supplied. Treating it as an arbitrary
    forwarding destination would let callers turn Routstr into an SSRF proxy and
    exfiltrate upstream Authorization headers. Only HTTPS URLs on Tinfoil-owned
    hostnames are accepted.
    """
    try:
        parsed = urlsplit(enclave_url.strip())
        port = parsed.port
    except (TypeError, ValueError):
        return None

    hostname = parsed.hostname
    if not hostname:
        return None

    host = hostname.rstrip(".").lower()
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username or parsed.password:
        return None
    if port not in (None, 443):
        return None
    if host not in _TINFOIL_ALLOWED_ENCLAVE_HOSTS and not host.endswith(
        _TINFOIL_ALLOWED_ENCLAVE_HOST_SUFFIX
    ):
        return None

    # Preserve an optional base path but discard query/fragment. The request
    # query string is forwarded separately via ``prepare_params``.
    netloc = host if port is None else f"{host}:{port}"
    return urlunsplit(("https", netloc, parsed.path.rstrip("/"), "", ""))


def _resolve_ehbp_target_url(
    target_url: str,
    headers: Mapping[str, str],
    provider_type: str | None = None,
    profile: "ConfidentialInferenceProfile | None" = None,
) -> str:
    """Resolve the provider-approved destination for an EHBP request.

    Tinfoil can send the actual enclave URL in ``X-Tinfoil-Enclave-Url`` when
    the SDK is pointed at a Routstr proxy.  A provider profile must explicitly
    opt in to client-supplied target overrides and constrain the destination;
    otherwise the header is ignored so callers cannot redirect other providers
    or leak upstream API keys.

    The provider builds the request path through
    :meth:`~routstr.upstream.base.BaseUpstreamProvider.build_ehbp_request_path`.
    The override supplies the host and optional base path. If that base path
    already ends in ``/v1``, do not append the provider's version twice.
    Appending the caller's raw path instead would lose the provider's prefix
    for clients that post to ``/chat/completions``.
    """
    override_header = (
        profile.client_target_url_header if profile else _ENCLAVE_URL_HEADER
    )
    if not override_header:
        return target_url
    enclave_url = _get_header_case_insensitive(headers, override_header)
    if not enclave_url:
        return target_url

    if profile is None:
        if provider_type != _TINFOIL_PROVIDER_TYPE:
            logger.warning(
                "Ignoring EHBP target override for provider without profile",
                extra={"provider": provider_type or "unknown"},
            )
            return target_url
        validated_base_url = _validated_tinfoil_enclave_base_url(enclave_url)
    elif not profile.allow_client_target_override:
        logger.warning(
            "Ignoring EHBP target override for provider profile",
            extra={"provider": provider_type or "unknown"},
        )
        return target_url
    else:
        validated_base_url = _validated_confidential_target_url(enclave_url, profile)

    if validated_base_url is None:
        logger.warning(
            "Rejected invalid EHBP target override",
            extra={"provider": provider_type or "unknown"},
        )
        raise UpstreamError(
            f"Invalid {override_header}: target is not allowed for this provider",
            status_code=400,
        )

    target_path = urlsplit(target_url).path
    if validated_base_url.endswith("/v1") and target_path.startswith("/v1/"):
        target_path = target_path[3:]
    return f"{validated_base_url}{target_path}"


def _validated_confidential_target_url(
    enclave_url: str, profile: "ConfidentialInferenceProfile"
) -> str | None:
    # Client target overrides are Tinfoil-only for now. Future confidential
    # inference providers must add their own constrained validator here before
    # opting into ``allow_client_target_override``.
    if profile.client_target_url_header == _ENCLAVE_URL_HEADER:
        return _validated_tinfoil_enclave_base_url(enclave_url)
    return None


def _strip_proxy_headers(
    headers: dict[str, str],
    profile: "ConfidentialInferenceProfile | None" = None,
) -> dict[str, str]:
    """Remove proxy-routing headers that must not reach the upstream enclave."""
    proxy_only_headers = profile.proxy_only_headers if profile else _PROXY_ONLY_HEADERS
    clean = {}
    for key, value in headers.items():
        if key.lower() not in proxy_only_headers:
            clean[key] = value
    return clean


def _prepare_ehbp_upstream_headers(
    headers: dict[str, str],
    target_headers: Mapping[str, str],
    profile: "ConfidentialInferenceProfile | None" = None,
) -> dict[str, str]:
    """Merge safe request headers with provider-controlled EHBP target headers.

    Client-supplied proxy control headers must be stripped, but provider-added
    target headers such as ``X-Tinfoil-Request-Usage-Metrics: true`` must still
    reach the upstream enclave. Strip first, then merge target headers so
    callers cannot spoof proxy controls while providers can opt into protocol
    features.
    """
    return {**_strip_proxy_headers(headers, profile), **dict(target_headers)}


class _CostTokenCounts(TypedDict):
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int


def _build_cost_info(
    total_msats: int,
    input_tokens: int = 0,
    output_tokens: int = 0,
    input_msats: int = 0,
    output_msats: int = 0,
    cache_read_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_read_msats: int = 0,
    cache_creation_msats: int = 0,
    total_usd: float = 0.0,
    actual_model: str | None = None,
    actual_model_identifier: str | None = None,
    actual_model_unresolved: bool = False,
    usage_presence: UsageFieldPresence | None = None,
    served_model_identifier: str | None = None,
    pricing_source: str = "missing",
) -> dict:
    """Build a cost-info dict with token counts and per-token-type costs.

    When ``actual_model`` is set (the served model differs from the requested
    one), it is included in the returned dict so callers can use it for billing
    finalization and logging.
    """
    presence = usage_presence if usage_presence is not None else UsageFieldPresence()
    result: dict[str, object] = {
        "total_msats": total_msats,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "input_msats": input_msats,
        "output_msats": output_msats,
        "cache_read_input_tokens": cache_read_input_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
        "cache_read_msats": cache_read_msats,
        "cache_creation_msats": cache_creation_msats,
        "total_usd": total_usd,
        **presence.sources_dict(),
        "pricing_source": pricing_source,
    }
    if served_model_identifier:
        result["served_model_identifier"] = served_model_identifier
    if actual_model:
        result["actual_model"] = actual_model
    if actual_model_identifier:
        result["actual_model_identifier"] = actual_model_identifier
    if actual_model_unresolved:
        result["actual_model_unresolved"] = True
    return result


def _inject_cost_response_headers(headers: dict[str, str], cost_info: dict) -> None:
    """Add per-request cost headers to an EHBP response.

    Since EHBP response bodies are opaque encrypted blobs, cost cannot be
    injected into the JSON body. Instead, it goes into response headers that
    the client/Tinfoil SDK can read without decrypting.
    """
    headers["X-Routstr-Cost-Msats"] = str(cost_info["total_msats"])
    if "computed_msats" in cost_info:
        headers["X-Routstr-Computed-Cost-Msats"] = str(cost_info["computed_msats"])
    headers["X-Routstr-Input-Cost-Msats"] = str(cost_info["input_msats"])
    headers["X-Routstr-Output-Cost-Msats"] = str(cost_info["output_msats"])
    headers["X-Routstr-Cache-Read-Msats"] = str(cost_info.get("cache_read_msats", 0))
    headers["X-Routstr-Cache-Creation-Msats"] = str(
        cost_info.get("cache_creation_msats", 0)
    )


async def _compute_ehbp_actual_cost(
    usage_header: str | None,
    model_obj: Model,
    max_cost_for_model: int,
) -> dict:
    """Compute the actual cost in msats from Tinfoil usage metrics.

    When usage is present, non-flat pricing clamps the result to
    ``[min_request_msat, max_cost_for_model]``. Missing or unpriceable usage returns zero: encrypted
    EHBP bodies cannot be estimated locally, and the authorization ceiling is
    not evidence of consumption.

    When the usage-metrics header includes ``model=<name>`` and it differs
    from ``model_obj.id``, the actual served model's pricing is used for the
    cost calculation. The returned dict includes an ``"actual_model"`` key
    in that case so callers can use it for billing finalization.

    Returns a dict with ``total_msats``, ``input_tokens``, ``output_tokens``,
    ``total_tokens``, ``input_msats``, and ``output_msats`` (and optionally
    ``actual_model``).
    """
    presence = _tinfoil_usage_presence(usage_header)
    usage_dict = parse_tinfoil_usage_metrics(usage_header)
    unpriced = unpriced_cost(
        {"usage": parse_tinfoil_usage_metrics(usage_header, allow_partial=True)},
        presence,
    )
    fallback_tokens: _CostTokenCounts = {
        "input_tokens": unpriced.input_tokens,
        "output_tokens": unpriced.output_tokens,
        "cache_read_input_tokens": unpriced.cache_read_input_tokens,
        "cache_creation_input_tokens": unpriced.cache_creation_input_tokens,
    }
    if usage_dict is None:
        return _build_cost_info(0, usage_presence=presence, **fallback_tokens)

    # The enclave may serve a different model than the one requested (e.g.
    # due to failover).  The usage-metrics header's ``model=<name>`` carries
    # the actual upstream model ID (e.g. ``glm-5-2``), which may differ from
    # the client-facing ``model_obj.id`` (e.g. ``tinfoil-glm-5-2``) even when
    # the correct model was served — the alias is resolved through
    # ``model_obj.forwarded_model_id``.  Only when the served model differs
    # from the expected upstream ID do we treat it as a real mismatch and
    # look up the actual model's pricing.
    actual_model: str | None = usage_dict.pop("model", None)  # type: ignore[arg-type]
    served_model_identifier = (
        actual_model or model_obj.forwarded_model_id or model_obj.id
    )
    actual_model_identifier: str | None = None
    actual_model_unresolved = False
    pricing_model_id = model_obj.id
    # Bill the model we actually routed to. Passing only the model *string*
    # to calculate_cost makes it re-derive pricing from the global alias map,
    # which resolves the id to the best-ranked candidate — not the serving
    # one.  Tinfoil's catalog id (e.g. ``deepseek-v4-1-flash``) is also a
    # cross-provider alias, and that cheaper candidate has no cache rate, so
    # the cache discount silently disappeared (and the request was
    # undercharged).  Hand calculate_cost the identity it cannot reconstruct.
    pricing_model_obj: Model = model_obj
    expected_upstream_model = model_obj.forwarded_model_id or model_obj.id
    expected_identity = _normalize_upstream_model_id(expected_upstream_model)
    served_identity = _normalize_upstream_model_id(actual_model)

    # Ignore casing and surrounding whitespace when comparing the model
    # reported by the enclave with the expected upstream model. Version
    # suffixes remain part of the identity because a configured
    # ``forwarded_model_id`` may intentionally include one.
    if actual_model and served_identity != expected_identity:
        from ..proxy import get_model_instance

        # ``forwarded_model_id`` values are registered as routable aliases in
        # the global model map. The resolved object can belong to a different
        # provider and therefore have a different client-facing ``id`` while
        # still representing the same upstream model.
        #
        # The enclave reports the *bare* upstream id, but the routstr model is
        # namespaced ``tinfoil-`` (and the SDK strips that prefix for the
        # encrypted body). Resolve the served id within the same namespace
        # first: a same-model report then maps back onto the requested Tinfoil
        # model, and a genuine failover lands on the actually-served Tinfoil
        # model — instead of the cheaper cross-provider model the bare id
        # would resolve to in the global map.
        namespaced_served = actual_model
        if expected_upstream_model.startswith(
            TINFOIL_MODEL_PREFIX
        ) and not actual_model.startswith(TINFOIL_MODEL_PREFIX):
            namespaced_served = TINFOIL_MODEL_PREFIX + actual_model

        actual_model_obj = get_model_instance(namespaced_served)
        if actual_model_obj is None and namespaced_served != actual_model:
            actual_model_obj = get_model_instance(actual_model)
        if actual_model_obj is None:
            logger.warning(
                "EHBP served model not found in registry, falling back "
                "to requested model for pricing",
                extra={
                    "requested_model": model_obj.id,
                    "expected_upstream_model": expected_upstream_model,
                    "actual_model": actual_model,
                },
            )
            actual_model_unresolved = True
            actual_model = None
        else:
            resolved_upstream_model = (
                actual_model_obj.forwarded_model_id or actual_model_obj.id
            )
            resolved_identity = _normalize_upstream_model_id(resolved_upstream_model)
            if resolved_identity != expected_identity:
                logger.info(
                    "EHBP served model differs from requested, using actual "
                    "model for pricing",
                    extra={
                        "requested_model": model_obj.id,
                        "expected_upstream_model": expected_upstream_model,
                        "actual_model": actual_model,
                        "resolved_upstream_model": resolved_upstream_model,
                    },
                )
                pricing_model_id = actual_model_obj.id
                pricing_model_obj = actual_model_obj
                actual_model_identifier = exposed_model_id(actual_model_obj)
            else:
                # A different registry/client alias resolved to the same
                # upstream model; retain the requested model's pricing.
                actual_model = None
    else:
        # Models match or no model in header — use requested model's pricing.
        actual_model = None

    try:
        cost = await calculate_cost(
            {"model": pricing_model_id, "usage": usage_dict},
            max_cost_for_model,
            pricing_model_obj,
        )
    except Exception as e:
        logger.warning(
            "EHBP usage cost calculation failed; releasing instead of charging max cost",
            extra={
                "model": pricing_model_id,
                "error": str(e),
                "usage": usage_dict,
            },
        )
        return _build_cost_info(
            0,
            **fallback_tokens,
            actual_model=actual_model,
            actual_model_identifier=actual_model_identifier,
            served_model_identifier=served_model_identifier,
            actual_model_unresolved=actual_model_unresolved,
            usage_presence=presence,
        )

    if isinstance(cost, MaxCostData):
        logger.warning(
            "EHBP calculate_cost returned MaxCostData (no usable pricing); "
            "releasing instead of charging max cost",
            extra={
                "model": pricing_model_id,
                "max_cost_for_model": max_cost_for_model,
                "usage": usage_dict,
                "cost_total_msats": cost.total_msats,
            },
        )
        return _build_cost_info(
            0,
            **fallback_tokens,
            actual_model=actual_model,
            actual_model_identifier=actual_model_identifier,
            served_model_identifier=served_model_identifier,
            actual_model_unresolved=actual_model_unresolved,
            usage_presence=presence,
        )
    if isinstance(cost, CostData):
        actual = int(cost.total_msats)
        if not flat_request_pricing_active():
            actual = max(actual, int(settings.min_request_msat))
        clamped = min(actual, max_cost_for_model)
        logger.info(
            "EHBP actual cost computed from usage metrics",
            extra={
                "model": pricing_model_id,
                "usage": usage_dict,
                "cost_total_msats": cost.total_msats,
                "clamped_msats": clamped,
                "max_cost_for_model": max_cost_for_model,
            },
        )
        return _build_cost_info(
            total_msats=clamped,
            input_tokens=cost.input_tokens,
            output_tokens=cost.output_tokens,
            input_msats=cost.input_msats,
            output_msats=cost.output_msats,
            cache_read_input_tokens=cost.cache_read_input_tokens,
            cache_creation_input_tokens=cost.cache_creation_input_tokens,
            cache_read_msats=cost.cache_read_msats,
            cache_creation_msats=cost.cache_creation_msats,
            total_usd=cost.total_usd,
            pricing_source=cost.pricing_source,
            actual_model=actual_model,
            actual_model_identifier=actual_model_identifier,
            served_model_identifier=served_model_identifier,
            actual_model_unresolved=actual_model_unresolved,
            usage_presence=presence,
        )
    # CostDataError
    logger.warning(
        "EHBP usage cost calculation error; releasing instead of charging max cost",
        extra={
            "model": pricing_model_id,
            "error": getattr(cost, "message", str(cost)),
        },
    )
    return _build_cost_info(
        0,
        **fallback_tokens,
        actual_model=actual_model,
        actual_model_identifier=actual_model_identifier,
        served_model_identifier=served_model_identifier,
        actual_model_unresolved=actual_model_unresolved,
        usage_presence=presence,
    )


def _extract_usage_from_response(
    resp_headers: list[tuple[str, str]],
    trailers: list[tuple[str, str]],
    usage_header_name: str | None = _RESPONSE_USAGE_HEADER,
) -> str | None:
    """Find provider usage metrics in response headers or trailers.

    Non-streaming responses put usage in a response header. Streaming responses
    put it in an HTTP trailer. httpx/httpcore silently discard trailers, so we
    use h11 directly when forwarding EHBP requests.
    """
    if not usage_header_name:
        return None
    usage_header_name_lower = usage_header_name.lower()
    for k, v in resp_headers:
        if k.lower() == usage_header_name_lower:
            return v
    for k, v in trailers:
        if k.lower() == usage_header_name_lower:
            return v
    return None


@dataclass(frozen=True)
class ConfidentialInferenceProfile:
    """Provider-neutral policy for encrypted/confidential inference forwarding."""

    usage_response_header: str | None = None
    client_target_url_header: str | None = None
    allow_client_target_override: bool = False
    proxy_only_headers: frozenset[str] = _PROXY_ONLY_HEADERS


@dataclass(frozen=True)
class EHBPForwardingTarget:
    """Provider-specific destination for an EHBP opaque request."""

    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    profile: ConfidentialInferenceProfile | None = None


async def _release_failed_ehbp_charge(
    reservation: ReservationSnapshot, session: AsyncSession
) -> None:
    if await release_reservation(reservation, session, reservation.reserved_msats):
        return
    await _stop_reservation_heartbeat(reservation.release_id)
    logger.critical(
        "Failed to release EHBP reservation after rejected charge",
        extra={"reservation_id": reservation.release_id},
    )


async def _record_ehbp_settlement(
    operation: Awaitable[int],
    *,
    key: ApiKey,
    model_id: str,
    settlement_type: str,
) -> int:
    """Expose EHBP settlement latency alongside normal request settlement."""
    started = time.perf_counter()
    # A rollback can expire the ORM instance, so capture this before the operation.
    key_log_hash = key.hashed_key[:8] + "..."
    succeeded = False
    try:
        result = await operation
        succeeded = True
        return result
    finally:
        logger.info(
            "Payment settlement finished",
            extra={
                "key_hash": key_log_hash,
                "model": model_id,
                "settlement_type": settlement_type,
                "settlement_duration_ms": round(
                    (time.perf_counter() - started) * 1000, 2
                ),
                "settlement_succeeded": succeeded,
            },
        )


async def finalize_ehbp_actual_cost_payment(
    key: ApiKey,
    session: AsyncSession,
    reserved_cost_for_model: int,
    model_id: str,
    cost_info: dict,
    reservation_snapshot: ReservationSnapshot | None = None,
    terminal_outcome: TerminalOutcomeContext | None = None,
) -> int:
    """Finalize an EHBP bearer request using clamped provider usage metrics."""
    reservation = reservation_snapshot or await get_reservation_snapshot(key, session)
    await _validate_reservation_snapshot(key, reservation, session)
    if not await _claim_reservation_for_charge(reservation, session):
        return 0
    reserved_cost_for_model = reservation.reserved_msats
    key_hash = key.hashed_key
    billing_key_hash = key_hash
    total_cost_msats = max(
        0, int(cost_info.get("total_msats", reserved_cost_for_model))
    )
    now = int(time.time())

    charged = await _charge_reservation_rows(
        session,
        billing_key_hash=billing_key_hash,
        reserved_msats=reserved_cost_for_model,
        charge_msats=total_cost_msats,
    )
    if not charged:
        logger.error(
            "Failed to finalize EHBP usage-based payment",
            extra={
                "key_hash": key_hash[:8] + "...",
                "billing_key_hash": billing_key_hash[:8] + "...",
                "model": model_id,
                "reserved_cost_for_model": reserved_cost_for_model,
                "total_cost_msats": total_cost_msats,
            },
        )
        await _release_failed_ehbp_charge(reservation, session)
        return 0

    try:
        await session.commit()
    except BaseException:
        if terminal_outcome is not None:
            mark_terminal_outcome_unknown(terminal_outcome, "ehbp_commit_ambiguous")
        raise
    if terminal_outcome is not None:
        record_terminal_outcome(
            _context_with_presence(
                _context_with_served_model(terminal_outcome, cost_info),
                _cost_info_presence(cost_info),
            ),
            input_tokens=cost_info.get("input_tokens", 0),
            output_tokens=cost_info.get("output_tokens", 0),
            cache_read_input_tokens=cost_info.get("cache_read_input_tokens", 0),
            cache_creation_input_tokens=cost_info.get("cache_creation_input_tokens", 0),
            revenue_msats=total_cost_msats,
        )
    await _stop_reservation_heartbeat(reservation.release_id)
    await session.refresh(key)

    if total_cost_msats > 0 and ROUTSTR_FEE_PERCENT > 0:
        fee_msats = math.ceil(total_cost_msats * ROUTSTR_FEE_PERCENT / 100)
        try:
            await accumulate_routstr_fee(session, fee_msats)
        except Exception as e:
            logger.warning(
                "Failed to accumulate Routstr fee for EHBP request",
                extra={"error": str(e), "fee_msats": fee_msats},
            )

    payments_logger.info(
        "FINALIZE",
        extra={
            "event": "finalize",
            "key_hash": key.hashed_key[:8] + "...",
            "billing_key_hash": key.hashed_key[:8] + "...",
            "model": model_id,
            "cost_reserved": reserved_cost_for_model,
            "cost_charged": total_cost_msats,
            "input_tokens": cost_info.get("input_tokens", 0),
            "output_tokens": cost_info.get("output_tokens", 0),
            # Cache splits are only knowable when the enclave reports
            # ``cached_prompt_tokens``; absent that they are a measured zero on
            # the token counts the provider did report (not an unknown), so the
            # event key set stays stable for usage-analytics consumers.
            "cache_read_input_tokens": cost_info.get("cache_read_input_tokens", 0),
            "cache_creation_input_tokens": cost_info.get(
                "cache_creation_input_tokens", 0
            ),
            "cache_read_msats": cost_info.get("cache_read_msats", 0),
            "cache_creation_msats": cost_info.get("cache_creation_msats", 0),
            "balance": key.balance,
            "reserved_balance": key.reserved_balance,
            "total_spent": key.total_spent,
            "finalize_type": "ehbp_usage",
            "finalized_at": now,
        },
    )
    return total_cost_msats


async def finalize_ehbp_max_cost_payment(
    key: ApiKey,
    session: AsyncSession,
    max_cost_for_model: int,
    model_id: str,
    reservation_snapshot: ReservationSnapshot | None = None,
    terminal_outcome: TerminalOutcomeContext | None = None,
    usage_data: dict | None = None,
) -> int:
    """Release an unmeasured EHBP request without charging its reservation.

    The legacy name is retained for compatibility with internal callers. EHBP
    responses are encrypted, so no local estimate is possible when the trusted
    usage header/trailer is absent.
    """
    reservation = reservation_snapshot or await get_reservation_snapshot(key, session)
    await _validate_reservation_snapshot(key, reservation, session)
    key_log_hash = key.hashed_key[:8] + "..."
    try:
        released = await release_reservation(
            reservation,
            session,
            reservation.reserved_msats,
            idempotent_success=False,
        )
    except BaseException:
        if terminal_outcome is not None:
            mark_terminal_outcome_unknown(
                terminal_outcome, "ehbp_release_commit_ambiguous"
            )
        raise
    if not released:
        await _stop_reservation_heartbeat(reservation.release_id)
    if released and terminal_outcome is not None:
        usage = unpriced_cost({"usage": usage_data})
        record_terminal_outcome(
            terminal_outcome,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_input_tokens=usage.cache_read_input_tokens,
            cache_creation_input_tokens=usage.cache_creation_input_tokens,
            revenue_msats=0,
        )
    logger.warning(
        "Released unmeasured EHBP reservation without charging max cost",
        extra={
            "key_hash": key_log_hash,
            "model": model_id,
            "max_cost_for_model": max_cost_for_model,
        },
    )
    return 0


class EhbpRefundStorageError(Exception):
    def __init__(self, token: str) -> None:
        super().__init__("Refund token created but transaction storage failed")
        self.token = token


async def send_cashu_refund(
    amount: int,
    unit: str,
    mint: str | None = None,
    request_id: str | None = None,
) -> str:
    """Create a Cashu refund token and record the outgoing transaction."""
    refund_token = await send_token(amount, unit=unit, mint_url=mint)
    try:
        await store_cashu_transaction(
            token=refund_token,
            amount=amount,
            unit=unit,
            mint_url=mint,
            typ="out",
            request_id=request_id,
        )
    except Exception as error:
        raise EhbpRefundStorageError(refund_token) from error
    return refund_token


def _ehbp_refund_failed_response(
    request: Request, refund_token: str | None, refund_reopened: bool
) -> Response:
    if refund_token is not None:
        response = create_error_response(
            "upstream_error",
            "EHBP request failed after token redemption; refunded token",
            UPSTREAM_ERROR_STATUS,
            request=request,
            error_scope=ERROR_SCOPE_UPSTREAM,
        )
        response.headers["X-Cashu"] = refund_token
        return response
    return create_error_response(
        "internal_error",
        "Refund failed; claim it later at /v1/balance/refund with the original "
        "X-Cashu token. Do not resend it as payment."
        if refund_reopened
        else "Refund failed; contact the operator with this request_id. "
        "Do not resend the original payment token.",
        500,
        request=request,
        code="refund_failed",
        error_scope=ERROR_SCOPE_NODE,
    )


def _msats_to_unit_amount(msats: int, unit: str) -> int:
    if unit == "msat":
        return msats
    if unit == "sat":
        return (msats + 999) // 1000
    raise ValueError(f"Invalid unit: {unit}")


async def _drain_streamed_response(
    resp: StreamedTrailerResponse,
) -> TrailerResponse:
    """Read a streamed response to completion and return it buffered.

    Used only on the error path, where the whole (encrypted) body must be
    relayed so the EHBP client can decrypt the failure reason.
    """
    chunks: list[bytes] = []
    try:
        async for chunk in resp.body:
            chunks.append(chunk)
    finally:
        try:
            trailers = await resp.trailers
        except Exception:  # noqa: BLE001 - error paths must not mask the status
            trailers = []
    return TrailerResponse(
        status_code=resp.status_code,
        headers=resp.headers,
        body=b"".join(chunks),
        trailers=trailers,
    )


def _relay_ehbp_error_response(
    resp: TrailerResponse,
    *,
    model_obj: Model,
    provider_type: str,
    path: str,
) -> Response:
    """Relay an EHBP upstream failure exactly as the buffered path does.

    An EHBP enclave encrypts error bodies too, so this relay cannot decode
    them. Decoding the bytes as UTF-8 would log and return mojibake, hiding the
    real failure from the caller.
    """
    encrypted_response = _is_ehbp_encrypted_response(resp)
    body_preview = (
        f"<{len(resp.body)} bytes of EHBP ciphertext>"
        if encrypted_response
        else resp.body.decode("utf-8", errors="ignore").strip()[:500]
    )
    logger.error(
        "EHBP upstream %s returned %s for model=%s path=%s: %s",
        provider_type,
        resp.status_code,
        model_obj.id,
        path,
        body_preview or "<empty>",
        extra={
            "provider": provider_type,
            "model": model_obj.id,
            "status_code": resp.status_code,
            "path": path,
            "body_preview": body_preview,
            "encrypted": encrypted_response,
        },
    )
    # Key-config mismatch (stale client HPKE key): return the enclave's 422
    # problem+json directly so the SDK's KeyConfigMismatchError detection fires
    # and triggers re-attestation. Wrapping it as application/json would destroy
    # the signal and cause permanent failure.
    if _is_ehbp_key_config_response(resp):
        logger.warning(
            "EHBP upstream %s returned key-config mismatch for model=%s, "
            "passing through for client re-attestation",
            provider_type,
            model_obj.id,
            extra={"provider": provider_type, "model": model_obj.id, "path": path},
        )
        return _passthrough_key_config_response(resp)

    if encrypted_response:
        # Only the EHBP client holds the session keys for this body. Keep it
        # intact so proxy.py can relay it after failover, and keep the
        # ciphertext out of the error message and logs.
        logger.warning(
            "EHBP upstream %s returned encrypted %s for model=%s "
            "path=%s; passing the ciphertext through for the client to decrypt",
            provider_type,
            resp.status_code,
            model_obj.id,
            path,
            extra={
                "provider": provider_type,
                "model": model_obj.id,
                "status_code": resp.status_code,
                "path": path,
            },
        )
        raise EhbpEncryptedUpstreamError(
            f"EHBP upstream {provider_type} returned "
            f"{resp.status_code} for model {model_obj.id}",
            status_code=resp.status_code,
            response=_passthrough_encrypted_response(resp),
        )

    raise UpstreamError(
        f"EHBP upstream {provider_type} returned {resp.status_code} "
        f"for model {model_obj.id}: {body_preview[:200] or '<empty>'}",
        status_code=resp.status_code,
        from_upstream_response=True,
    )


async def _forward_ehbp_streaming(
    *,
    request: Request,
    path: str,
    target_url: str,
    upstream_headers: dict[str, str],
    request_body: bytes | None,
    upstream: object,
    key: ApiKey,
    max_cost_for_model: int,
    session: AsyncSession,
    model_obj: Model,
    reservation_snapshot: ReservationSnapshot | None,
    terminal_outcome: TerminalOutcomeContext,
    provider_type: str,
    profile: "ConfidentialInferenceProfile | None",
) -> Response:
    """Relay an EHBP response without buffering it.

    The enclave answers with SSE that it encrypts as a chunked EHBP stream. The
    EHBP client decrypts frame by frame, so each ciphertext frame can be handed
    to it as it arrives; buffering only adds the upstream's full generation time
    to every client's time-to-first-token.

    Usage settles *after* the body drains: ``X-Tinfoil-Usage-Metrics`` arrives as
    a trailer, so cost is known only at ``EndOfMessage``. The authorization was
    already reserved by ``pay_for_request`` before dispatch, so deferring the
    settlement cannot overspend - it only moves the ledger write later. If the
    client disconnects mid-stream the generator is closed, the trailers future
    resolves to whatever arrived, and settlement still runs.
    """
    usage_header_name = (
        profile.usage_response_header if profile else _RESPONSE_USAGE_HEADER
    )

    resp: StreamedTrailerResponse = await stream_with_trailer(
        method=request.method,
        url=target_url,
        headers=upstream_headers,
        body=request_body or b"",
    )

    try:
        if resp.status_code != 200:
            # Error bodies must be relayed whole: an EHBP enclave encrypts them
            # too, so they cannot be decoded here and the client needs the
            # ciphertext intact to read the reason. Drain the stream we already
            # opened rather than re-issuing the request, which would double
            # bill the upstream.
            buffered = await _drain_streamed_response(resp)
            return _relay_ehbp_error_response(
                buffered,
                model_obj=model_obj,
                provider_type=provider_type,
                path=path,
            )

        response_headers: dict[str, str] = {}
        for k, v in resp.headers:
            if k.lower() not in _HOP_BY_HOP_RESPONSE_HEADERS:
                response_headers[k] = v

        # Cost headers are unknown until the trailers arrive, so the client
        # gets a reservation ceiling up front and the settled figure is
        # written to the ledger. Advertising a ceiling as a final cost would be
        # a lie; these headers therefore track the settlement that follows.
        response_headers.pop("content-length", None)

        logger.info(
            "EHBP upstream response streaming",
            extra={
                "model": model_obj.id,
                "provider": provider_type,
                "target_url": target_url,
                "status_code": resp.status_code,
                "path": path,
                "key_hash": key.hashed_key[:8] + "...",
            },
        )

        async def _stream_body() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.body:
                    yield chunk
            finally:
                # Runs on completion and on client disconnect alike, so the
                # reservation is always settled exactly once.
                await _settle_streamed_ehbp(
                    resp=resp,
                    usage_header_name=usage_header_name,
                    terminal_outcome=terminal_outcome,
                    model_obj=model_obj,
                    provider_type=provider_type,
                    key=key,
                    session=session,
                    max_cost_for_model=max_cost_for_model,
                    reservation_snapshot=reservation_snapshot,
                    path=path,
                )

        return StreamingResponse(
            _stream_body(),
            status_code=resp.status_code,
            headers=response_headers,
        )
    except UpstreamError:
        await resp.aclose()
        raise
    except Exception:
        await resp.aclose()
        raise


async def _settle_streamed_ehbp(
    *,
    resp: StreamedTrailerResponse,
    usage_header_name: str | None,
    terminal_outcome: TerminalOutcomeContext,
    model_obj: Model,
    provider_type: str,
    key: ApiKey,
    session: AsyncSession,
    max_cost_for_model: int,
    reservation_snapshot: ReservationSnapshot | None,
    path: str,
) -> None:
    """Settle a streamed EHBP request from its post-body usage trailer."""
    try:
        trailers = await resp.trailers
    except Exception as exc:  # noqa: BLE001 - settlement must still run
        logger.warning(
            "EHBP stream ended before trailers arrived; releasing reservation",
            extra={
                "model": model_obj.id,
                "provider": provider_type,
                "path": path,
                "error": str(exc),
            },
        )
        trailers = []

    usage_header = _extract_usage_from_response(
        resp.headers, trailers, usage_header_name
    )
    terminal_outcome = _context_with_presence(
        terminal_outcome, _tinfoil_usage_presence(usage_header)
    )
    usage_dict = parse_tinfoil_usage_metrics(usage_header)

    try:
        if usage_dict is not None:
            await _settle_ehbp_usage_measured(
                usage_header=usage_header,
                usage_dict=usage_dict,
                usage_source="trailer",
                terminal_outcome=terminal_outcome,
                model_obj=model_obj,
                provider_type=provider_type,
                key=key,
                session=session,
                max_cost_for_model=max_cost_for_model,
                reservation_snapshot=reservation_snapshot,
            )
        else:
            await _settle_ehbp_usage_unmeasured(
                usage_header=usage_header,
                terminal_outcome=terminal_outcome,
                model_obj=model_obj,
                provider_type=provider_type,
                key=key,
                session=session,
                max_cost_for_model=max_cost_for_model,
                reservation_snapshot=reservation_snapshot,
            )
    except Exception as exc:  # noqa: BLE001 - response already on the wire
        logger.error(
            "EHBP streaming settlement failed",
            extra={
                "model": model_obj.id,
                "provider": provider_type,
                "path": path,
                "error": str(exc),
                "error_type": type(exc).__name__,
            },
        )


async def _settle_ehbp_usage_measured(
    *,
    usage_header: str | None,
    usage_dict: Mapping[str, object],
    usage_source: str,
    terminal_outcome: TerminalOutcomeContext,
    model_obj: Model,
    provider_type: str,
    key: ApiKey,
    session: AsyncSession,
    max_cost_for_model: int,
    reservation_snapshot: ReservationSnapshot | None,
) -> tuple[dict, TerminalOutcomeContext]:
    """Settle a EHBP request whose usage came from headers or trailers."""
    logger.info(
        "EHBP usage metrics received, finalizing with actual token cost",
        extra={
            "model": model_obj.id,
            "provider": provider_type,
            "usage": usage_dict,
            "usage_source": usage_source,
            "key_hash": key.hashed_key[:8] + "...",
        },
    )
    cost_info = await _compute_ehbp_actual_cost(
        usage_header, model_obj, max_cost_for_model
    )
    billing_model = cost_info.pop("actual_model", None) or model_obj.id
    terminal_outcome = _context_with_served_model(terminal_outcome, cost_info)
    computed_msats = int(cost_info["total_msats"])
    charged_msats = await _record_ehbp_settlement(
        finalize_ehbp_actual_cost_payment(
            key,
            session,
            max_cost_for_model,
            billing_model,
            cost_info,
            reservation_snapshot,
            terminal_outcome,
        ),
        key=key,
        model_id=billing_model,
        settlement_type="ehbp_usage",
    )
    cost_data = {
        **cost_info,
        "total_msats": charged_msats,
        "charged_msats": charged_msats,
        "total_usd": cost_info.get("total_usd", 0.0),
    }
    if computed_msats != charged_msats:
        cost_data["computed_msats"] = computed_msats
    return cost_data, terminal_outcome


async def _settle_ehbp_usage_unmeasured(
    *,
    usage_header: str | None,
    terminal_outcome: TerminalOutcomeContext,
    model_obj: Model,
    provider_type: str,
    key: ApiKey,
    session: AsyncSession,
    max_cost_for_model: int,
    reservation_snapshot: ReservationSnapshot | None,
) -> tuple[dict, TerminalOutcomeContext]:
    """Release a reservation when the enclave never reported usage."""
    logger.warning(
        "EHBP usage metrics not found in headers or trailers; "
        "releasing instead of charging the authorization ceiling",
        extra={
            "model": model_obj.id,
            "provider": provider_type,
            "key_hash": key.hashed_key[:8] + "...",
        },
    )
    charged_msats = await _record_ehbp_settlement(
        finalize_ehbp_max_cost_payment(
            key,
            session,
            max_cost_for_model,
            model_obj.id,
            reservation_snapshot,
            terminal_outcome,
            usage_data=parse_tinfoil_usage_metrics(usage_header, allow_partial=True),
        ),
        key=key,
        model_id=model_obj.id,
        settlement_type="ehbp_unmeasured_release",
    )
    cost_data = {
        "total_msats": charged_msats,
        "charged_msats": charged_msats,
        "total_usd": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
    }
    return cost_data, terminal_outcome


async def forward_ehbp_request(
    *,
    request: Request,
    path: str,
    headers: dict,
    request_body: bytes | None,
    upstream: object,
    key: ApiKey,
    max_cost_for_model: int,
    session: AsyncSession,
    model_obj: Model,
    reservation_snapshot: ReservationSnapshot | None = None,
) -> Response | StreamingResponse:
    """Forward an EHBP bearer-auth request and finalize billing.

    Sends ``X-Tinfoil-Request-Usage-Metrics: true`` so the enclave returns token
    counts in the ``X-Tinfoil-Usage-Metrics`` response header (non-streaming) or
    trailer (streaming). Usage is captured from both response headers and HTTP
    trailers via an h11-based client (httpx silently discards trailers).
    """
    terminal_outcome = terminal_outcome_context(
        getattr(request.state, "request_id", None), model_obj
    )
    target = upstream.get_ehbp_forwarding_target(path, model_obj)  # type: ignore[attr-defined]

    provider_type = getattr(upstream, "provider_type", "unknown")
    profile = target.profile or upstream.get_confidential_inference_profile()  # type: ignore[attr-defined]
    target_url = _resolve_ehbp_target_url(target.url, headers, provider_type, profile)
    upstream_headers = _prepare_ehbp_upstream_headers(headers, target.headers, profile)

    # Merge query params into the target URL since forward_with_trailer
    # doesn't have a separate params argument.
    query_params = upstream.prepare_params(path, request.query_params)  # type: ignore[attr-defined]
    if query_params:
        from urllib.parse import urlencode

        target_url = f"{target_url}?{urlencode(query_params)}"

    logger.debug(
        "Forwarding EHBP request to upstream",
        extra={
            "url": target_url,
            "method": request.method,
            "path": path,
            "model": model_obj.id,
            "provider": provider_type,
            "key_hash": key.hashed_key[:8] + "...",
        },
    )

    try:
        if settings.ehbp_stream_upstream_responses:
            return await _forward_ehbp_streaming(
                request=request,
                path=path,
                target_url=target_url,
                upstream_headers=upstream_headers,
                request_body=request_body,
                upstream=upstream,
                key=key,
                max_cost_for_model=max_cost_for_model,
                session=session,
                model_obj=model_obj,
                reservation_snapshot=reservation_snapshot,
                terminal_outcome=terminal_outcome,
                provider_type=provider_type,
                profile=profile,
            )

        resp = await forward_with_trailer(
            method=request.method,
            url=target_url,
            headers=upstream_headers,
            body=request_body or b"",
        )

        if resp.status_code != 200:
            # An EHBP enclave encrypts error bodies too, so this relay cannot
            # decode them. Decoding the bytes as UTF-8 would log and return
            # mojibake, hiding the real failure from the caller.
            encrypted_response = _is_ehbp_encrypted_response(resp)
            body_preview = (
                f"<{len(resp.body)} bytes of EHBP ciphertext>"
                if encrypted_response
                else resp.body.decode("utf-8", errors="ignore").strip()[:500]
            )
            logger.error(
                "EHBP upstream %s returned %s for model=%s path=%s: %s",
                provider_type,
                resp.status_code,
                model_obj.id,
                path,
                body_preview or "<empty>",
                extra={
                    "provider": provider_type,
                    "model": model_obj.id,
                    "status_code": resp.status_code,
                    "path": path,
                    "body_preview": body_preview,
                    "encrypted": encrypted_response,
                },
            )
            # Key-config mismatch (stale client HPKE key): return the
            # enclave's 422 problem+json directly so the SDK's
            # KeyConfigMismatchError detection fires and triggers
            # re-attestation.  Wrapping it as application/json would
            # destroy the signal and cause permanent failure.
            if _is_ehbp_key_config_response(resp):
                logger.warning(
                    "EHBP upstream %s returned key-config mismatch for model=%s, "
                    "passing through for client re-attestation",
                    provider_type,
                    model_obj.id,
                    extra={
                        "provider": provider_type,
                        "model": model_obj.id,
                        "path": path,
                    },
                )
                return _passthrough_key_config_response(resp)

            if encrypted_response:
                # Only the EHBP client holds the session keys for this body.
                # Keep it intact so proxy.py can relay it after failover, and
                # keep the ciphertext out of the error message and logs.
                logger.warning(
                    "EHBP upstream %s returned encrypted %s for model=%s "
                    "path=%s; passing the ciphertext through for the client "
                    "to decrypt",
                    provider_type,
                    resp.status_code,
                    model_obj.id,
                    path,
                    extra={
                        "provider": provider_type,
                        "model": model_obj.id,
                        "status_code": resp.status_code,
                        "path": path,
                    },
                )
                raise EhbpEncryptedUpstreamError(
                    f"EHBP upstream {provider_type} returned "
                    f"{resp.status_code} for model {model_obj.id}",
                    status_code=resp.status_code,
                    response=_passthrough_encrypted_response(resp),
                )

            raise UpstreamError(
                f"EHBP upstream {provider_type} returned {resp.status_code} "
                f"for model {model_obj.id}: {body_preview[:200] or '<empty>'}",
                status_code=resp.status_code,
                from_upstream_response=True,
            )

        # Check for usage metrics in response headers (non-streaming) or
        # trailers (streaming). h11 captures both.
        usage_header_name = (
            profile.usage_response_header if profile else _RESPONSE_USAGE_HEADER
        )
        usage_header = _extract_usage_from_response(
            resp.headers, resp.trailers, usage_header_name
        )
        terminal_outcome = _context_with_presence(
            terminal_outcome,
            _tinfoil_usage_presence(usage_header),
        )
        usage_dict = parse_tinfoil_usage_metrics(usage_header)
        usage_source = (
            "header"
            if usage_header_name
            and any(k.lower() == usage_header_name.lower() for k, _ in resp.headers)
            else ("trailer" if usage_header else "none")
        )

        logger.info(
            "EHBP upstream response received",
            extra={
                "model": model_obj.id,
                "provider": provider_type,
                "target_url": target_url,
                "status_code": resp.status_code,
                "usage_header_raw": usage_header,
                "usage_source": usage_source,
                "has_trailers": bool(resp.trailers),
                "body_length": len(resp.body),
                "key_hash": key.hashed_key[:8] + "...",
            },
        )

        if usage_dict is not None:
            cost_data, terminal_outcome = await _settle_ehbp_usage_measured(
                usage_header=usage_header,
                usage_dict=usage_dict,
                usage_source=usage_source,
                terminal_outcome=terminal_outcome,
                model_obj=model_obj,
                provider_type=provider_type,
                key=key,
                session=session,
                max_cost_for_model=max_cost_for_model,
                reservation_snapshot=reservation_snapshot,
            )
        else:
            cost_data, terminal_outcome = await _settle_ehbp_usage_unmeasured(
                usage_header=usage_header,
                terminal_outcome=terminal_outcome,
                model_obj=model_obj,
                provider_type=provider_type,
                key=key,
                session=session,
                max_cost_for_model=max_cost_for_model,
                reservation_snapshot=reservation_snapshot,
            )

        # Build the cost_info dict from measured usage or the unmeasured-release
        # fallback. Fields match CostData/MaxCostData.dict().
        cost_info = {
            "total_msats": cost_data.get("total_msats", max_cost_for_model),
            "input_tokens": cost_data.get("input_tokens", 0),
            "output_tokens": cost_data.get("output_tokens", 0),
            "total_tokens": cost_data.get("input_tokens", 0)
            + cost_data.get("output_tokens", 0),
            "input_msats": cost_data.get("input_msats", 0),
            "output_msats": cost_data.get("output_msats", 0),
            "cache_read_input_tokens": cost_data.get("cache_read_input_tokens", 0),
            "cache_creation_input_tokens": cost_data.get(
                "cache_creation_input_tokens", 0
            ),
            "cache_read_msats": cost_data.get("cache_read_msats", 0),
            "cache_creation_msats": cost_data.get("cache_creation_msats", 0),
        }
        if "computed_msats" in cost_data:
            cost_info["computed_msats"] = cost_data["computed_msats"]
        cost_usd = cost_data.get("total_usd", 0.0)

        # Build response headers, filtering out hop-by-hop headers
        response_headers: dict[str, str] = {}
        for k, v in resp.headers:
            if k.lower() not in _HOP_BY_HOP_RESPONSE_HEADERS:
                response_headers[k] = v

        # Surface per-request cost to the client. Since EHBP bodies are
        # opaque, cost info can only go into response headers.
        _inject_cost_response_headers(response_headers, cost_info)
        response_headers["X-Routstr-Cost-Usd"] = str(cost_usd)

        async def _stream_body() -> AsyncIterator[bytes]:
            yield resp.body

        return StreamingResponse(
            _stream_body(),
            status_code=resp.status_code,
            headers=response_headers,
        )
    except UpstreamError:
        raise
    except Exception as exc:
        tb = traceback.format_exc()
        logger.error(
            "Unexpected error in EHBP upstream forwarding",
            extra={
                "error": str(exc),
                "error_type": type(exc).__name__,
                "method": request.method,
                "url": target_url,
                "path": path,
                "traceback": tb,
            },
        )
        raise UpstreamError(
            "An unexpected server error occurred",
            status_code=500,
            scope=ERROR_SCOPE_NODE,
        )


async def forward_ehbp_x_cashu_request(
    *,
    request: Request,
    x_cashu_token: str,
    path: str,
    max_cost_for_model: int,
    model_obj: Model,
    upstream: object,
) -> Response | StreamingResponse:
    """Redeem X-Cashu, forward EHBP opaquely, and refund unspent value.

    When the upstream returns ``X-Tinfoil-Usage-Metrics`` in the response
    header (non-streaming) or as an HTTP trailer (streaming), the refund is
    computed from the actual token cost. Trailers are captured via an h11-based
    client because httpx silently discards them.
    """
    request_id = getattr(request.state, "request_id", None)
    terminal_outcome = terminal_outcome_context(request_id, model_obj)
    amount = 0
    unit = "msat"
    mint: str | None = None
    redeemed = False
    # Minting may already have consumed proofs, so a request refunds at most once.
    refund_attempted = False
    refund_token_sent: str | None = None
    refund_reopened = False
    minting: asyncio.Future[str] | None = None

    async def mint_refund(refund_amount: int) -> str:
        nonlocal refund_token_sent, refund_reopened
        claimed = False
        try:
            claimed = await x_cashu_settlement.claim_refund(request_id, refund_amount)
            if not claimed:
                raise RuntimeError("The payment was already settled by another refund")
            refund_token_sent = await send_cashu_refund(
                refund_amount, unit, mint, request_id
            )
        except Exception as error:
            if isinstance(error, EhbpRefundStorageError):
                refund_token_sent = error.token
            if claimed and isinstance(error, NoSpendableMint):
                refund_reopened = await x_cashu_settlement.reopen_unminted_refund(
                    request_id
                )
            elif claimed:
                await x_cashu_settlement.finish_refund(request_id, refunded=False)
            raise
        await x_cashu_settlement.finish_refund(request_id, refunded=True)
        return refund_token_sent

    async def refund(refund_amount: int) -> str:
        nonlocal refund_attempted, minting
        refund_attempted = True
        if minting is None:
            # Cancellation must not interrupt a mint half way through.
            minting = x_cashu_settlement.run_to_completion(mint_refund(refund_amount))
        return await asyncio.shield(minting)

    x_cashu_settlement.payment_started()
    try:
        deposit = Deposit(x_cashu_token, request_id=request_id) if request_id else None
        amount, unit, mint = await recieve_token(x_cashu_token, deposit=deposit)
        # Leave journaled refunds to recovery to avoid paying twice.
        redeemed = deposit is None or deposit.swap_id is None
        await x_cashu_settlement.await_to_completion(
            store_cashu_transaction(
                token=x_cashu_token,
                amount=amount,
                unit=unit,
                mint_url=mint,
                typ="in",
                request_id=request_id,
                collected=True,
                settlement=x_cashu_settlement.PENDING if request_id else None,
                deposit_id=deposit.swap_id if deposit else None,
            )
        )
        redeemed = True

        headers = upstream.prepare_headers(dict(request.headers))  # type: ignore[attr-defined]
        target = upstream.get_ehbp_forwarding_target(path, model_obj)  # type: ignore[attr-defined]
        provider_type = getattr(upstream, "provider_type", "unknown")
        profile = target.profile or upstream.get_confidential_inference_profile()  # type: ignore[attr-defined]
        target_url = _resolve_ehbp_target_url(
            target.url, headers, provider_type, profile
        )
        upstream_headers = _prepare_ehbp_upstream_headers(
            headers, target.headers, profile
        )
        request_body = await request.body()

        # Merge query params into the target URL
        query_params = upstream.prepare_params(path, request.query_params)  # type: ignore[attr-defined]
        if query_params:
            from urllib.parse import urlencode

            target_url = f"{target_url}?{urlencode(query_params)}"

        try:
            resp = await forward_with_trailer(
                method=request.method,
                url=target_url,
                headers=upstream_headers,
                body=request_body,
            )

            if resp.status_code != 200:
                # Key-config mismatch (stale client HPKE key): refund the
                # full token and pass the enclave's 422 problem+json through
                # so the SDK's KeyConfigMismatchError detection fires.
                if _is_ehbp_key_config_response(resp):
                    logger.warning(
                        "EHBP upstream %s returned key-config mismatch for "
                        "model=%s, refunding and passing through",
                        provider_type,
                        model_obj.id,
                        extra={
                            "provider": provider_type,
                            "model": model_obj.id,
                            "path": path,
                            "refunded_amount": amount,
                        },
                    )
                    refund_token = await refund(amount)
                    passthrough = _passthrough_key_config_response(resp)
                    passthrough.headers["X-Cashu"] = refund_token
                    return passthrough

                refund_token = await refund(amount)
                if _is_ehbp_encrypted_response(resp):
                    # The enclave encrypted its error body; only the EHBP
                    # client can decrypt it, so relay the ciphertext together
                    # with the refund instead of a mojibake proxy envelope.
                    logger.warning(
                        "EHBP upstream %s returned encrypted %s for model=%s; "
                        "refunding and passing the ciphertext through for the "
                        "client to decrypt",
                        provider_type,
                        resp.status_code,
                        model_obj.id,
                        extra={
                            "provider": provider_type,
                            "model": model_obj.id,
                            "path": path,
                            "refunded_amount": amount,
                        },
                    )
                    passthrough = _passthrough_encrypted_response(resp)
                    passthrough.headers["X-Cashu"] = refund_token
                    return passthrough

                error_response = Response(
                    content=json.dumps(
                        {
                            "error": {
                                "message": "Error forwarding EHBP request to upstream",
                                "type": "upstream_error",
                                # Pass the status as the code so a provider 4xx
                                # keeps the legacy numeric ``code``.
                                "code": client_code_for_upstream_error(
                                    resp.status_code, resp.status_code
                                ),
                                "upstream_status": resp.status_code,
                                "refund_token": refund_token,
                            }
                        }
                    ),
                    status_code=client_status_for_upstream_error(resp.status_code),
                    media_type="application/json",
                )
                error_response.headers["X-Cashu"] = refund_token
                error_response.headers[ERROR_SCOPE_HEADER] = ERROR_SCOPE_UPSTREAM
                return error_response

            # Compute refund from actual usage when available — check both
            # response headers (non-streaming) and trailers (streaming).
            usage_header_name = (
                profile.usage_response_header if profile else _RESPONSE_USAGE_HEADER
            )
            usage_header = _extract_usage_from_response(
                resp.headers, resp.trailers, usage_header_name
            )
            usage_source = (
                "header"
                if usage_header_name
                and any(k.lower() == usage_header_name.lower() for k, _ in resp.headers)
                else ("trailer" if usage_header else "none")
            )

            logger.info(
                "EHBP X-Cashu upstream response received",
                extra={
                    "model": model_obj.id,
                    "provider": provider_type,
                    "target_url": target_url,
                    "status_code": resp.status_code,
                    "usage_header_raw": usage_header,
                    "usage_source": usage_source,
                    "has_trailers": bool(resp.trailers),
                    "body_length": len(resp.body),
                    "redeemed_amount": amount,
                    "unit": unit,
                    "max_cost_for_model": max_cost_for_model,
                },
            )

            cost_info = await _compute_ehbp_actual_cost(
                usage_header, model_obj, max_cost_for_model
            )
            terminal_outcome = _context_with_presence(
                terminal_outcome,
                _cost_info_presence(cost_info),
            )
            actual_cost_msats = cost_info["total_msats"]
            actual_model = cost_info.pop("actual_model", None)
            terminal_outcome = _context_with_served_model(terminal_outcome, cost_info)
            billing_model = actual_model or model_obj.id
            refund_amount = amount - _msats_to_unit_amount(actual_cost_msats, unit)
            logger.info(
                "EHBP X-Cashu refund computed",
                extra={
                    "model": billing_model,
                    "requested_model": model_obj.id,
                    "actual_model": actual_model,
                    "redeemed_amount": amount,
                    "actual_cost_msats": actual_cost_msats,
                    "refund_amount": refund_amount,
                    "unit": unit,
                    "usage_source": usage_source,
                },
            )

            # Build response headers, filtering out hop-by-hop headers
            response_headers: dict[str, str] = {}
            for k, v in resp.headers:
                if k.lower() not in _HOP_BY_HOP_RESPONSE_HEADERS:
                    response_headers[k] = v

            # Surface per-request cost to the client. Since EHBP bodies are
            # opaque encrypted blobs, cost can only go into response headers.
            _inject_cost_response_headers(response_headers, cost_info)

            persisted_refund_amount = 0
            if refund_amount > 0:
                try:
                    response_headers["X-Cashu"] = await refund(refund_amount)
                except BaseException as refund_error:
                    # The error handler never refunds a second time, so at most
                    # this refund leaves the node.
                    mark_terminal_outcome_unknown(
                        terminal_outcome,
                        "ehbp_x_cashu_refund_commit_ambiguous",
                        revenue_msats=cashu_retained_msats(amount, unit, refund_amount),
                    )
                    if not (refund_reopened and isinstance(refund_error, Exception)):
                        raise
                    # Recovery pays only the change, so serve what was paid for;
                    # withholding it would push clients to pay again.
                    response_headers[X_ROUTSTR_REFUND_ERROR_HEADER] = "refund_failed"
                else:
                    persisted_refund_amount = refund_amount
            elif not await x_cashu_settlement.mark_charged(request_id):
                return create_error_response(
                    "internal_error",
                    "The payment could not be settled, so the response was "
                    "withheld. Claim the refund at /v1/balance/refund with the "
                    "original X-Cashu token.",
                    503,
                    request=request,
                    code="payment_settlement_failed",
                    error_scope=ERROR_SCOPE_NODE,
                )

            if not refund_reopened:
                record_x_cashu_terminal_outcome(
                    terminal_outcome,
                    cost_info,
                    amount=amount,
                    unit=unit,
                    refund_amount=persisted_refund_amount,
                )

            async def _stream_body_xcashu() -> AsyncIterator[bytes]:
                yield resp.body

            return StreamingResponse(
                _stream_body_xcashu(),
                status_code=resp.status_code,
                headers=response_headers,
            )
        except Exception:
            raise

    except asyncio.CancelledError:
        # No response reached the client, so refund the whole payment unless a
        # refund already started.
        if redeemed and amount > 0:
            try:
                await refund(amount)
            except (asyncio.CancelledError, Exception):
                pass
        raise

    except EhbpTimeoutError as e:
        logger.warning(
            "EHBP X-Cashu upstream timed out",
            extra={
                "error": str(e),
                "path": path,
                "method": request.method,
                "redeemed": redeemed,
            },
        )

        if redeemed and amount > 0 and refund_attempted:
            return _ehbp_refund_failed_response(
                request, refund_token_sent, refund_reopened
            )
        if redeemed and amount > 0:
            try:
                refund_token = await refund(amount)
                error_response = create_error_response(
                    "upstream_timeout",
                    str(e),
                    UPSTREAM_ERROR_STATUS,
                    request=request,
                    code="UPSTREAM_TIMEOUT",
                    error_scope=ERROR_SCOPE_UPSTREAM,
                )
                error_response.headers["X-Cashu"] = refund_token
                return error_response
            except Exception as refund_error:
                logger.error(
                    "Failed to refund EHBP X-Cashu token after timeout",
                    extra={
                        "error": str(refund_error),
                        "original_error": str(e),
                    },
                )
                return _ehbp_refund_failed_response(
                    request, refund_token_sent, refund_reopened
                )

        return create_error_response(
            "upstream_timeout",
            str(e),
            UPSTREAM_ERROR_STATUS,
            request=request,
            code="UPSTREAM_TIMEOUT",
            error_scope=ERROR_SCOPE_UPSTREAM,
        )

    except Exception as e:
        error_message = str(e)
        logger.error(
            "EHBP X-Cashu request failed",
            extra={
                "error": error_message,
                "error_type": type(e).__name__,
                "path": path,
                "method": request.method,
                "redeemed": redeemed,
            },
        )

        if redeemed and amount > 0 and refund_attempted:
            logger.error(
                "EHBP X-Cashu refund already attempted; not refunding again",
                extra={"request_id": request_id, "has_token": bool(refund_token_sent)},
            )
            return _ehbp_refund_failed_response(
                request, refund_token_sent, refund_reopened
            )
        if redeemed and amount > 0:
            try:
                refund_token = await refund(amount)
                error_response = create_error_response(
                    "upstream_error",
                    "EHBP request failed after token redemption; refunded token",
                    UPSTREAM_ERROR_STATUS,
                    request=request,
                    error_scope=ERROR_SCOPE_UPSTREAM,
                )
                error_response.headers["X-Cashu"] = refund_token
                return error_response
            except Exception as refund_error:
                logger.error(
                    "Failed to refund EHBP X-Cashu token after error",
                    extra={
                        "error": str(refund_error),
                        "original_error": error_message,
                    },
                )
                return _ehbp_refund_failed_response(
                    request, refund_token_sent, refund_reopened
                )

        if not redeemed:
            classified = classify_redemption_error(e)
            if classified is not None:
                error_type, status_code, message, error_code = classified
                # Never re-offer a spent/consumed token.
                echo_token = None if error_code in SPENT_TOKEN_CODES else x_cashu_token
                return create_error_response(
                    error_type,
                    message,
                    status_code,
                    request=request,
                    token=echo_token,
                    code=error_code,
                )
            # Raw exception text may contain the attacker-supplied mint URL.
            return create_error_response(
                "api_error",
                "Internal error during token redemption",
                500,
                request=request,
                token=x_cashu_token,
                code="internal_error",
            )

        if "already spent" in error_message.lower():
            return create_error_response(
                "token_already_spent",
                "The provided CASHU token has already been spent",
                400,
                request=request,
                token=x_cashu_token,
            )

        if "invalid token" in error_message.lower():
            return create_error_response(
                "invalid_token",
                "The provided CASHU token is invalid",
                400,
                request=request,
                token=x_cashu_token,
            )

        if "mint error" in error_message.lower():
            return create_error_response(
                "mint_error",
                f"CASHU mint error: {error_message}",
                422,
                request=request,
                token=x_cashu_token,
            )

        return create_error_response(
            "cashu_error" if not redeemed else "upstream_error",
            f"EHBP X-Cashu request failed: {error_message}",
            400 if not redeemed else UPSTREAM_ERROR_STATUS,
            request=request,
            token=x_cashu_token if not redeemed else None,
            error_scope=None if not redeemed else ERROR_SCOPE_UPSTREAM,
        )
    finally:
        x_cashu_settlement.payment_finished()
