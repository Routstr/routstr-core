from __future__ import annotations

import asyncio
import json
import math
import time
import traceback
import typing
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from dataclasses import replace
from io import StringIO
from typing import Any, Mapping, Self, cast

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic.v1 import BaseModel

from ..auth import (
    ReservationSnapshot,
    adjust_payment_for_tokens,
    get_reservation_snapshot,
    release_reservation,
    revert_pay_for_request,
)
from ..core import get_logger
from ..core.db import (
    ApiKey,
    AsyncSession,
    UpstreamProviderRow,
    create_session,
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
    upstream_status_details,
)
from ..core.exceptions import UpstreamError
from ..core.redaction import redact_org_ids
from ..core.terminal_outcomes import (
    TerminalOutcomeContext,
    cashu_retained_msats,
    mark_terminal_outcome_unknown,
)
from ..deposits import Deposit
from ..payment import x_cashu_settlement
from ..payment.cost_calculation import (
    CostData,
    CostDataError,
    CostMetadata,
    MaxCostData,
    _resolve_usd_cost,
    calculate_cost,
    calculate_flat_cost,
    cost_field,
    unpriced_cost,
)
from ..payment.helpers import create_error_response, is_valid_completion_cap
from ..payment.image_pricing import produces_images, settle_image_sats
from ..payment.models import (
    Model,
    Pricing,
    _calculate_usd_max_costs,
    _update_model_sats_pricing,
    allows_cache_pricing_backfill,
    backfill_cache_pricing,
    list_models,
)
from ..payment.price import sats_usd_price
from ..payment.pricing_tiers import (
    allows_pricing_tiers_backfill,
    backfill_pricing_tiers,
    scale_pricing_tiers,
)
from ..payment.usage import UsageFieldPresence
from ..payment.usage_multipliers import (
    is_forwarded_service_tier,
    pricing_dimensions,
    response_pricing_dimensions,
    sanitize_request_service_tier,
    service_tier_multipliers,
)
from ..wallet import (
    SPENT_TOKEN_CODES,
    NoSpendableMint,
    classify_redemption_error,
    recieve_token,
    send_token,
    token_mint_url,
)
from . import json_codec, messages_dispatch
from .cache_breakpoints import (
    inject_anthropic_cache_breakpoints,
    is_explicit_cache_model,
)
from .completion_cap import rejects_max_tokens
from .cooldown import model_identity, provider_identity, record_failure
from .count_tokens import MissingUsageEstimator, count_tokens_locally
from .http_client import acquire_upstream_http_client, build_x_cashu_client
from .image_generation import (
    _reported_provider,
    is_image_generation_path,
    parse_json_body,
    read_image_response,
)
from .litellm_routing import PRIORITY_TIER_PREFIXES, detect_litellm_prefix
from .model_paths import public_provider_url
from .rate_limit import UPSTREAM_RATE_LIMIT, classify_rate_limit
from .reasoning_effort import apply_reasoning_effort
from .request_correction import (
    asks_for_max_completion_tokens,
    error_message_from_body,
)
from .sse_splitter import SSEEventSplitter
from .stream_ownership import (
    ClosingStreamingResponse,
    OwnedUpstreamStream,
    PersistentStreamFinalizer,
    ResponseHandoff,
    aclose_if_needed,
    attach_upstream_stream_owner,
    close_upstream_exchange,
    finalize_and_close_stream,
)
from .stream_timeout import GuardedStream, open_guarded_stream
from .terminal_outcome_tracking import (
    TerminalOutcomeState,
    event_usage_presence,
    observe_terminal_sse_bytes,
    record_x_cashu_terminal_outcome,
    terminal_outcome_context,
)
from .tinfoil_trailer import _strip_hop_by_hop_headers

if typing.TYPE_CHECKING:
    from .ehbp import ConfidentialInferenceProfile, EHBPForwardingTarget

logger = get_logger(__name__)

# A stored catalog younger than this share of the refresh interval is reused
# instead of fetched again, so N workers cost roughly one upstream fetch per
# provider per interval rather than N.
SNAPSHOT_REUSE_FRACTION = 0.9

# One image call may ask for several images, so an image model's max cost
# covers a small batch at its ceiling price rather than a token window.
IMAGES_PER_RESERVATION = 4


def _decoded_response_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Let ASGI frame bodies that httpx decoded or Routstr annotated.

    X-Routstr-* headers are Routstr's own; an upstream copy would shadow or
    spoof the values Routstr sets and exposes to browsers.
    """
    excluded = {"content-length", "content-encoding", "transfer-encoding", "connection"}
    return {
        name: value
        for name, value in headers.items()
        if name.lower() not in excluded and not name.lower().startswith("x-routstr-")
    }


X_ROUTSTR_REFUND_ERROR_HEADER = "X-Routstr-Refund-Error"


class _XCashuRefundError(Exception):
    def __init__(self, token: str) -> None:
        super().__init__("Refund token created but transaction storage failed")
        self.token = token


class _XCashuRefundNotCreated(HTTPException):
    """Mint selection failed before the wallet started creating the refund."""


class _XCashuRefundUnavailable(Exception):
    """Another settlement of this payment already owns its refund."""


class _XCashuRefund:
    def __init__(self, provider: BaseUpstreamProvider) -> None:
        self.provider = provider
        self.token: str | None = None
        self.error: Exception | None = None
        self.claimed = False
        self.reopened = False
        self.served = False
        self._minting: asyncio.Future[str] | None = None

    async def send(
        self,
        amount: int,
        unit: str,
        mint: str | None,
        request_id: str | None = None,
    ) -> str:
        if self._minting is None:
            # Cancellation must not interrupt a mint half way through.
            self._minting = x_cashu_settlement.run_to_completion(
                self._mint(amount, unit, mint, request_id)
            )
        return await asyncio.shield(self._minting)

    async def _mint(
        self, amount: int, unit: str, mint: str | None, request_id: str | None
    ) -> str:
        try:
            self.claimed = await x_cashu_settlement.claim_refund(request_id, amount)
            if not self.claimed:
                raise _XCashuRefundUnavailable(
                    "The payment was already settled by another refund"
                )
            self.token = await self.provider.send_refund(
                amount, unit, mint, request_id=request_id
            )
        except Exception as error:
            # Once a token exists it is never minted again; only a refund that
            # created no token is retryable.
            self.error = error
            if isinstance(error, _XCashuRefundError):
                self.token = error.token
            if self.claimed and isinstance(error, _XCashuRefundNotCreated):
                self.reopened = await x_cashu_settlement.reopen_unminted_refund(
                    request_id
                )
            elif self.claimed:
                await x_cashu_settlement.finish_refund(request_id, refunded=False)
            logger.error(
                "X-Cashu refund failed; will retry"
                if self.reopened
                else "X-Cashu refund failed; operator reconciliation required",
                extra={
                    "request_id": request_id,
                    "amount": amount,
                    "unit": unit,
                    "mint": mint,
                    "error_type": type(error).__name__,
                },
            )
            raise
        await x_cashu_settlement.finish_refund(request_id, refunded=True)
        return self.token

    async def settle(self, request_id: str | None) -> bool:
        """Record how a request that returned normally left its payment.

        False means the response must be withheld: its charge is not durable.
        """
        if self.claimed:
            return True
        if isinstance(self.error, _XCashuRefundUnavailable):
            # Recovery owns the payment and refunds it in full.
            return False
        if self._minting is not None and not self.served:
            # A full refund failed and no answer went out: leave the payment
            # pending so recovery refunds it in full.
            return True
        # No refund was claimed (or the claim itself failed), so the payment
        # may still be pending and must be charged before it is served.
        return await x_cashu_settlement.mark_charged(request_id)

    async def settle_cancelled(
        self, amount: int, unit: str, mint: str | None, request_id: str | None
    ) -> None:
        """Settle a cancelled request without minting twice.

        Refund the payment in full unless a change refund was already minting.
        In that case, await that refund and let the charge stand because
        inference already completed.
        """
        try:
            await self.send(amount, unit, mint, request_id=request_id)
        except asyncio.CancelledError:
            # Cancelled again; the mint continues and shutdown drains it.
            pass
        except Exception:
            pass

    async def error_response(
        self,
        error: Exception,
        amount: int,
        unit: str,
        mint: str | None,
        request_id: str | None,
    ) -> Response:
        try:
            await self.send(amount, unit, mint, request_id=request_id)
        except Exception:
            pass
        upstream_status = getattr(error, "status_code", None)
        upstream_code = getattr(error, "code", None)
        # A token minted before its ledger write failed still reaches the client.
        failed = self.token is None
        details = upstream_status_details(None, upstream_status) if not failed else None
        return Response(
            content=json.dumps(
                {
                    "error": {
                        "message": (
                            "Payment succeeded but the upstream request failed"
                            if not failed
                            else "Refund failed; claim it later at /v1/balance/refund "
                            "with the original X-Cashu token. Do not resend it as "
                            "payment."
                            if self.reopened
                            else "Refund failed; contact the operator with this "
                            "request_id. Do not resend the original payment token."
                        ),
                        "type": "internal_error" if failed else "upstream_error",
                        "code": "refund_failed"
                        if failed
                        else client_code_for_upstream_error(
                            upstream_status, upstream_code
                        ),
                        "refund_token": self.token,
                        **({"details": details} if details else {}),
                    },
                    "request_id": request_id,
                }
            ),
            status_code=500
            if failed
            else client_status_for_upstream_error(upstream_status, upstream_code),
            headers={
                **({"X-Cashu": self.token} if self.token else {}),
                ERROR_SCOPE_HEADER: ERROR_SCOPE_NODE
                if failed
                else ERROR_SCOPE_UPSTREAM,
            },
            media_type="application/json",
        )

    async def fallback(
        self,
        response: httpx.Response,
        content: bytes | None,
        error: Exception,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        mint: str | None,
        request_id: str | None,
    ) -> Response:
        if content is None:
            return await self.error_response(error, amount, unit, mint, request_id)
        return await self.serve_body(
            content,
            response.status_code,
            _decoded_response_headers(response.headers),
            amount,
            unit,
            max_cost_for_model,
            mint,
            request_id,
        )

    async def serve_body(
        self,
        content: bytes,
        status_code: int,
        headers: dict[str, str],
        amount: int,
        unit: str,
        max_cost_for_model: int,
        mint: str | None,
        request_id: str | None,
        media_type: str | None = None,
    ) -> Response:
        # The buffered body will be served, so charge at most the model's maximum.
        refund_amount = messages_dispatch.compute_refund(
            amount, unit, max_cost_for_model
        )
        try:
            if refund_amount > 0:
                await self.send(refund_amount, unit, mint, request_id=request_id)
        except Exception:
            pass
        if self.token:
            headers["X-Cashu"] = self.token
        elif self.error is not None:
            # The payment covers at least the max cost, so serve what was paid
            # for; withholding it would push clients to pay again.
            headers[X_ROUTSTR_REFUND_ERROR_HEADER] = "refund_failed"
        self.served = True
        return Response(
            content=content,
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )


def _x_cashu_unsettled_response(request: Request) -> Response:
    return create_error_response(
        "internal_error",
        "The payment could not be settled, so the response was withheld. "
        "Claim the refund at /v1/balance/refund with the original X-Cashu token.",
        503,
        request=request,
        code="payment_settlement_failed",
        error_scope=ERROR_SCOPE_NODE,
    )


def _retained_after_failed_settlement(
    amount: int, unit: str, max_cost_for_model: int, refund_attempted: int
) -> int | None:
    """``serve_body`` refunds down to the model's maximum unless a refund was
    already attempted, so that is the least a failed settlement keeps."""
    refund = refund_attempted
    if not refund:
        try:
            refund = max(
                0, messages_dispatch.compute_refund(amount, unit, max_cost_for_model)
            )
        except ValueError:
            refund = amount
    return cashu_retained_msats(amount, unit, refund)


def _settled_cost_msats(cost_data: CostMetadata) -> int:
    charged = cost_field(cost_data, "charged_msats", -1)
    if charged >= 0:
        return int(charged)
    return int(cost_field(cost_data, "total_msats"))


def _published_cost(cost_data: CostMetadata) -> dict[str, Any]:
    cost = dict(cost_data) if isinstance(cost_data, dict) else cost_data.dict()
    computed_msats = int(cost_field(cost_data, "total_msats"))
    settled_msats = _settled_cost_msats(cost_data)
    if computed_msats != settled_msats:
        cost["computed_msats"] = computed_msats
    cost["total_msats"] = settled_msats
    cost["charged_msats"] = settled_msats
    return cost


def _inject_cost_response_headers(
    headers: dict[str, str], cost_data: CostMetadata
) -> None:
    """Inject per-request cost breakdown into response headers.

    The SDK's ``extractUsageFromResponseHeaders`` reads these to populate
    ``inputMsats``, ``outputMsats``, ``totalMsats`` and ``satsCost`` in the
    usage tracking entry — without them, x-cashu requests show 0.0 for all
    sat cost fields.
    """
    settled_msats = _settled_cost_msats(cost_data)
    computed_msats = int(cost_field(cost_data, "total_msats"))
    headers["X-Routstr-Cost-Msats"] = str(settled_msats)
    if computed_msats != settled_msats:
        headers["X-Routstr-Computed-Cost-Msats"] = str(computed_msats)
    headers["X-Routstr-Input-Cost-Msats"] = str(
        int(cost_field(cost_data, "input_msats"))
    )
    headers["X-Routstr-Output-Cost-Msats"] = str(
        int(cost_field(cost_data, "output_msats"))
    )
    total_usd = float(cost_field(cost_data, "total_usd", 0.0))
    if total_usd:
        headers["X-Routstr-Cost-Usd"] = str(total_usd)


# Bedrock and Vertex select a paid tier by header, which settlement cannot see.
_SERVICE_TIER_HEADERS = (
    "x-amzn-bedrock-service-tier",
    "x-vertex-ai-llm-request-type",
    "x-vertex-ai-llm-shared-request-type",
)


def _response_header_service_tier(response: httpx.Response | None) -> str | None:
    """Read Gemini AI Studio's served-tier response header, if present."""
    if response is None:
        return None
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    raw = headers.get("x-gemini-service-tier")
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized:
            return normalized
    return None


def _request_service_tier(
    request_body: bytes | None, model_obj: Model | None, reports_usd_cost: bool
) -> str | None:
    """The requested ``service_tier``, unless it was stripped before forwarding.

    ``request_body`` may be the client's original, so the forwarding check is
    repeated here.
    """
    if not request_body:
        return None
    try:
        parsed = json.loads(request_body)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    raw = parsed.get("service_tier")
    if not is_forwarded_service_tier(raw, model_obj, reports_usd_cost):
        return None
    tier = pricing_dimensions(parsed).get("service_tier")
    # An upstream that ignored ``flex`` charged the standard rate, so only a
    # reported flex earns the discount.
    return None if tier == "flex" else tier


def _requested_dimensions(body: Mapping[str, object]) -> dict[str, str]:
    """Requested pricing dimensions for an estimate, without ``service_tier``.

    In ``usage`` a requested tier would outrank the served one;
    ``_billing_response_with_service_tier`` settles that instead.
    """
    dims = pricing_dimensions(body)
    dims.pop("service_tier", None)
    return dims


# Provider and model pairs already warned about, so a deployment that always
# runs as priority logs once per process.
_unrequested_premium_warned: set[tuple[str, str]] = set()


def _bill_unrequested_premium_as_standard(
    billing: dict[str, Any],
    request_body: bytes | None,
    model_obj: Model | None,
    upstream: BaseUpstreamProvider,
) -> dict[str, Any]:
    """Replace a served premium tier that this node did not forward.

    An operator can make a tier the default at the provider (an Azure
    deployment set to ``priority``). The client did not ask for it and the hold
    does not cover it, so the client pays the standard rate.
    """
    usage = billing.get("usage")
    if _resolve_usd_cost(usage if isinstance(usage, dict) else {}, billing) > 0:
        return billing
    served = response_pricing_dimensions(billing)["service_tier"]
    model_id = model_obj.id if model_obj else str(billing.get("model") or "unknown")
    rates = service_tier_multipliers(
        model_obj.usage_multipliers if model_obj else None,
        served,
        model_id,
        model_obj.litellm_cost_key if model_obj else None,
    )
    if max(rates) <= 1.0:
        return billing

    request = parse_json_body(request_body)
    was_requested = pricing_dimensions(request).get("service_tier") == served
    if was_requested and is_forwarded_service_tier(
        request.get("service_tier"), model_obj, upstream.reports_usd_cost
    ):
        return billing

    warned = (upstream.provider_type, model_id)
    if warned not in _unrequested_premium_warned:
        _unrequested_premium_warned.add(warned)
        logger.warning(
            "Upstream served a premium service_tier that was not forwarded; "
            "billing the standard rate",
            extra={
                "provider": upstream.provider_type,
                "model": model_id,
                "service_tier": served,
            },
        )

    standard = {**billing, "service_tier": "default"}
    for envelope in ("response", "message"):
        if isinstance(nested := standard.get(envelope), dict):
            standard[envelope] = nested = {**nested, "service_tier": "default"}
            if isinstance(nested.get("usage"), dict):
                nested["usage"] = {**nested["usage"], "service_tier": "default"}
    if isinstance(usage, dict):
        standard["usage"] = {**usage, "service_tier": "default"}
    return standard


def _billing_response_with_service_tier(
    response_data: dict[str, Any],
    *,
    upstream: BaseUpstreamProvider,
    response: httpx.Response | None = None,
    request_body: bytes | None = None,
    model_obj: Model | None = None,
    observed_dimensions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return a billing view of ``response_data`` with served ``service_tier``.

    Precedence:
    1. ``service_tier`` reported in the response body (``usage``, top-level,
       ``response``, or ``message``) or observed on an earlier stream chunk.
    2. ``x-gemini-service-tier`` HTTP response header.
    3. Known ``service_tier`` from the forwarded request body, if the upstream
       offers the tier (Fireworks honors ``service_tier: "priority"`` without
       echoing it in responses). Any other upstream that names no tier may have
       ignored it, so the client pays the standard rate.

    A reported premium tier that was not forwarded is billed as standard.

    Never mutates ``response_data`` so client-visible JSON stays unchanged.
    """
    result = response_data
    if observed_dimensions:
        usage = result.get("usage")
        if isinstance(usage, dict):
            missing_usage_dims = {
                k: v
                for k, v in observed_dimensions.items()
                if k != "service_tier" and k not in usage
            }
            if missing_usage_dims:
                result = {**result, "usage": {**usage, **missing_usage_dims}}

    if "service_tier" not in response_pricing_dimensions(result):
        reported = (observed_dimensions or {}).get(
            "service_tier"
        ) or _response_header_service_tier(response)
        if reported is not None:
            result = {**result, "service_tier": reported}

    if "service_tier" in response_pricing_dimensions(result):
        return _bill_unrequested_premium_as_standard(
            result, request_body, model_obj, upstream
        )

    req_tier = _request_service_tier(request_body, model_obj, upstream.reports_usd_cost)
    if req_tier is not None and upstream.offers_priority_tier():
        return {**result, "service_tier": req_tier}

    return result


def _apply_estimated_usage(
    response_json: dict[str, Any],
    request_body: bytes | None,
    model_obj: Model | None,
    amount: int,
    unit: str,
    api: str,
) -> None:
    """Bill a buffered response from a local estimate when usage is missing."""
    if response_json.get("usage"):
        return
    estimator = MissingUsageEstimator(request_body, model_obj)
    estimator.observe(response_json)
    estimated = estimator.estimated_usage(response_json.get("model"))
    if not estimated:
        return
    logger.warning(
        "No usage in non-streaming response, billing from local token estimate",
        extra={
            "api": api,
            "model": response_json.get("model", "unknown"),
            "amount": amount,
            "unit": unit,
            "estimated_usage": estimated,
        },
    )
    response_json["usage"] = estimated


def _sse_event_lines(content: str) -> Iterator[list[str]]:
    """Group physical SSE lines, retaining their original endings and separators."""
    lines: list[str] = []
    for line in StringIO(content, newline=""):
        lines.append(line)
        if line in ("\n", "\r", "\r\n"):
            yield lines
            lines = []
    if lines:
        yield lines


def _parse_sse_events(content: str) -> list[tuple[list[str], str]]:
    """Split a buffered SSE body into ``(field_lines, data)`` pairs.

    ``data`` is the newline-joined payload the SSE spec reassembles from every
    ``data:`` line of one event, so multi-line JSON survives. Comment/keepalive
    lines are dropped and events carrying no data at all are skipped; the
    remaining ``event:``/``id:``/``retry:`` fields stay attached to their event
    so Responses API framing is preserved on re-emission. A trailing event
    without its blank-line terminator is still returned.
    """
    events: list[tuple[list[str], str]] = []
    for lines in _sse_event_lines(content):
        field_lines: list[str] = []
        data_lines: list[str] = []
        for raw_line in lines:
            line = raw_line.rstrip("\r\n")
            if line.startswith("data:"):
                data_lines.append(line[len("data:") :].lstrip(" "))
            elif line and not line.startswith(":"):
                field_lines.append(line)
        if not data_lines:
            continue
        events.append((field_lines, "\n".join(data_lines)))
    return events


def _responses_usage_payload(data_json: dict) -> dict:
    """Return the object carrying a Responses API event's model and usage.

    Canonical events nest them under ``response`` (``response.completed`` /
    ``response.incomplete``); legacy and compat shapes keep them at top level.
    """
    nested = data_json.get("response")
    return nested if isinstance(nested, dict) else data_json


def _header_safe(value: str, limit: int = 128) -> str:
    """``value`` reduced to bounded printable ASCII so it cannot break the
    response once billing has already settled."""
    return "".join(c for c in value if " " <= c <= "~").strip()[:limit]


def _render_sse_event(field_lines: list[str], data: str) -> str:
    """Re-frame one parsed event, re-prefixing every line of a multi-line data."""
    body = "".join(f"{line}\n" for line in field_lines)
    body += "".join(f"data: {line}\n" for line in data.split("\n"))
    return body + "\n"


def _inject_cost_into_usage(response_json: dict, cost_data: CostMetadata) -> None:
    """Inject cost breakdown into the response body's ``usage.cost`` object.

    The SDK's ``extractUsageFromResponseBody`` expects ``usage.cost`` to be
    an object with ``total_msats``/``input_msats``/``output_msats`` (not a
    plain USD number). When the upstream returns ``cost`` as a number, the
    SDK cannot extract the msats breakdown from the body alone.
    """
    usage = response_json.get("usage")
    if not isinstance(usage, dict):
        return
    # Direct assignment (not setdefault) so routstr's authoritative cost
    # data always overwrites any upstream-provided cost values. Using
    # setdefault would silently keep stale upstream values and drop our
    # calculated msats breakdown.
    computed_msats = int(cost_field(cost_data, "total_msats"))
    settled_msats = _settled_cost_msats(cost_data)
    cost_obj: dict[str, int | float] = {
        "base_msats": int(cost_field(cost_data, "base_msats")),
        "input_msats": int(cost_field(cost_data, "input_msats")),
        "output_msats": int(cost_field(cost_data, "output_msats")),
        "total_msats": settled_msats,
        "charged_msats": settled_msats,
        "cache_read_input_tokens": int(
            cost_field(cost_data, "cache_read_input_tokens")
        ),
        "cache_creation_input_tokens": int(
            cost_field(cost_data, "cache_creation_input_tokens")
        ),
        "cache_read_msats": int(cost_field(cost_data, "cache_read_msats")),
        "cache_creation_msats": int(cost_field(cost_data, "cache_creation_msats")),
    }
    if computed_msats != settled_msats:
        cost_obj["computed_msats"] = computed_msats
    total_usd = float(cost_field(cost_data, "total_usd", 0.0))
    if total_usd:
        cost_obj["total_usd"] = total_usd
    usage["cost"] = cost_obj
    usage["cost_sats"] = settled_msats // 1000


def _is_json_content_type(content_type: str | None) -> bool:
    """Return True when the upstream response should be parsed as JSON."""
    if not content_type:
        return False
    main = content_type.split(";", 1)[0].strip().lower()
    if main in ("application/json", "text/json"):
        return True
    return main.startswith("application/") and main.endswith("+json")


def _is_sse_body(content_type: str | None, content_str: str) -> bool:
    if content_type:
        main = content_type.split(";", 1)[0].strip().lower()
        if main == "text/event-stream":
            return True
        if _is_json_content_type(content_type):
            return False

    for line in content_str.lstrip("\ufeff").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped.startswith(("data:", "event:", "id:", "retry:", ":"))
    return False


def _openai_completion_path(path: str) -> str | None:
    canonical = "/" + path.rstrip("/")
    if canonical.endswith("/chat/completions"):
        return "chat/completions"
    return "completions" if canonical.endswith("/completions") else None


def _x_cashu_path_has_settlement_handler(path: str) -> bool:
    canonical = path.rstrip("/")
    return _openai_completion_path(canonical) is not None or canonical.endswith(
        ("embeddings", "messages", "messages/count_tokens", "systemone", "decisions")
    )


# The refund is already minted when this body is read, so never hold it back long.
_REJECTION_READ_TIMEOUT_SECONDS = 5.0


class TopupData(BaseModel):
    """Universal top-up data schema for Lightning Network invoices."""

    invoice_id: str
    payment_request: str
    amount: int
    currency: str
    expires_at: int | None = None
    checkout_url: str | None = None


async def _read_bounded(response: httpx.Response, limit: int) -> bytes:
    """The body of a buffered response, refused once it passes ``limit`` bytes."""
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise UpstreamError("Image response exceeds the configured size limit")
    content = bytearray()
    async for chunk in response.aiter_bytes():
        content.extend(chunk)
        if len(content) > limit:
            raise UpstreamError("Image response exceeds the configured size limit")
    return bytes(content)


class BaseUpstreamProvider:
    """Provider for forwarding requests to an upstream AI service API."""

    provider_type: str = "base"
    default_base_url: str | None = None
    platform_url: str | None = None

    supports_anthropic_messages: bool = False
    # Whether responses carry the USD cost, which is billed as is. Such an
    # upstream may run a priority request this node has no price for.
    reports_usd_cost: bool = False
    supports_decisions: bool = False
    # Whether the upstream's chat/completions applies ``max_completion_tokens``.
    # Many OpenAI-compatible APIs read only ``max_tokens`` and ignore it, so
    # without this flag the cap is sent as ``max_tokens``.
    reads_max_completion_tokens: bool = False
    # Models that rejected ``max_tokens`` and asked for the modern field.
    # Only ever rebound, never mutated, so the class-level default is safe.
    _max_tokens_rejecting_models: frozenset[str] = frozenset()
    # When None, the prefix is detected from `base_url` at dispatch time
    # (see `get_litellm_provider_prefix`). Subclasses set this to lock the
    # provider regardless of URL.
    litellm_provider_prefix: str | None = None

    base_url: str
    api_key: str
    provider_fee: float = 1.05
    # Primary key of the ``upstream_providers`` row this instance was built
    # from. Set by ``from_db_row`` so a live provider can re-find its own row by
    # stable identity instead of its rotatable ``api_key``. ``None`` for
    # instances not sourced from a row.
    db_id: int | None = None
    _models_cache: list[Model] = []
    _models_by_id: dict[str, Model] = {}
    # Last non-empty catalog this worker obtained, before DB overrides and fees.
    # Only ever rebound, never mutated, so the class-level default is safe.
    _upstream_catalog: list[Model] = []
    _upstream_catalog_fetched_at: int | None = None
    _upstream_catalog_config_hash: str | None = None

    def __init__(self, base_url: str, api_key: str, provider_fee: float = 1.01):
        """Initialize the upstream provider.

        Args:
            base_url: Base URL of the upstream API endpoint
            api_key: API key for authenticating with the upstream service
            provider_fee: Provider fee multiplier (default 1.01 for 1% fee)
        """
        self.base_url = base_url
        self.api_key = api_key
        self.provider_fee = provider_fee
        self.db_id = None
        self._models_cache = []
        self._models_by_id = {}

    def get_litellm_provider_prefix(self) -> str:
        """Resolve the litellm provider prefix for this provider instance.

        1. If the subclass pinned `litellm_provider_prefix`, use it.
        2. Otherwise infer from `base_url` (e.g. ``api.fireworks.ai`` →
           ``fireworks_ai/``) so custom/generic rows reach the correct
           litellm backend instead of falling back to ``openai/``.
        3. Default ``openai/`` for unknown OpenAI-compatible servers.
        """
        if self.__class__.litellm_provider_prefix:
            return self.__class__.litellm_provider_prefix
        return detect_litellm_prefix(self.base_url)

    def offers_priority_tier(self) -> bool:
        """Whether a forwarded ``priority`` counts as served if not reported.

        An unknown OpenAI-compatible host is priced by the bare model id, which
        does not show that it has a priority tier.
        """
        prefix = self.litellm_provider_prefix or detect_litellm_prefix(
            self.base_url, default=""
        )
        return self.reports_usd_cost or prefix in PRIORITY_TIER_PREFIXES

    @classmethod
    def from_db_row(cls, provider_row: "UpstreamProviderRow") -> "Self | None":
        """Instantiate a provider from a database row, carrying its identity.

        Construction itself is delegated to the ``_build_from_row`` hook (which
        subclasses override to match their constructor); this wrapper stamps the
        row's primary key onto the instance as ``db_id`` so the provider can
        later re-find its own row by identity rather than by its ``api_key``.

        Args:
            provider_row: Database row containing provider configuration

        Returns:
            Instantiated provider or None if instantiation fails
        """
        provider = cls._build_from_row(provider_row)
        if provider is not None:
            provider.db_id = provider_row.id
        return provider

    @classmethod
    def _build_from_row(cls, provider_row: "UpstreamProviderRow") -> "Self | None":
        """Construct the provider instance from a row (no identity stamping).

        Overridden by subclasses whose constructors differ from the base
        ``(base_url, api_key, provider_fee)`` shape. Callers should use
        ``from_db_row`` instead, which also attaches ``db_id``.
        """
        return cls(
            base_url=provider_row.base_url,
            api_key=provider_row.api_key,
            provider_fee=provider_row.provider_fee,
        )

    @classmethod
    def get_provider_metadata(cls) -> dict[str, object]:
        """Get metadata about this provider type for API responses.

        Returns:
            Dict with provider type metadata including id, name, default_base_url, fixed_base_url, platform_url, can_create_account, can_topup, can_show_balance
        """
        return {
            "id": cls.provider_type,
            "name": cls.provider_type.title(),
            "default_base_url": cls.default_base_url or "",
            "fixed_base_url": bool(cls.default_base_url),
            "platform_url": cls.platform_url,
            "can_create_account": False,
            "can_topup": False,
            "can_show_balance": False,
        }

    @staticmethod
    def _fold_cache_into_input_tokens(usage: object) -> None:
        """Fold cache token counts into ``input_tokens`` / ``prompt_tokens``.

        Cost calculation has already used the per-bucket counts to bill the
        request correctly; what the client sees in the visible token total
        should be a single rolled-up prompt count *including* the cache
        portion. The standalone ``cache_read_input_tokens`` /
        ``cache_creation_input_tokens`` fields are left in place for clients
        that want the breakdown.

        Which field may be folded mirrors ``normalize_usage`` exactly:
        Anthropic-native ``input_tokens`` *excludes* the cached portion and
        needs the roll-up, while a ``prompt_tokens`` grand total (OpenAI
        family, DeepSeek, OpenRouter, litellm) *already includes* it —
        folding there double-counts the cache in the visible prompt total
        (Venice showed 27997 prompt tokens for a 14075-token prompt after a
        13922-token cache read).

        For Anthropic-shaped responses (``input_tokens`` present), the cache
        fields are forced to ``0`` when the upstream omitted them, so the
        client always sees a consistent shape.
        """
        if not isinstance(usage, dict):
            return

        # Normalise missing cache fields to 0 on Anthropic-shaped usage so
        # downstream consumers can rely on them being present.
        if "input_tokens" in usage:
            usage.setdefault("cache_read_input_tokens", 0)
            usage.setdefault("cache_creation_input_tokens", 0)

        try:
            cache_read = int(usage.get("cache_read_input_tokens") or 0)
            cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
        except (TypeError, ValueError):
            return
        extra = cache_read + cache_creation
        if extra <= 0:
            return
        if "input_tokens" in usage:
            try:
                usage["input_tokens"] = int(usage.get("input_tokens") or 0) + extra
            except (TypeError, ValueError):
                pass
        # ``prompt_tokens`` is deliberately left untouched: in every dialect
        # that reports it, it is an inclusive grand total that already
        # contains the cached portion — the same assumption
        # ``normalize_usage`` subtracts against when billing.

    def _apply_provider_field(self, response_json: object) -> None:
        """Stamp the routstr ``provider`` field onto an upstream response payload.

        Format is ``"<provider_type>:<upstream_provider>"`` when the upstream
        already reported its own provider (e.g. OpenRouter returns
        ``"provider": "Fireworks"``), otherwise just ``"<provider_type>"``
        for direct upstreams.

        Idempotent: re-stamping an already-stamped payload must not nest the
        prefix repeatedly (e.g. never ``"anthropic:anthropic"``). This matters
        because streaming paths can apply the field more than once per chunk.

        Also stamps ``provider_url`` with the upstream base URL that served
        the request.
        """
        if not isinstance(response_json, dict):
            return
        response_json["provider_url"] = public_provider_url(self.base_url)
        provider_type = (self.provider_type or "").strip()
        existing_str = _reported_provider(response_json) or ""
        if not existing_str:
            response_json["provider"] = provider_type
            return
        # Already stamped by a previous pass — leave it untouched.
        if existing_str == provider_type or existing_str.startswith(
            f"{provider_type}:"
        ):
            response_json["provider"] = existing_str
            return
        response_json["provider"] = f"{provider_type}:{existing_str}"

    def _stamp_streamed_provider(
        self, payload: dict, carried: str | None
    ) -> str | None:
        """Stamp a streamed payload, falling back to a provider an earlier event
        reported. Returns the provider to carry forward to later payloads."""
        reported = _reported_provider(payload)
        if reported is None and carried is not None:
            payload["provider"] = carried
        self._apply_provider_field(payload)
        return reported or carried

    def _log_full_refund(
        self,
        *,
        route: str,
        model: str | None,
        content_str: str,
        amount: int,
        unit: str,
    ) -> None:
        """Record a settlement that serves content but charges nothing.

        The client keeps both the response and the whole prepayment, so the
        model, the serving upstream and a redacted body preview are logged to
        keep the unbilled request auditable.
        """
        logger.warning(
            "Zero-cost settlement, refunding the full prepayment",
            extra={
                "route": route,
                "model": model or "unknown",
                "provider_type": self.provider_type,
                "upstream_base_url": self.base_url,
                "refund_amount": amount,
                "unit": unit,
                "response_body_preview": redact_org_ids(content_str.strip()[:500]),
            },
        )

    def inject_cost_metadata(
        self,
        response_json: dict,
        cost_data: CostData | MaxCostData | dict,
        key: ApiKey,
    ) -> None:
        """Unifies the injection of cost and usage metadata across all completion types."""
        self._apply_provider_field(response_json)
        cost_dict = _published_cost(cost_data)
        sats_cost = cost_dict["total_msats"] // 1000

        # Inject the shared SDK cost contract into every usage shape.
        if isinstance(response_json.get("usage"), dict):
            _inject_cost_into_usage(response_json, cost_data)
            response_json["usage"]["remaining_balance_msats"] = key.balance
            self._fold_cache_into_input_tokens(response_json["usage"])

        message = response_json.get("message")
        if isinstance(message, dict) and isinstance(message.get("usage"), dict):
            _inject_cost_into_usage(message, cost_data)
            message["usage"]["remaining_balance_msats"] = key.balance
            self._fold_cache_into_input_tokens(message["usage"])

        nested_response = response_json.get("response")
        if isinstance(nested_response, dict) and isinstance(
            nested_response.get("usage"), dict
        ):
            _inject_cost_into_usage(nested_response, cost_data)
            nested_response["usage"]["remaining_balance_msats"] = key.balance
            self._fold_cache_into_input_tokens(nested_response["usage"])

        # Unified Routstr metadata
        response_json["metadata"] = response_json.get("metadata") or {}
        response_json["metadata"]["routstr"] = {
            "cost": cost_dict,
            "sats_cost": sats_cost,
            "remaining_balance_msats": key.balance,
        }

        # Legacy/Compatibility fields
        response_json["cost"] = cost_dict.copy()
        response_json["cost"]["sats_cost"] = sats_cost
        response_json["cost"]["remaining_balance_msats"] = key.balance

    def prepare_headers(self, request_headers: dict) -> dict:
        """Prepare headers for upstream request by removing proxy-specific and hop-by-hop headers and adding authentication.

        Args:
            request_headers: Original request headers from the client

        Returns:
            Headers dict ready for upstream forwarding with authentication added
        """
        logger.debug(
            "Preparing upstream headers",
            extra={
                "original_headers_count": len(request_headers),
                "has_upstream_api_key": bool(self.api_key),
            },
        )

        headers = _strip_hop_by_hop_headers(request_headers)
        removed_headers = []

        for header in [
            "host",
            "content-length",
            "refund-lnurl",
            "key-expiry-time",
            "x-cashu",
            "x-routstr-model-path",
            *_SERVICE_TIER_HEADERS,
        ]:
            if headers.pop(header, None) is not None:
                removed_headers.append(header)

        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
            if headers.pop("authorization", None) is not None:
                removed_headers.append("authorization (replaced with upstream key)")
        else:
            for auth_header in ["Authorization", "authorization"]:
                if headers.pop(auth_header, None) is not None:
                    removed_headers.append(auth_header)

        for header in ["authorization", "accept-encoding"]:
            if headers.pop(header, None) is not None:
                removed_headers.append(f"{header} (replaced with routstr-safe version)")

        # Explicitly define the list of supported compression encodings
        headers["accept-encoding"] = "gzip, deflate, br, identity"

        logger.debug(
            "Headers prepared for upstream",
            extra={
                "final_headers_count": len(headers),
                "removed_headers": removed_headers,
                "added_upstream_auth": bool(self.api_key),
            },
        )

        return headers

    def prepare_params(
        self, path: str, query_params: Mapping[str, str] | None
    ) -> Mapping[str, str]:
        """Prepare query parameters for upstream request.

        Base implementation passes through query params unchanged. Override in subclasses for provider-specific params.

        Args:
            path: Request path
            query_params: Original query parameters from the client

        Returns:
            Query parameters dict ready for upstream forwarding
        """
        return query_params or {}

    def attach_tier_pricing(self, model: Model) -> None:
        """Record where this provider's ``service_tier`` prices are found."""
        model.litellm_cost_key = (
            f"{self.get_litellm_provider_prefix()}{self.transform_model_name(model.id)}"
        )

    def transform_model_name(self, model_id: str) -> str:
        """Transform model ID for this provider's API format.

        Base implementation returns model_id unchanged. Override in subclasses for provider-specific transformations.

        Args:
            model_id: Model identifier (may include provider prefix)

        Returns:
            Transformed model ID for this provider
        """
        return model_id

    def normalize_request_path(self, path: str, model_obj: Model | None = None) -> str:
        """Normalize request path before forwarding to upstream."""
        if path.startswith("v1/"):
            return path.replace("v1/", "", 1)
        return path

    def get_request_base_url(self, path: str, model_obj: Model | None = None) -> str:
        """Get upstream base URL used when building forwarding URL."""
        return self.base_url.rstrip("/")

    def build_request_url(self, path: str, model_obj: Model | None = None) -> str:
        """Build full upstream URL from normalized path."""
        clean_path = path.lstrip("/")
        return f"{self.get_request_base_url(path, model_obj)}/{clean_path}"

    # Path segment the enclave expects between its base URL and the API path.
    # Providers whose ``default_base_url`` already carries a version prefix
    # (openai, groq, fireworks, ...) leave this empty: ``normalize_request_path``
    # strips the client's ``v1/`` and the base URL re-adds its own. EHBP
    # providers whose base URL does not carry one (tinfoil, ppqai) set it, so a
    # client that spells the endpoint without ``v1/`` — which the node accepts
    # as an equivalent spelling (``_canonical_api_path``) — still reaches the
    # enclave's versioned route instead of a 404.
    ehbp_path_prefix: str = ""

    def build_ehbp_request_path(self, path: str, model_obj: Model | None = None) -> str:
        """Build the EHBP forwarding path, restoring the provider's version prefix.

        The node accepts an API endpoint with or without a leading ``v1/``, so
        the client's spelling carries no information about what the upstream
        serves. Normalize it away with the same hook the non-EHBP forwarding
        path uses, then re-add this provider's prefix: only the provider knows
        whether its enclave serves ``/v1/...``, ``/private/v1/...``, or an
        unversioned path.
        """
        clean_path = self.normalize_request_path(path, model_obj).lstrip("/")
        prefix = self.ehbp_path_prefix.strip("/")
        if not prefix:
            return clean_path
        return f"{prefix}/{clean_path}"

    def prepare_responses_request_body(
        self, body: bytes | None, model_obj: Model
    ) -> bytes | None:
        """Transform request body for Responses API specific requirements.

        Handles Responses API specific transformations while maintaining model name transforms.

        Args:
            body: Original request body bytes
            model_obj: Model object containing the original model information

        Returns:
            Transformed request body bytes
        """
        if not body:
            return body

        try:
            data = json.loads(body)
            if isinstance(data, dict):
                # Handle model transformation in various locations
                if "model" in data:
                    original_model = model_obj.id
                    transformed_model = self.transform_model_name(original_model)
                    data["model"] = transformed_model

                    logger.debug(
                        "Transformed model name in Responses API request",
                        extra={
                            "original": original_model,
                            "transformed": transformed_model,
                            "provider": self.provider_type or self.base_url,
                        },
                    )

                # Handle model in input field (alternative format)
                if (
                    "input" in data
                    and isinstance(data["input"], dict)
                    and "model" in data["input"]
                ):
                    original_model = model_obj.id
                    transformed_model = self.transform_model_name(original_model)
                    data["input"]["model"] = transformed_model

                # Route through the instance hook so providers that override the
                # translation (Tinfoil, Anthropic) also cover this endpoint.
                self._apply_reasoning_effort(data, model_obj)
                sanitize_request_service_tier(data, model_obj, self.reports_usd_cost)

                return json.dumps(data).encode()
        except Exception as e:
            logger.debug(
                "Could not transform Responses API request body",
                extra={
                    "error": str(e),
                    "provider": self.provider_type or self.base_url,
                },
            )

        return body

    def _upstream_accepts_cache_control(self) -> bool:
        """True when this upstream accepts explicit ``cache_control`` markers.

        Only OpenRouter (documents Anthropic + Alibaba explicit caching) and the
        native Anthropic API accept the markers. Stamping them toward an
        automatic-cache or non-supporting upstream risks a 400, so injection is
        confined to these. Base URL is also checked so an OpenRouter endpoint
        configured through the generic provider is still recognised.
        """
        if self.provider_type in ("openrouter", "anthropic"):
            return True
        return "openrouter.ai" in (self.base_url or "")

    def normalize_image_request_body(self, path: str, body: dict) -> dict:
        """Return the original image request body or a normalized copy."""
        return body

    def check_image_request(self, body: dict, model: Model) -> None:
        """Raise ``ImageRequestRefused`` for options the image quote does not cover."""

    def adapt_image_request(
        self, path: str, body: bytes | None, model_obj: Model | None
    ) -> tuple[str, bytes | None]:
        """The upstream path and body for an image request sent to ``path``."""
        return path, body

    def adapt_image_response(
        self, client_path: str, request_body: bytes | None, content: bytes
    ) -> bytes:
        """An image response in the shape the route the client called answers in."""
        return content

    def _apply_reasoning_effort(self, data: dict, model_obj: Model) -> bool:
        return apply_reasoning_effort(data, model_obj)

    def translates_completion_cap(self, body: dict, model_obj: Model) -> bool:
        """Whether a chat ``body``'s ``max_completion_tokens`` is made to bind here.

        Pricing credits the cap on this answer and forwarding acts on it, so
        the two cannot disagree. It stays true for a model that turned out to
        reject ``max_tokens``: that model reads the original field.
        """
        return (
            not self.reads_max_completion_tokens
            and "messages" in body
            and body.get("max_tokens") is None
            and is_valid_completion_cap(body.get("max_completion_tokens"))
            and not rejects_max_tokens(self.transform_model_name(model_obj.id))
        )

    def remember_max_tokens_rejection(self, model_obj: Model) -> None:
        """Stop sending ``max_tokens`` in place of the modern cap to this model."""
        self._max_tokens_rejecting_models |= {model_obj.id}

    def prepare_request_body(
        self,
        body: bytes | None,
        model_obj: Model,
        include_stream_usage: bool = False,
    ) -> bytes | None:
        """Transform request body for provider-specific requirements.

        Automatically transforms model names and opts streaming OpenAI
        completion endpoints into emitting per-chunk ``usage`` so cost
        tracking can read real token counts.

        Args:
            body: Original request body bytes
            include_stream_usage: Opt a streaming completion into usage chunks

        Returns:
            Transformed request body bytes
        """
        if not body:
            return body

        try:
            data = json.loads(body)
        except Exception as e:
            logger.debug(
                "Could not parse request body for transformation",
                extra={
                    "error": str(e),
                    "provider": self.provider_type or self.base_url,
                },
            )
            return body

        if not isinstance(data, dict):
            return body

        changed = False

        if "model" in data:
            original_model = model_obj.id
            transformed_model = self.transform_model_name(original_model)
            if data["model"] != transformed_model:
                data["model"] = transformed_model
                logger.debug(
                    "Transformed model name in request",
                    extra={
                        "original": original_model,
                        "transformed": transformed_model,
                        "provider": self.provider_type or self.base_url,
                    },
                )
                changed = True

        # OpenAI-compatible streaming responses omit ``usage`` unless the
        # request sets ``stream_options.include_usage = true``. Without it
        # we can't reconcile token counts at end of stream and must use
        # the local request/response estimator.
        if data.get("stream") is True and include_stream_usage:
            existing = data.get("stream_options")
            merged = dict(existing) if isinstance(existing, dict) else {}
            if merged.get("include_usage") is not True:
                merged["include_usage"] = True
                data["stream_options"] = merged
                changed = True

        # Explicit-cache models (Anthropic Claude, Alibaba Qwen / deepseek-v3.2)
        # cache nothing without ``cache_control`` markers in the body. Clients
        # that don't recognise a routstr URL as one of these never send them, so
        # caching silently never engages over routstr even though it works
        # against OpenRouter directly. Stamp the standard breakpoints so caching
        # works by default, deferring to any client-set markers. Gated to
        # upstreams that accept the markers (OpenRouter / Anthropic) so they
        # never leak to an automatic-cache provider that would reject them.
        if (
            "messages" in data
            and isinstance(data.get("messages"), list)
            and self._upstream_accepts_cache_control()
            and is_explicit_cache_model(
                model_obj.id,
                model_obj.forwarded_model_id,
                model_obj.canonical_slug,
            )
        ):
            if inject_anthropic_cache_breakpoints(data):
                changed = True

        if self._apply_reasoning_effort(data, model_obj):
            changed = True

        if (
            self.translates_completion_cap(data, model_obj)
            and model_obj.id not in self._max_tokens_rejecting_models
        ):
            data["max_tokens"] = data.pop("max_completion_tokens")
            changed = True

        if "service_tier" in data:
            sanitize_request_service_tier(data, model_obj, self.reports_usd_cost)
            # A repeated key parses to its last value. Re-encode, so an upstream
            # that reads the first one cannot run a tier that was not priced.
            changed = True

        if changed:
            return json.dumps(data).encode()
        return body

    async def _note_max_tokens_rejection(
        self, response: httpx.Response, request_body: bytes, model_obj: Model
    ) -> None:
        """Learn from a rejected X-Cashu request, which is refunded, not retried."""
        try:
            async with asyncio.timeout(_REJECTION_READ_TIMEOUT_SECONDS):
                error_message = error_message_from_body(await response.aread())
            body = json.loads(request_body)
        except (httpx.HTTPError, TimeoutError, ValueError):
            return
        if asks_for_max_completion_tokens(error_message, body):
            self.remember_max_tokens_rejection(model_obj)

    def _extract_upstream_error_message(
        self, body_bytes: bytes
    ) -> tuple[str, str | None]:
        """Extract error message and code from upstream error response body.

        Args:
            body_bytes: Raw response body bytes from upstream

        Returns:
            Tuple of (error_message, error_code), where error_code may be None
        """
        message: str = "Upstream request failed"
        upstream_code: str | None = None
        if not body_bytes:
            return message, upstream_code
        try:
            data = json.loads(body_bytes)
            # Google wraps the error envelope in a list.
            if isinstance(data, list) and data and isinstance(data[0], dict):
                data = data[0]
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    raw_msg = (
                        err.get("message") or err.get("detail") or err.get("error")
                    )
                    if isinstance(raw_msg, (str, int, float)):
                        message = str(raw_msg)
                    upstream_code_raw = err.get("code") or err.get("type")
                    if isinstance(upstream_code_raw, (str, int, float)):
                        upstream_code = str(upstream_code_raw)
                elif "message" in data and isinstance(
                    data["message"], (str, int, float)
                ):
                    message = str(data["message"])  # type: ignore[arg-type]
                elif "detail" in data and isinstance(data["detail"], (str, int, float)):
                    message = str(data["detail"])  # type: ignore[arg-type]
        except Exception:
            preview = body_bytes.decode("utf-8", errors="ignore").strip()
            if preview:
                message = preview[:500]
        return redact_org_ids(message), upstream_code

    async def on_upstream_error_redirect(
        self, status_code: int, error_message: str
    ) -> None:
        """Hook called when the proxy redirects to another provider due to an error.

        Subclasses can implement this to perform actions like disabling the provider
        if it's out of balance.

        Args:
            status_code: The HTTP status code returned by the upstream
            error_message: The error message extracted from the upstream response
        """
        pass

    async def forward_upstream_error_response(
        self,
        request: Request,
        path: str,
        upstream_response: httpx.Response,
        model_id: str | None = None,
    ) -> Response:
        """Log upstream errors and forward the response in a JSON envelope."""
        status_code = upstream_response.status_code
        # X-Routstr-* headers are Routstr's own, as in _decoded_response_headers.
        headers = {
            name: value
            for name, value in upstream_response.headers.items()
            if not name.lower().startswith("x-routstr-")
        }
        content_type = headers.get("content-type") or headers.get("Content-Type", "")
        upstream_request_id = (
            headers.get("request-id")
            or headers.get("Request-Id")
            or headers.get("x-request-id")
            or headers.get("X-Request-Id")
            or headers.get("anthropic-request-id")
            or headers.get("openai-request-id")
        )

        body_read_error = None
        try:
            body_bytes = await upstream_response.aread()
        except Exception as exc:
            body_bytes = b""
            body_read_error = f"{type(exc).__name__}: {exc}"

        # ``message`` is already redacted by ``_extract_upstream_error_message``;
        # the raw body preview is redacted here before it reaches logs or the
        # forwarded envelope so provider account identifiers never leak.
        message, upstream_code = self._extract_upstream_error_message(body_bytes)
        body_preview = redact_org_ids(
            body_bytes.decode("utf-8", errors="ignore").strip()[:500]
        )
        is_json_body = _is_json_content_type(content_type)

        # Classify upstream rate-limit failures into a stable, structured error.
        rate_limit = classify_rate_limit(status_code, message, headers)
        error_code: str | int = upstream_code or status_code
        error_details: dict[str, object] | None = None
        if rate_limit is not None:
            error_code = UPSTREAM_RATE_LIMIT
            error_details = rate_limit.as_details()

        client_status = client_status_for_upstream_error(status_code, error_code)
        client_code = client_code_for_upstream_error(status_code, error_code)
        headers[ERROR_SCOPE_HEADER] = ERROR_SCOPE_UPSTREAM

        logger.warning(
            "Upstream %s returned %s for model=%s path=%s: %s",
            self.provider_type,
            status_code,
            model_id or "unknown",
            path,
            (message or body_preview or "<empty>")[:300],
            extra={
                "path": path,
                "provider": self.provider_type,
                "model": model_id or "unknown",
                "upstream_status": status_code,
                "upstream_code": upstream_code,
                "error_code": error_code,
                "upstream_content_type": content_type,
                "upstream_request_id": upstream_request_id,
                "message_preview": message[:200],
                "body_preview": body_preview,
                "body_read_error": body_read_error,
                "method": request.method,
                "json_normalized": not is_json_body,
            },
        )

        for header_name in (
            "content-length",
            "Content-Length",
            "transfer-encoding",
            "Transfer-Encoding",
            "content-encoding",
            "Content-Encoding",
            "connection",
            "Connection",
            "keep-alive",
            "Keep-Alive",
            "proxy-authenticate",
            "Proxy-Authenticate",
            "proxy-authorization",
            "Proxy-Authorization",
            "te",
            "TE",
            "trailer",
            "Trailer",
            "upgrade",
            "Upgrade",
        ):
            headers.pop(header_name, None)

        # Propagate a usable retry hint to the caller when the upstream supplied
        # one but did not echo a ``Retry-After`` header. RFC 7231 delta-seconds
        # is an integer, so round sub-second hints up to a usable ``1``.
        if (
            rate_limit is not None
            and rate_limit.retry_after_seconds is not None
            and "retry-after" not in {k.lower() for k in headers}
        ):
            headers["Retry-After"] = str(
                max(1, math.ceil(rate_limit.retry_after_seconds))
            )

        if is_json_body:
            if not content_type:
                headers.pop("content-type", None)
                headers.pop("Content-Type", None)
            media_type = content_type or None
            # Re-serialise the body with organization IDs stripped. The narrow
            # ``org-*`` regex preserves the surrounding JSON structure.
            redacted_text = redact_org_ids(body_bytes.decode("utf-8", errors="ignore"))
            redacted_body = redacted_text.encode()
            # Surface the stable classification on the forwarded body so callers
            # can switch on ``error.code`` without parsing the provider-specific
            # message. Fall back to the redacted bytes if the body is not a JSON
            # object with an ``error`` mapping.
            if rate_limit is not None or client_status != status_code:
                try:
                    parsed = json.loads(redacted_text)
                    err = parsed.get("error") if isinstance(parsed, dict) else None
                    if isinstance(err, dict):
                        if rate_limit is not None:
                            err["code"] = UPSTREAM_RATE_LIMIT
                            err["details"] = error_details
                        if client_status != status_code:
                            err["code"] = client_code
                            err["upstream_status"] = status_code
                        redacted_body = json.dumps(parsed).encode()
                    elif (
                        client_status != status_code
                        and isinstance(parsed, dict)
                        and "error" not in parsed
                    ):
                        # JSON body without an ``error`` mapping (e.g. FastAPI's
                        # ``{"detail": ...}``). Add one so a rewritten status is
                        # never served without its classification.
                        parsed["error"] = {
                            "message": message or "Upstream returned an error response",
                            "type": "upstream_error",
                            "code": client_code,
                            "upstream_status": status_code,
                        }
                        redacted_body = json.dumps(parsed).encode()
                except (ValueError, AttributeError):
                    pass
            return Response(
                content=redacted_body,
                status_code=client_status,
                headers=headers,
                media_type=media_type,
            )

        # Non-JSON upstream error (HTML, plain text, empty, ...). Wrap it in
        # the standard JSON envelope so callers don't need a second parser.
        for header_name in ("content-type", "Content-Type"):
            headers.pop(header_name, None)

        error_obj: dict[str, object] = {
            "message": message or "Upstream returned a non-JSON error response",
            "type": "upstream_error",
            "code": client_code,
            "upstream_status": status_code,
            "upstream_content_type": content_type or None,
            "upstream_body_preview": body_preview or None,
        }
        if error_details is not None:
            error_obj["details"] = error_details
        envelope = {
            "error": error_obj,
            "request_id": getattr(request.state, "request_id", None),
        }

        return Response(
            content=json.dumps(envelope).encode(),
            status_code=client_status,
            headers=headers,
            media_type="application/json",
        )

    async def _release_failed_streaming_reservation(
        self,
        key: ApiKey,
        session: AsyncSession,
        reservation_snapshot: ReservationSnapshot | None,
    ) -> bool:
        """Attempt exact release and suppress unsafe settlement retries."""
        try:
            await session.rollback()
            snapshot = reservation_snapshot
            if snapshot is None:
                snapshot = await get_reservation_snapshot(key, session)
            released = await release_reservation(
                snapshot,
                session,
                snapshot.reserved_msats,
            )
            if not released:
                logger.critical(
                    "Billing reservation could not be released",
                    extra={
                        "key_hash": key.hashed_key[:8] + "...",
                        "reserved_balance": snapshot.reserved_msats,
                    },
                )
            # A failed release remains recoverable by the stale-reservation
            # sweep. Retrying settlement here could charge after an ambiguous
            # database failure or replace the original stream exception.
            return True
        except asyncio.CancelledError:
            # Preserve the exception that triggered billing cleanup. The stream
            # propagates it immediately after this helper returns, and stale
            # reservation cleanup can recover an interrupted release.
            logger.critical(
                "Billing reservation release was cancelled",
                extra={"key_hash": key.hashed_key[:8] + "..."},
                exc_info=True,
            )
            return True
        except Exception as release_error:
            logger.critical(
                "Billing reservation release failed",
                extra={
                    "key_hash": key.hashed_key[:8] + "...",
                    "error": str(release_error),
                },
                exc_info=True,
            )
            return True

    async def _guard_stream(
        self,
        response: httpx.Response,
        model_obj: Model | None,
        *,
        sse: bool,
        outcome_state: TerminalOutcomeState | None = None,
    ) -> GuardedStream:
        return await open_guarded_stream(
            response,
            self.provider_type,
            sse=sse,
            on_failure=lambda: self._record_break(model_obj),
            outcome_state=outcome_state,
        )

    def _record_break(self, model_obj: Model | None) -> None:
        if model_obj is not None and model_obj.id:
            record_failure(provider_identity(self), model_identity(model_obj.id))

    async def handle_streaming_chat_completion(
        self,
        response: httpx.Response,
        key: ApiKey,
        max_cost_for_model: int,
        requested_model: str | None = None,
        model_obj: Model | None = None,
        reservation_snapshot: ReservationSnapshot | None = None,
        request_body: bytes | None = None,
        legacy_completion: bool = False,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> StreamingResponse:
        """Handle streaming chat completion responses with token usage tracking and cost adjustment.

        Args:
            response: Streaming response from upstream
            key: API key for the authenticated user
            max_cost_for_model: Maximum cost deducted upfront for the model

        Returns:
            StreamingResponse with cost data injected at the end
        """
        outcome_state = TerminalOutcomeState()
        guarded_chunks = await self._guard_stream(
            response, model_obj, sse=True, outcome_state=outcome_state
        )

        if reservation_snapshot is None:
            async with create_session() as snapshot_session:
                snapshot_key = await snapshot_session.get(key.__class__, key.hashed_key)
                if snapshot_key is None:
                    raise RuntimeError("Billing key disappeared before streaming")
                reservation_snapshot = await get_reservation_snapshot(
                    snapshot_key, snapshot_session
                )

        usage_estimator = MissingUsageEstimator(request_body, model_obj)
        requested_choices = usage_estimator.body.get("n")
        if isinstance(requested_choices, int):
            outcome_state.choices = requested_choices

        logger.debug(
            "Processing streaming chat completion",
            extra={
                "key_hash": key.hashed_key[:8] + "...",
                "key_balance": key.balance,
                "response_status": response.status_code,
            },
        )

        usage_finalized = False
        last_model_seen: str | None = None
        provider_seen: str | None = None

        async def finalize_db_only() -> None:
            nonlocal usage_finalized
            if usage_finalized:
                return
            try:
                async with create_session() as new_session:
                    fresh_key = await new_session.get(key.__class__, key.hashed_key)
                    if not fresh_key:
                        mark_terminal_outcome_unknown(
                            terminal_outcome, "stream fallback billing key missing"
                        )
                        return
                    try:
                        await adjust_payment_for_tokens(
                            fresh_key,
                            _billing_response_with_service_tier(
                                usage_estimator.response_data(last_model_seen),
                                upstream=self,
                                response=response,
                                request_body=request_body,
                                model_obj=model_obj,
                            ),
                            new_session,
                            max_cost_for_model,
                            model_obj,
                            self.provider_fee,
                            reservation_snapshot,
                            terminal_outcome=terminal_outcome,
                            terminal_usage=outcome_state.usage,
                        )
                        usage_finalized = True
                    except Exception:
                        mark_terminal_outcome_unknown(
                            terminal_outcome, "stream fallback settlement failed"
                        )
                        logger.exception(
                            "Fallback stream billing finalization failed; releasing reservation",
                            extra={"key_hash": key.hashed_key[:8] + "..."},
                        )
                        usage_finalized = (
                            await self._release_failed_streaming_reservation(
                                fresh_key, new_session, reservation_snapshot
                            )
                        )
            except Exception:
                mark_terminal_outcome_unknown(
                    terminal_outcome, "stream fallback database unavailable"
                )
                logger.exception(
                    "Fallback stream billing recovery could not access the database",
                    extra={"key_hash": key.hashed_key[:8] + "..."},
                )

        stream_finalizer = PersistentStreamFinalizer(
            lambda: finalize_and_close_stream(
                None if usage_finalized else finalize_db_only,
                response,
            )
        )

        async def stream_with_cost(
            max_cost_for_model: int,
        ) -> AsyncGenerator[bytes, None]:
            nonlocal usage_finalized, last_model_seen
            usage_chunk_data: dict | None = None
            done_seen: bool = False
            stream_id: str | None = None

            def _process_event(
                raw_event: bytes, final: bool = False
            ) -> Iterator[bytes]:
                """Process one complete SSE event block (lines up to a blank line).

                Handles arbitrary upstream framing across every supported
                provider:

                * ``data:`` lines are gathered and concatenated per the SSE
                  spec, so a payload split across network chunks is reassembled
                  before parsing.
                * Comment/keepalive lines (those beginning with ``:`` such as
                  OpenRouter's ``: OPENROUTER PROCESSING``) are dropped. They
                  carry no JSON and forwarding them downstream breaks naive SSE
                  clients; the keepalive only matters for the upstream hop.
                * Other SSE fields (``event:``/``id:``/``retry:``) are preserved
                  and kept attached to the event's ``data:`` line, which the
                  OpenAI Responses API and Anthropic-style streams rely on.
                * ``[DONE]`` is swallowed so it can be re-emitted exactly once at
                  end of stream.
                """
                nonlocal last_model_seen, usage_chunk_data, done_seen, stream_id
                nonlocal provider_seen

                event = raw_event.strip(b"\r\n")
                if not event:
                    return

                field_lines: list[bytes] = []
                data_lines: list[bytes] = []
                for line in event.split(b"\n"):
                    line = line.rstrip(b"\r")
                    if line.startswith(b"data:"):
                        # Strip the field name and a single optional leading space.
                        data_lines.append(line[len(b"data:") :].lstrip(b" "))
                    elif line.startswith(b":"):
                        # SSE comment / keepalive - drop.
                        continue
                    elif line:
                        # Other SSE field (event:/id:/retry:) - preserve in order.
                        field_lines.append(line)

                if not data_lines:
                    return

                data = b"\n".join(data_lines)
                if not data.strip():
                    return

                # Re-emit preserved SSE fields immediately before the data line so
                # event/data framing stays intact (single trailing newline each;
                # the blank-line terminator is appended to the data line below).
                prefix = b"".join(fl + b"\n" for fl in field_lines)

                if data.strip() == b"[DONE]":
                    done_seen = outcome_state.finished = True
                    return

                obj = json_codec.loads(data)

                if isinstance(obj, dict):
                    outcome_state.observe(obj)
                    usage_estimator.observe(obj)
                    provider_seen = self._stamp_streamed_provider(obj, provider_seen)
                    if obj.get("model"):
                        last_model_seen = str(obj.get("model"))
                    if requested_model:
                        obj["model"] = requested_model
                    if (
                        "id" not in obj
                        or not isinstance(obj["id"], str)
                        or obj["id"] == "existing-id"
                    ):
                        if stream_id is None:
                            id_prefix = "cmpl" if legacy_completion else "chatcmpl"
                            stream_id = f"{id_prefix}-{uuid.uuid4()}"
                        obj["id"] = stream_id
                    else:
                        stream_id = obj["id"]
                    if isinstance(obj.get("usage"), dict):
                        # Capture usage for end-of-stream cost reconciliation.
                        # Some models (e.g. Gemini thinking models over the
                        # OpenAI-compat endpoint) attach ``usage`` to the SAME
                        # chunk that carries the final content/finish_reason
                        # rather than sending a separate ``choices: []`` usage
                        # chunk. Only swallow the chunk when it is a pure usage
                        # chunk (no choices); otherwise the content would be
                        # silently dropped and the client would receive no
                        # assistant message at all.
                        if obj.get("choices"):
                            # Capture usage (with model) for the cost trailer,
                            # but with choices stripped so the trailer never
                            # re-emits this chunk's content.
                            usage_chunk_data = {
                                k: v for k, v in obj.items() if k != "choices"
                            }
                            usage_chunk_data["choices"] = []
                            # Forward the content now, without usage, so token
                            # usage is reported exactly once (in the trailer).
                            forward = {k: v for k, v in obj.items() if k != "usage"}
                            yield (
                                prefix + b"data: " + json_codec.dumps(forward) + b"\n\n"
                            )
                            return
                        usage_chunk_data = obj
                        return
                    yield prefix + b"data: " + json_codec.dumps(obj) + b"\n\n"
                else:
                    if final:
                        # Final flush of a truncated tail: the upstream closed
                        # mid-event, so ``data`` is incomplete JSON. Emitting it
                        # as a ``data:`` frame would hand the client invalid
                        # JSON (the "unexpected token" parse error). Drop it.
                        return
                    # Non-JSON data payload (partial fragment already reassembled
                    # by buffering, or a provider control string). Re-prefix each
                    # line so multi-line ``data`` stays valid SSE framing - a bare
                    # second line would otherwise reach the client without its
                    # ``data:`` field and break naive parsers.
                    body = b"".join(b"data: " + ln + b"\n" for ln in data.split(b"\n"))
                    yield prefix + body + b"\n"

            try:
                # Buffer bytes across network chunks and dispatch only on the SSE
                # event delimiter (a blank line). ``aiter_bytes`` yields arbitrary
                # byte boundaries, so a single event's JSON can span chunks and
                # multiple events can arrive together; buffering makes parsing
                # boundary-independent for every provider.
                splitter = SSEEventSplitter()
                async for chunk in guarded_chunks:
                    for raw_event in splitter.feed(chunk):
                        for out in _process_event(raw_event):
                            yield out

                # Flush any trailing event that lacked a final blank line.
                buffer = splitter.flush()
                if buffer.strip():
                    for out in _process_event(buffer, final=True):
                        yield out

                async with create_session() as session:
                    fresh_key = await session.get(key.__class__, key.hashed_key)
                    if fresh_key:
                        cost_data: dict
                        try:
                            adjustment_input = (
                                usage_estimator.response_data(last_model_seen)
                                if guarded_chunks.timed_out and usage_chunk_data is None
                                else usage_estimator.billing_data(
                                    usage_chunk_data, last_model_seen
                                )
                            )
                            adjustment_input = _billing_response_with_service_tier(
                                adjustment_input,
                                upstream=self,
                                response=response,
                                request_body=request_body,
                                model_obj=model_obj,
                            )
                            cost_data = await adjust_payment_for_tokens(
                                fresh_key,
                                adjustment_input,
                                session,
                                max_cost_for_model,
                                model_obj,
                                self.provider_fee,
                                reservation_snapshot,
                                terminal_outcome=terminal_outcome,
                            )
                            usage_finalized = True
                        except Exception as e:
                            mark_terminal_outcome_unknown(
                                terminal_outcome, "stream settlement failed"
                            )
                            logger.critical(
                                "Error during usage finalization — CRITICAL",
                                extra={
                                    "key_hash": key.hashed_key[:8] + "...",
                                    "error": str(e),
                                },
                                exc_info=True,
                            )
                            # Release is a terminal billing state. Do not enqueue
                            # finalize_db_only from the generator's finally block
                            # and charge this request later.
                            usage_finalized = (
                                await self._release_failed_streaming_reservation(
                                    fresh_key,
                                    session,
                                    reservation_snapshot,
                                )
                            )
                            raise

                        if usage_chunk_data is None:
                            if stream_id is None:
                                id_prefix = "cmpl" if legacy_completion else "chatcmpl"
                                stream_id = f"{id_prefix}-{uuid.uuid4()}"
                            usage_chunk_data = {
                                "id": stream_id,
                                "object": "text_completion"
                                if legacy_completion
                                else "chat.completion.chunk",
                                "model": last_model_seen or "unknown",
                                "provider": provider_seen,
                                "choices": [],
                                "usage": {
                                    "prompt_tokens": cost_data.get("input_tokens", 0),
                                    "completion_tokens": cost_data.get(
                                        "output_tokens", 0
                                    ),
                                    "total_tokens": cost_data.get("input_tokens", 0)
                                    + cost_data.get("output_tokens", 0),
                                },
                            }

                        try:
                            self.inject_cost_metadata(
                                usage_chunk_data, cost_data, fresh_key
                            )
                        except Exception:
                            logger.exception(
                                "Failed to inject cost metadata into streaming chunk",
                                extra={
                                    "key_hash": key.hashed_key[:8] + "...",
                                },
                            )

                        yield f"data: {json.dumps(usage_chunk_data)}\n\n".encode()
                        usage_chunk_data = None

                if guarded_chunks.timed_out:
                    yield b'data: {"error":{"code":"UPSTREAM_TIMEOUT","message":"Upstream stream stalled"}}\n\n'
                elif done_seen:
                    yield b"data: [DONE]\n\n"

            except Exception:
                if outcome_state.finished:
                    # Billing failed: the client still gets the end we held back.
                    if usage_chunk_data is not None:
                        yield f"data: {json.dumps(usage_chunk_data)}\n\n".encode()
                    if done_seen:
                        yield b"data: [DONE]\n\n"
                raise
            finally:
                await stream_finalizer.run()

        # Remove inaccurate encoding headers from upstream response
        response_headers = _decoded_response_headers(response.headers)
        response_headers.pop("content-encoding", None)
        response_headers.pop("content-length", None)

        return ClosingStreamingResponse(
            stream_with_cost(max_cost_for_model),
            finalizer=stream_finalizer,
            ended=guarded_chunks.ended,
            status_code=response.status_code,
            headers=response_headers,
        )

    async def handle_non_streaming_chat_completion(
        self,
        response: httpx.Response,
        key: ApiKey,
        session: AsyncSession,
        deducted_max_cost: int,
        requested_model: str | None = None,
        model_obj: Model | None = None,
        reservation_snapshot: ReservationSnapshot | None = None,
        request_body: bytes | None = None,
        legacy_completion: bool = False,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> Response:
        """Handle non-streaming chat completion responses with token usage tracking and cost adjustment.

        Args:
            response: Response from upstream
            key: API key for the authenticated user
            session: Database session for updating balance
            deducted_max_cost: Maximum cost deducted upfront

        Returns:
            Response with cost data added to JSON body
        """
        logger.debug(
            "Processing non-streaming chat completion",
            extra={
                "key_hash": key.hashed_key[:8] + "...",
                "key_balance": key.balance,
                "response_status": response.status_code,
            },
        )

        content: bytes | None = None
        try:
            content = await response.aread()
            response_json = json.loads(content)
            self._apply_provider_field(response_json)

            logger.debug(
                "Parsed response JSON",
                extra={
                    "key_hash": key.hashed_key[:8] + "...",
                    "model": response_json.get("model", "unknown"),
                    "has_usage": "usage" in response_json,
                },
            )

            if requested_model:
                response_json["model"] = requested_model
            if "id" not in response_json or not isinstance(response_json["id"], str):
                prefix = "cmpl" if legacy_completion else "chatcmpl"
                response_json["id"] = f"{prefix}-{uuid.uuid4()}"

            usage = response_json.get("usage")
            if not isinstance(usage, dict) or not usage:
                usage_estimator = MissingUsageEstimator(request_body, model_obj)
                usage_estimator.observe(response_json)
                if usage_estimator.estimated_usage() is not None:
                    response_json["usage"] = usage_estimator.openai_response_data(
                        response_json.get("model")
                    )["usage"]

            cost_data = await adjust_payment_for_tokens(
                key,
                _billing_response_with_service_tier(
                    response_json,
                    upstream=self,
                    response=response,
                    request_body=request_body,
                    model_obj=model_obj,
                ),
                session,
                deducted_max_cost,
                model_obj,
                self.provider_fee,
                reservation_snapshot,
                terminal_outcome=terminal_outcome,
            )

            await session.refresh(key)
            remaining_balance_msats = key.balance

            # Merge the shared cost contract into usage for SDKs and OpenCode.
            if isinstance(response_json.get("usage"), dict):
                _inject_cost_into_usage(response_json, cost_data)
                response_json["usage"]["remaining_balance_msats"] = (
                    remaining_balance_msats
                )
                self._fold_cache_into_input_tokens(response_json["usage"])

            published_cost = _published_cost(cost_data)
            published_cost["sats_cost"] = published_cost["total_msats"] // 1000
            published_cost["remaining_balance_msats"] = remaining_balance_msats
            response_json["metadata"] = response_json.get("metadata") or {}
            response_json["metadata"]["routstr"] = {"cost": published_cost.copy()}
            response_json["cost"] = published_cost

            logger.debug(
                "Payment adjustment completed for non-streaming",
                extra={
                    "key_hash": key.hashed_key[:8] + "...",
                    "cost_data": cost_data,
                    "model": response_json.get("model", "unknown"),
                    "balance_after_adjustment": key.balance,
                },
            )

            allowed_headers = {
                "content-type",
                "cache-control",
                "date",
                "vary",
                "access-control-allow-origin",
                "access-control-allow-methods",
                "access-control-allow-headers",
                "access-control-allow-credentials",
                "access-control-expose-headers",
                "access-control-max-age",
            }

            response_headers = {
                k: v
                for k, v in response.headers.items()
                if k.lower() in allowed_headers
            }
            _inject_cost_response_headers(response_headers, cost_data)

            if requested_model:
                response_json["model"] = requested_model
            return Response(
                content=json.dumps(response_json).encode(),
                status_code=response.status_code,
                headers=response_headers,
                media_type="application/json",
            )
        except json.JSONDecodeError as e:
            logger.error(
                "Failed to parse JSON from upstream response",
                extra={
                    "error": str(e),
                    "key_hash": key.hashed_key[:8] + "...",
                    "content_preview": content[:200].decode(errors="ignore")
                    if content
                    else "empty",
                },
            )
            raise
        except Exception as e:
            logger.error(
                "Error processing non-streaming chat completion",
                extra={
                    "error": str(e),
                    "error_type": type(e).__name__,
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )
            raise

    async def handle_streaming_responses_completion(
        self,
        response: httpx.Response,
        key: ApiKey,
        max_cost_for_model: int,
        requested_model: str | None = None,
        model_obj: Model | None = None,
        reservation_snapshot: ReservationSnapshot | None = None,
        request_body: bytes | None = None,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> StreamingResponse:
        """Handle streaming Responses API responses with token usage tracking and cost adjustment.

        Args:
            response: Streaming response from upstream
            key: API key for the authenticated user
            max_cost_for_model: Maximum cost deducted upfront for the model

        Returns:
            StreamingResponse with cost data injected at the end
        """
        outcome_state = TerminalOutcomeState()
        guarded_chunks = await self._guard_stream(
            response, model_obj, sse=True, outcome_state=outcome_state
        )

        usage_estimator = MissingUsageEstimator(request_body, model_obj)

        logger.debug(
            "Processing streaming Responses API completion",
            extra={
                "key_hash": key.hashed_key[:8] + "...",
                "key_balance": key.balance,
                "response_status": response.status_code,
            },
        )

        usage_finalized = False
        last_model_seen: str | None = None
        provider_seen: str | None = None
        usage_chunk_data: dict | None = None

        async def finalize_db_only() -> None:
            nonlocal usage_finalized
            if usage_finalized:
                return
            try:
                async with create_session() as new_session:
                    fresh_key = await new_session.get(key.__class__, key.hashed_key)
                    if not fresh_key:
                        mark_terminal_outcome_unknown(
                            terminal_outcome, "stream fallback billing key missing"
                        )
                        return
                    try:
                        fallback_input = (
                            usage_estimator.billing_data(
                                usage_chunk_data, last_model_seen
                            )
                            if usage_chunk_data is not None
                            and usage_chunk_data.get("type") == "response.failed"
                            else usage_estimator.response_data(last_model_seen)
                        )
                        await adjust_payment_for_tokens(
                            fresh_key,
                            _billing_response_with_service_tier(
                                fallback_input,
                                upstream=self,
                                response=response,
                                request_body=request_body,
                                model_obj=model_obj,
                            ),
                            new_session,
                            max_cost_for_model,
                            model_obj,
                            self.provider_fee,
                            reservation_snapshot,
                            terminal_outcome=terminal_outcome,
                            terminal_usage=outcome_state.usage,
                        )
                        usage_finalized = True
                    except Exception:
                        mark_terminal_outcome_unknown(
                            terminal_outcome, "stream fallback settlement failed"
                        )
                        logger.exception(
                            "Fallback Responses billing finalization failed; releasing reservation",
                            extra={"key_hash": key.hashed_key[:8] + "..."},
                        )
                        usage_finalized = (
                            await self._release_failed_streaming_reservation(
                                fresh_key, new_session, reservation_snapshot
                            )
                        )
            except Exception:
                mark_terminal_outcome_unknown(
                    terminal_outcome, "stream fallback database unavailable"
                )
                logger.exception(
                    "Fallback Responses billing recovery could not access the database",
                    extra={"key_hash": key.hashed_key[:8] + "..."},
                )

        stream_finalizer = PersistentStreamFinalizer(
            lambda: finalize_and_close_stream(
                None if usage_finalized else finalize_db_only,
                response,
            )
        )

        async def stream_with_responses_cost(
            max_cost_for_model: int,
        ) -> AsyncGenerator[bytes, None]:
            nonlocal usage_finalized, last_model_seen, usage_chunk_data
            reasoning_tokens: int = 0
            usage_chunk_prefix = b""
            usage_chunk_sent = False
            done_seen: bool = False

            def _process_event(
                raw_event: bytes, final: bool = False
            ) -> Iterator[bytes]:
                """Process one complete SSE event block for the Responses API.

                Buffers full events (delimited by a blank line) so parsing is
                boundary-independent, gathers ``data:`` lines, drops comment/
                keepalive lines (e.g. OpenRouter's ``: OPENROUTER PROCESSING``),
                and preserves ``event:``/``id:`` fields attached to their data
                line so Responses API event framing stays intact.
                """
                nonlocal last_model_seen, usage_chunk_data, done_seen, provider_seen
                nonlocal reasoning_tokens, usage_chunk_prefix

                event = raw_event.strip(b"\r\n")
                if not event:
                    return

                field_lines: list[bytes] = []
                data_lines: list[bytes] = []
                for line in event.split(b"\n"):
                    line = line.rstrip(b"\r")
                    if line.startswith(b"data:"):
                        data_lines.append(line[len(b"data:") :].lstrip(b" "))
                    elif line.startswith(b":"):
                        # SSE comment / keepalive - drop.
                        continue
                    elif line:
                        # Preserve event:/id:/retry: (Responses API event names).
                        field_lines.append(line)

                if not data_lines:
                    return

                data = b"\n".join(data_lines)
                if not data.strip():
                    return

                prefix = b"".join(fl + b"\n" for fl in field_lines)

                if data.strip() == b"[DONE]":
                    done_seen = outcome_state.finished = True
                    return

                obj = json_codec.loads(data)

                if isinstance(obj, dict):
                    outcome_state.observe(obj)
                    provider_seen = self._stamp_streamed_provider(obj, provider_seen)
                    if obj.get("model"):
                        last_model_seen = str(obj.get("model"))
                    if requested_model:
                        obj["model"] = requested_model

                    # Track reasoning tokens for Responses API
                    if usage := obj.get("usage", {}):
                        if isinstance(usage, dict) and "reasoning_tokens" in usage:
                            reasoning_tokens += usage.get("reasoning_tokens", 0)

                    # Terminal Responses events carry the final measured usage.
                    chunk_type = obj.get("type", "")
                    if chunk_type in (
                        "response.completed",
                        "response.incomplete",
                        "response.failed",
                    ):
                        usage_chunk_data = obj
                        usage_chunk_prefix = (
                            prefix if chunk_type == "response.failed" else b""
                        )
                        if not usage_estimator.output_text:
                            usage_estimator.observe(obj)
                        return

                    usage_estimator.observe(obj)
                    yield prefix + b"data: " + json_codec.dumps(obj) + b"\n\n"
                else:
                    if final:
                        # Final flush of a truncated tail: upstream closed
                        # mid-event, so ``data`` is incomplete JSON. Dropping it
                        # avoids handing the client an invalid ``data:`` frame.
                        return
                    # Re-prefix each line so multi-line ``data`` stays valid SSE
                    # framing for the client.
                    body = b"".join(b"data: " + ln + b"\n" for ln in data.split(b"\n"))
                    yield prefix + body + b"\n"

            async def finalize_with_cost() -> bytes | None:
                nonlocal usage_finalized, usage_chunk_data
                # Always emit a cost-bearing data chunk
                async with create_session() as session:
                    fresh_key = await session.get(key.__class__, key.hashed_key)
                    if fresh_key:
                        cost_data: dict
                        try:
                            adjustment_input = (
                                usage_estimator.response_data(last_model_seen)
                                if guarded_chunks.timed_out and usage_chunk_data is None
                                else usage_estimator.billing_data(
                                    usage_chunk_data, last_model_seen
                                )
                            )
                            adjustment_input = _billing_response_with_service_tier(
                                adjustment_input,
                                upstream=self,
                                response=response,
                                request_body=request_body,
                                model_obj=model_obj,
                            )
                            cost_data = await adjust_payment_for_tokens(
                                fresh_key,
                                adjustment_input,
                                session,
                                max_cost_for_model,
                                model_obj,
                                self.provider_fee,
                                reservation_snapshot,
                                terminal_outcome=terminal_outcome,
                            )
                            usage_finalized = True
                        except Exception as e:
                            mark_terminal_outcome_unknown(
                                terminal_outcome, "Responses stream settlement failed"
                            )
                            logger.critical(
                                "Error during Responses API usage finalization — CRITICAL",
                                extra={
                                    "key_hash": key.hashed_key[:8] + "...",
                                    "error": str(e),
                                },
                                exc_info=True,
                            )
                            usage_finalized = (
                                await self._release_failed_streaming_reservation(
                                    fresh_key,
                                    session,
                                    reservation_snapshot,
                                )
                            )
                            raise

                        if usage_chunk_data is None:
                            usage_chunk_data = {
                                "type": "response.failed"
                                if guarded_chunks.timed_out or outcome_state.failed
                                else "response.completed",
                                "provider": provider_seen,
                                "response": {
                                    "model": last_model_seen or "unknown",
                                    "usage": {
                                        "input_tokens": cost_data.get(
                                            "input_tokens", 0
                                        ),
                                        "output_tokens": cost_data.get(
                                            "output_tokens", 0
                                        ),
                                        "total_tokens": cost_data.get("input_tokens", 0)
                                        + cost_data.get("output_tokens", 0),
                                    },
                                },
                                "usage": {
                                    "input_tokens": cost_data.get("input_tokens", 0),
                                    "output_tokens": cost_data.get("output_tokens", 0),
                                    "total_tokens": cost_data.get("input_tokens", 0)
                                    + cost_data.get("output_tokens", 0),
                                },
                            }
                        if guarded_chunks.timed_out:
                            usage_chunk_data["type"] = "response.failed"
                            response_data = usage_chunk_data.get("response")
                            if isinstance(response_data, dict):
                                response_data["error"] = {
                                    "code": "UPSTREAM_TIMEOUT",
                                    "message": "Upstream stream stalled",
                                }

                        try:
                            self.inject_cost_metadata(
                                usage_chunk_data, cost_data, fresh_key
                            )
                        except Exception:
                            logger.exception(
                                "Failed to inject cost metadata into Responses streaming chunk",
                                extra={
                                    "key_hash": key.hashed_key[:8] + "...",
                                },
                            )

                        return (
                            usage_chunk_prefix
                            + f"data: {json.dumps(usage_chunk_data)}\n\n".encode()
                        )
                return None

            try:
                # Buffer across network chunks; dispatch only on the SSE event
                # delimiter so parsing is independent of byte boundaries.
                splitter = SSEEventSplitter()
                async for chunk in guarded_chunks:
                    for raw_event in splitter.feed(chunk):
                        for out in _process_event(raw_event):
                            yield out
                        if (
                            not usage_finalized
                            and usage_chunk_data is not None
                            and usage_chunk_data.get("type") == "response.failed"
                        ):
                            # A failed terminal is already complete: settle and
                            # deliver it before another upstream read can fail.
                            cost_event = await finalize_with_cost()
                            if cost_event is not None:
                                usage_chunk_sent = True
                                yield cost_event

                buffer = splitter.flush()
                if buffer.strip():
                    for out in _process_event(buffer, final=True):
                        yield out

                if not usage_finalized:
                    cost_event = await finalize_with_cost()
                    if cost_event is not None:
                        usage_chunk_sent = True
                        yield cost_event

                if guarded_chunks.timed_out and (
                    usage_chunk_data is None
                    or usage_chunk_data.get("type") != "response.failed"
                ):
                    yield b'data: {"error":{"code":"UPSTREAM_TIMEOUT","message":"Upstream stream stalled"}}\n\n'
                if done_seen and not guarded_chunks.timed_out:
                    yield b"data: [DONE]\n\n"

            except Exception:
                if outcome_state.finished and not usage_chunk_sent:
                    # Billing failed: the client still gets the end we held back.
                    if usage_chunk_data is not None:
                        yield (
                            usage_chunk_prefix
                            + f"data: {json.dumps(usage_chunk_data)}\n\n".encode()
                        )
                    if done_seen:
                        yield b"data: [DONE]\n\n"
                raise
            finally:
                await stream_finalizer.run()

        # Remove inaccurate encoding headers from upstream response
        response_headers = _decoded_response_headers(response.headers)
        response_headers.pop("content-encoding", None)
        response_headers.pop("content-length", None)

        return ClosingStreamingResponse(
            stream_with_responses_cost(max_cost_for_model),
            finalizer=stream_finalizer,
            ended=guarded_chunks.ended,
            status_code=response.status_code,
            headers=response_headers,
        )

    async def handle_non_streaming_responses_completion(
        self,
        response: httpx.Response,
        key: ApiKey,
        session: AsyncSession,
        deducted_max_cost: int,
        requested_model: str | None = None,
        model_obj: Model | None = None,
        reservation_snapshot: ReservationSnapshot | None = None,
        request_body: bytes | None = None,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> Response:
        """Handle non-streaming Responses API responses with token usage tracking and cost adjustment.

        Args:
            response: Response from upstream
            key: API key for the authenticated user
            session: Database session for updating balance
            deducted_max_cost: Maximum cost deducted upfront

        Returns:
            Response with cost data added to JSON body
        """
        logger.debug(
            "Processing non-streaming Responses API completion",
            extra={
                "key_hash": key.hashed_key[:8] + "...",
                "key_balance": key.balance,
                "response_status": response.status_code,
            },
        )

        content: bytes | None = None
        try:
            content = await response.aread()
            response_json = json.loads(content)
            self._apply_provider_field(response_json)

            logger.debug(
                "Parsed Responses API response JSON",
                extra={
                    "key_hash": key.hashed_key[:8] + "...",
                    "model": response_json.get("model", "unknown"),
                    "has_usage": "usage" in response_json,
                    "has_reasoning_tokens": "usage" in response_json
                    and isinstance(response_json.get("usage"), dict)
                    and "reasoning_tokens" in response_json["usage"],
                },
            )

            if not isinstance(response_json.get("usage"), dict):
                usage_estimator = MissingUsageEstimator(request_body, model_obj)
                usage_estimator.observe(response_json)
                estimated = usage_estimator.estimated_usage(response_json.get("model"))
                if estimated is not None:
                    response_json["usage"] = estimated

            if requested_model:
                response_json["model"] = requested_model
            if "id" not in response_json or not isinstance(response_json["id"], str):
                response_json["id"] = f"chatcmpl-{uuid.uuid4()}"

            cost_data = await adjust_payment_for_tokens(
                key,
                _billing_response_with_service_tier(
                    response_json,
                    upstream=self,
                    response=response,
                    request_body=request_body,
                    model_obj=model_obj,
                ),
                session,
                deducted_max_cost,
                model_obj,
                self.provider_fee,
                reservation_snapshot,
                terminal_outcome=terminal_outcome,
            )

            await session.refresh(key)
            remaining_balance_msats = key.balance

            # Merge the shared cost contract into usage for SDKs and OpenCode.
            if isinstance(response_json.get("usage"), dict):
                _inject_cost_into_usage(response_json, cost_data)
                response_json["usage"]["remaining_balance_msats"] = (
                    remaining_balance_msats
                )
                self._fold_cache_into_input_tokens(response_json["usage"])

            published_cost = _published_cost(cost_data)
            published_cost["sats_cost"] = published_cost["total_msats"] // 1000
            published_cost["remaining_balance_msats"] = remaining_balance_msats
            response_json["metadata"] = response_json.get("metadata") or {}
            response_json["metadata"]["routstr"] = {"cost": published_cost.copy()}
            response_json["cost"] = published_cost

            logger.debug(
                "Payment adjustment completed for non-streaming Responses API",
                extra={
                    "key_hash": key.hashed_key[:8] + "...",
                    "cost_data": cost_data,
                    "model": response_json.get("model", "unknown"),
                    "balance_after_adjustment": key.balance,
                },
            )

            allowed_headers = {
                "content-type",
                "cache-control",
                "date",
                "vary",
                "access-control-allow-origin",
                "access-control-allow-methods",
                "access-control-allow-headers",
                "access-control-allow-credentials",
                "access-control-expose-headers",
                "access-control-max-age",
            }

            response_headers = {
                k: v
                for k, v in response.headers.items()
                if k.lower() in allowed_headers
            }
            _inject_cost_response_headers(response_headers, cost_data)

            if requested_model:
                response_json["model"] = requested_model
            return Response(
                content=json.dumps(response_json).encode(),
                status_code=response.status_code,
                headers=response_headers,
                media_type="application/json",
            )
        except json.JSONDecodeError as e:
            logger.error(
                "Failed to parse JSON from upstream Responses API response",
                extra={
                    "error": str(e),
                    "key_hash": key.hashed_key[:8] + "...",
                    "content_preview": content[:200].decode(errors="ignore")
                    if content
                    else "empty",
                },
            )
            raise
        except Exception as e:
            logger.error(
                "Error processing non-streaming Responses API completion",
                extra={
                    "error": str(e),
                    "error_type": type(e).__name__,
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )
            raise

    async def handle_image_generation(
        self,
        response: httpx.Response,
        key: ApiKey,
        session: AsyncSession,
        max_cost_for_model: int,
        model_obj: Model | None,
        reservation_snapshot: ReservationSnapshot | None = None,
        request_body: bytes | None = None,
        path: str = "",
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> Response:
        """Settle an image response on what it carried.

        ``settle_image_sats`` picks the unit the model's price book names:
        the upstream's own USD cost, reported image tokens, or a flat price
        per image returned. A response with nothing to bill releases the
        reservation, and none is charged past it.
        """
        from ..core.settings import settings

        model_id = model_obj.id if model_obj else "unknown"
        try:
            content = await _read_bounded(response, settings.image_max_response_bytes)
        except UpstreamError:
            # The upstream answered 200 and has billed the node; the quote is
            # what the key agreed to, so it is charged though the body is not
            # relayed.
            logger.error(
                "Image response exceeded the size limit; charging the reservation",
                extra={
                    "model": model_id,
                    "reserved_msats": max_cost_for_model,
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )
            await adjust_payment_for_tokens(
                key,
                {"model": model_id, "usage": None},
                session,
                max_cost_for_model,
                model_obj,
                self.provider_fee,
                reservation_snapshot,
                precomputed_cost=calculate_flat_cost(1, max_cost_for_model / 1000),
                terminal_outcome=terminal_outcome,
            )
            raise
        content_type = response.headers.get("content-type")
        is_json = _is_json_content_type(content_type) if content_type else True
        usage = read_image_response(content, is_json)
        body = parse_json_body(request_body)
        total_sats = settle_image_sats(model_obj, body, usage, path)

        if total_sats is None:
            # The upstream reported no cost or usage we can bill on. An
            # estimate is not a bill, so release the reservation.
            total_sats = 0.0
            logger.warning(
                "Image response reports no billable cost or usage; releasing "
                "the reservation",
                extra={
                    "model": model_id,
                    "image_count": usage.image_count,
                    "reserved_msats": max_cost_for_model,
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )

        if total_sats * 1000 > max_cost_for_model:
            # The quote is what the key agreed to; an upstream charging more
            # than it is the node's loss to reconcile, not the key's.
            logger.error(
                "Image settlement exceeded its reservation; charging the reservation",
                extra={
                    "model": model_id,
                    "settled_msats": math.ceil(total_sats * 1000),
                    "reserved_msats": max_cost_for_model,
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )
            total_sats = max_cost_for_model / 1000

        if usage.image_count > 0 and total_sats <= 0:
            logger.warning(
                "Image response carries no per-image price; releasing the "
                "reservation instead of billing a rate we do not have",
                extra={
                    "model": model_id,
                    "image_count": usage.image_count,
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )

        cost_data = await adjust_payment_for_tokens(
            key,
            {"model": model_id, "usage": None},
            session,
            max_cost_for_model,
            model_obj,
            self.provider_fee,
            reservation_snapshot,
            precomputed_cost=calculate_flat_cost(
                1 if usage.image_count > 0 else 0, total_sats
            ),
            terminal_outcome=terminal_outcome,
        )

        logger.info(
            "Settled image generation request",
            extra={
                "model": model_id,
                "image_count": usage.image_count,
                "output_image_tokens": usage.output_image_tokens,
                "upstream_cost_usd": usage.upstream_cost_usd,
                "total_sats": total_sats,
                "key_hash": key.hashed_key[:8] + "...",
            },
        )

        # Upstream framing and X-Routstr-* headers are dropped; Routstr's own
        # X-Routstr-* values are set below.
        headers = _decoded_response_headers(response.headers)
        _inject_cost_response_headers(headers, cost_data)
        # The body is relayed as the upstream sent it, often raw image bytes,
        # so the provider and image count that chat responses carry in JSON
        # are given as headers instead.
        attribution: dict[str, Any] = {}
        if is_json:
            reported = _header_safe(usage.provider or "")
            if reported:
                attribution["provider"] = reported
        self._apply_provider_field(attribution)
        headers["X-Routstr-Provider"] = _header_safe(str(attribution["provider"]))
        provider_url = _header_safe(str(attribution.get("provider_url") or ""), 2048)
        if provider_url:
            headers["X-Routstr-Provider-Url"] = provider_url
        headers["X-Routstr-Image-Count"] = str(usage.image_count)

        return Response(
            content=self.adapt_image_response(path, request_body, content),
            status_code=response.status_code,
            headers=headers,
            media_type=content_type,
        )

    async def _finalize_generic_streaming_payment(
        self,
        key_hash: str,
        max_cost: int,
        path: str,
        model_obj: Model | None,
        provider_fee: float | None,
        reservation_snapshot: ReservationSnapshot,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> None:
        """Finalize payment for a generic streaming request."""
        try:
            async with create_session() as session:
                key = await session.get(ApiKey, key_hash)
                if not key:
                    mark_terminal_outcome_unknown(
                        terminal_outcome, "generic stream billing key missing"
                    )
                    logger.warning(
                        "Key not found during generic streaming payment finalization",
                        extra={"key_hash": key_hash[:8] + "..."},
                    )
                    return

                try:
                    # Generic opaque streams have no request/response token seam.
                    # Missing usage therefore releases the reservation; the hold is
                    # never treated as evidence of consumption.
                    await adjust_payment_for_tokens(
                        key,
                        {"model": "unknown", "usage": None},
                        session,
                        max_cost,
                        model_obj=model_obj,
                        provider_fee=provider_fee,
                        reservation_snapshot=reservation_snapshot,
                        terminal_outcome=terminal_outcome,
                    )
                    logger.debug(
                        "Finalized generic streaming payment",
                        extra={
                            "path": path,
                            "key_hash": key_hash[:8] + "...",
                        },
                    )
                except Exception as e:
                    mark_terminal_outcome_unknown(
                        terminal_outcome, "generic stream settlement failed"
                    )
                    logger.error(
                        "Error finalizing generic streaming payment",
                        extra={
                            "error": str(e),
                            "key_hash": key_hash[:8] + "...",
                            "path": path,
                        },
                    )
        except Exception:
            mark_terminal_outcome_unknown(
                terminal_outcome, "generic stream settlement incomplete"
            )

    async def _stream_generic_with_settlement(
        self,
        response: httpx.Response,
        key_hash: str,
        max_cost: int,
        path: str,
        model_obj: Model | None,
        provider_fee: float | None,
        reservation_snapshot: ReservationSnapshot,
        finalizer: PersistentStreamFinalizer | None = None,
        guarded_chunks: GuardedStream | None = None,
    ) -> AsyncGenerator[bytes, None]:
        """Relay an opaque stream and settle it even if the caller disconnects."""
        if finalizer is None:
            finalizer = PersistentStreamFinalizer(
                lambda: finalize_and_close_stream(
                    lambda: self._finalize_generic_streaming_payment(
                        key_hash,
                        max_cost,
                        path,
                        model_obj,
                        provider_fee,
                        reservation_snapshot,
                    ),
                    response,
                )
            )
        try:
            if guarded_chunks is None:
                guarded_chunks = await self._guard_stream(
                    response, model_obj, sse=False
                )
            async for chunk in guarded_chunks:
                yield chunk
            if guarded_chunks.timed_out:
                raise UpstreamError(
                    "Upstream stream stalled",
                    status_code=UPSTREAM_ERROR_STATUS,
                    code="UPSTREAM_TIMEOUT",
                )
        finally:
            await finalizer.run()

    async def _generic_streaming_response(
        self,
        response: httpx.Response,
        key_hash: str,
        max_cost: int,
        path: str,
        model_obj: Model | None,
        provider_fee: float | None,
        reservation_snapshot: ReservationSnapshot,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> ClosingStreamingResponse:
        guarded_chunks = await self._guard_stream(response, model_obj, sse=False)
        finalizer = PersistentStreamFinalizer(
            lambda: finalize_and_close_stream(
                lambda: self._finalize_generic_streaming_payment(
                    key_hash,
                    max_cost,
                    path,
                    model_obj,
                    provider_fee,
                    reservation_snapshot,
                    terminal_outcome,
                ),
                response,
            )
        )
        stream = self._stream_generic_with_settlement(
            response,
            key_hash,
            max_cost,
            path,
            model_obj,
            provider_fee,
            reservation_snapshot,
            finalizer,
            guarded_chunks,
        )
        return ClosingStreamingResponse(
            stream,
            finalizer=finalizer,
            ended=guarded_chunks.ended,
            status_code=response.status_code,
            headers=_decoded_response_headers(response.headers),
        )

    async def handle_streaming_messages_completion(
        self,
        response: httpx.Response,
        key: ApiKey,
        max_cost_for_model: int,
        requested_model: str | None = None,
        model_obj: Model | None = None,
        reservation_snapshot: ReservationSnapshot | None = None,
        request_body: bytes | None = None,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> StreamingResponse:
        outcome_state = TerminalOutcomeState()
        guarded_chunks = await self._guard_stream(
            response, model_obj, sse=True, outcome_state=outcome_state
        )

        usage_estimator = MissingUsageEstimator(
            request_body, model_obj, count_native_tool_output=True
        )
        usage_finalized = False
        last_model_seen: str | None = None
        provider_seen: str | None = None
        prompt_usage: dict[str, int] | None = None
        usage_presence = UsageFieldPresence()
        inference_geo: str | None = None
        speed: str | None = None

        async def finalize_without_usage(*, charge_prompt: bool = True) -> bytes | None:
            nonlocal usage_finalized
            if usage_finalized:
                return None
            async with create_session() as new_session:
                fresh_key = await new_session.get(key.__class__, key.hashed_key)
                if not fresh_key:
                    mark_terminal_outcome_unknown(
                        terminal_outcome, "Messages fallback billing key missing"
                    )
                    usage_finalized = True
                    return None
                billing_data = usage_estimator.response_data(last_model_seen)
                if prompt_usage:
                    billing_data["usage"] = {
                        **prompt_usage,
                        "output_tokens": billing_data["usage"]["output_tokens"],
                        "estimated": True,
                    }
                try:
                    if not charge_prompt:
                        billing_data = usage_estimator.billing_data(
                            None, last_model_seen
                        )
                    # The estimate still bills the variant the hold was scaled
                    # for: what the stream reported, else what was requested.
                    if isinstance(billing_data["usage"], dict):
                        billing_data["usage"].update(
                            _requested_dimensions(usage_estimator.body)
                            | pricing_dimensions(
                                {"speed": speed, "inference_geo": inference_geo}
                            )
                        )
                    cost_data = await adjust_payment_for_tokens(
                        fresh_key,
                        _billing_response_with_service_tier(
                            billing_data,
                            upstream=self,
                            response=response,
                            request_body=request_body,
                            model_obj=model_obj,
                        ),
                        new_session,
                        max_cost_for_model,
                        model_obj,
                        self.provider_fee,
                        reservation_snapshot,
                        terminal_outcome=terminal_outcome,
                        usage_presence=usage_presence,
                        terminal_usage=outcome_state.usage,
                    )
                    usage_finalized = True
                    return f"event: cost\ndata: {json.dumps({'cost': cost_data})}\n\n".encode()
                except Exception as e:
                    mark_terminal_outcome_unknown(
                        terminal_outcome, "Messages fallback settlement failed"
                    )
                    logger.critical(
                        "Error during Messages API usage finalization — CRITICAL",
                        extra={
                            "key_hash": key.hashed_key[:8] + "...",
                            "error": str(e),
                        },
                        exc_info=True,
                    )
                    usage_finalized = await self._release_failed_streaming_reservation(
                        fresh_key,
                        new_session,
                        reservation_snapshot,
                    )
                    raise

        async def finalize_db_only() -> None:
            if not usage_finalized:
                try:
                    await finalize_without_usage()
                except Exception:
                    mark_terminal_outcome_unknown(
                        terminal_outcome, "Messages fallback settlement incomplete"
                    )

        stream_finalizer = PersistentStreamFinalizer(
            lambda: finalize_and_close_stream(finalize_db_only, response)
        )

        async def stream_with_cost(
            max_cost_for_model: int,
        ) -> AsyncGenerator[bytes, None]:
            nonlocal usage_finalized, last_model_seen, provider_seen, usage_presence
            nonlocal prompt_usage, inference_geo, speed
            stored_chunks: list[bytes] = []
            usage_seen = False
            input_tokens: int = 0
            output_tokens: int = 0
            cache_read_input_tokens: int = 0
            cache_creation_input_tokens: int = 0
            cache_creation: dict = {}
            server_tool_use: dict = {}
            total_cost: float = 0.0
            input_cost: float = 0.0
            output_cost: float = 0.0
            terminal_sse_buffer = bytearray()

            def _coerce_usd(value: object) -> float:
                if value is None or isinstance(value, bool):
                    return 0.0
                if not isinstance(value, (int, float, str)):
                    return 0.0
                try:
                    return max(0.0, float(value))
                except (TypeError, ValueError):
                    return 0.0

            def _absorb_usd(usage_or_root: dict) -> None:
                nonlocal total_cost, input_cost, output_cost
                cd = usage_or_root.get("cost_details")
                if isinstance(cd, dict):
                    total_cost = max(
                        total_cost,
                        _coerce_usd(cd.get("total_cost")),
                    )
                    input_cost = max(
                        input_cost,
                        _coerce_usd(cd.get("input_cost")),
                    )
                    output_cost = max(
                        output_cost,
                        _coerce_usd(cd.get("output_cost")),
                    )
                for field in ("total_cost", "cost"):
                    value = usage_or_root.get(field)
                    if isinstance(value, dict):
                        value = value.get("total_usd")
                    total_cost = max(total_cost, _coerce_usd(value))

            try:
                async for chunk in guarded_chunks:
                    stored_chunks.append(chunk)
                    terminal_sse_buffer = observe_terminal_sse_bytes(
                        outcome_state, terminal_sse_buffer, chunk
                    )
                    try:
                        decoded_chunk = chunk.decode("utf-8", errors="ignore")
                        modified_lines = []
                        changed = False
                        for field_lines, payload in _parse_sse_events(decoded_chunk):
                            modified_lines.extend(field_lines)
                            line = "\n".join(
                                "data: " + part for part in payload.split("\n")
                            )
                            try:
                                data = json.loads(payload)
                                if isinstance(data, dict):
                                    usage_presence = usage_presence.merged(
                                        event_usage_presence(data)
                                    )
                                    usage_estimator.observe(data)
                                    msg = data.get("message", {})
                                    if msg and msg.get("model"):
                                        last_model_seen = str(msg.get("model"))

                                    provider_added = "provider" not in data
                                    provider_seen = self._stamp_streamed_provider(
                                        data, provider_seen
                                    )

                                    if requested_model:
                                        # Apply requested_model override
                                        model_updated = False
                                        if msg:
                                            msg["model"] = requested_model
                                            model_updated = True
                                        if data.get("model"):
                                            data["model"] = requested_model
                                            model_updated = True

                                        if model_updated or provider_added:
                                            line = "data: " + json.dumps(data)
                                            changed = True
                                    elif provider_added:
                                        line = "data: " + json.dumps(data)
                                        changed = True

                                    if (
                                        isinstance(usage := msg.get("usage"), dict)
                                        and usage
                                    ):
                                        usage_seen = True
                                        input_tokens += usage.get("input_tokens", 0)
                                        output_tokens += usage.get("output_tokens", 0)
                                        cache_creation = (
                                            usage.get("cache_creation") or {}
                                        )
                                        # Anthropic's `message_start.usage`
                                        # carries the cumulative cache
                                        # snapshot for the prompt — pick
                                        # the max() so subsequent
                                        # `message_delta.usage` events
                                        # (which only restate the same
                                        # numbers) don't double-count.
                                        cache_read_input_tokens = max(
                                            cache_read_input_tokens,
                                            int(
                                                usage.get("cache_read_input_tokens", 0)
                                                or 0
                                            ),
                                        )
                                        cache_creation_input_tokens = max(
                                            cache_creation_input_tokens,
                                            int(
                                                usage.get(
                                                    "cache_creation_input_tokens",
                                                    0,
                                                )
                                                or 0
                                            ),
                                        )
                                        inference_geo = inference_geo or usage.get(
                                            "inference_geo"
                                        )
                                        speed = speed or usage.get("speed")
                                        _absorb_usd(usage)
                                        # litellm-adapted streams open with
                                        # zeroed usage; keep the estimate then.
                                        if (
                                            input_tokens
                                            or cache_read_input_tokens
                                            or cache_creation_input_tokens
                                        ):
                                            prompt_usage = {
                                                "input_tokens": input_tokens,
                                                "cache_read_input_tokens": cache_read_input_tokens,
                                                "cache_creation_input_tokens": cache_creation_input_tokens,
                                            }

                                    if (
                                        isinstance(usage := data.get("usage"), dict)
                                        and usage
                                    ):
                                        usage_seen = True
                                        # Not every stream states these on
                                        # `message_start`; keep the first
                                        # value seen on either event.
                                        inference_geo = inference_geo or usage.get(
                                            "inference_geo"
                                        )
                                        speed = speed or usage.get("speed")
                                        input_tokens = max(
                                            input_tokens,
                                            usage.get("input_tokens", 0),
                                        )
                                        output_tokens = max(
                                            output_tokens,
                                            usage.get("output_tokens", 0),
                                        )
                                        cache_read_input_tokens = max(
                                            cache_read_input_tokens,
                                            int(
                                                usage.get("cache_read_input_tokens", 0)
                                                or 0
                                            ),
                                        )
                                        cache_creation_input_tokens = max(
                                            cache_creation_input_tokens,
                                            int(
                                                usage.get(
                                                    "cache_creation_input_tokens",
                                                    0,
                                                )
                                                or 0
                                            ),
                                        )
                                        server_tool_use = (
                                            usage.get("server_tool_use")
                                            or server_tool_use
                                        )
                                        _absorb_usd(usage)
                                    # Some upstreams attach cost fields at
                                    # the event root rather than nested
                                    # under `usage`.
                                    _absorb_usd(data)
                            except json.JSONDecodeError:
                                pass
                            modified_lines.extend((line, ""))

                        if changed:
                            # The guard keeps an EOF tail unterminated; stamping
                            # metadata must not manufacture a complete event.
                            ending = decoded_chunk[len(decoded_chunk.rstrip("\r\n")) :]
                            yield (
                                "\n".join(modified_lines).rstrip("\n") + ending
                            ).encode("utf-8")
                        else:
                            yield chunk
                    except Exception:
                        yield chunk

                observe_terminal_sse_bytes(
                    outcome_state, terminal_sse_buffer, final=True
                )
                usage_data: dict[str, object] = {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_read_input_tokens": cache_read_input_tokens,
                    "cache_creation_input_tokens": cache_creation_input_tokens,
                }
                if cache_creation:
                    usage_data["cache_creation"] = cache_creation
                if server_tool_use:
                    usage_data["server_tool_use"] = server_tool_use
                if inference_geo:
                    usage_data["inference_geo"] = inference_geo
                if speed:
                    usage_data["speed"] = speed
                messages_dispatch.embed_usd_costs(
                    usage_data,
                    total_cost,
                    input_cost,
                    output_cost,
                )

                if (
                    usage_seen
                    or input_tokens > 0
                    or output_tokens > 0
                    or cache_read_input_tokens > 0
                    or cache_creation_input_tokens > 0
                    or total_cost > 0
                ):
                    async with create_session() as new_session:
                        fresh_key = await new_session.get(key.__class__, key.hashed_key)
                        if fresh_key:
                            try:
                                combined_data = {
                                    "model": last_model_seen or "unknown",
                                    "provider": provider_seen,
                                    "usage": usage_data,
                                }
                                cost_data = await adjust_payment_for_tokens(
                                    fresh_key,
                                    _billing_response_with_service_tier(
                                        combined_data,
                                        upstream=self,
                                        response=response,
                                        request_body=request_body,
                                        model_obj=model_obj,
                                        observed_dimensions=usage_estimator.observed_dimensions,
                                    ),
                                    new_session,
                                    max_cost_for_model,
                                    model_obj,
                                    self.provider_fee,
                                    reservation_snapshot,
                                    terminal_outcome=terminal_outcome,
                                    usage_presence=usage_presence,
                                    terminal_usage=outcome_state.usage,
                                )

                                self.inject_cost_metadata(
                                    combined_data, cost_data, fresh_key
                                )

                                usage_finalized = True
                                # Emit the full combined_data as the cost
                                yield f"event: cost\ndata: {json.dumps(combined_data)}\n\n".encode()
                            except Exception as e:
                                mark_terminal_outcome_unknown(
                                    terminal_outcome,
                                    "Messages stream settlement failed",
                                )
                                logger.critical(
                                    "Error during Messages API usage finalization — CRITICAL",
                                    extra={
                                        "key_hash": key.hashed_key[:8] + "...",
                                        "error": str(e),
                                    },
                                    exc_info=True,
                                )
                                usage_finalized = (
                                    await self._release_failed_streaming_reservation(
                                        fresh_key,
                                        new_session,
                                        reservation_snapshot,
                                    )
                                )
                                raise

                if not usage_finalized:
                    maybe_cost_event = await finalize_without_usage(
                        charge_prompt=guarded_chunks.timed_out
                    )
                    if maybe_cost_event is not None:
                        yield maybe_cost_event
                if guarded_chunks.timed_out:
                    yield b'event: error\ndata: {"error":{"code":"UPSTREAM_TIMEOUT","message":"Upstream stream stalled"}}\n\n'

            except Exception:
                if not usage_finalized:
                    await finalize_without_usage()
                raise
            finally:
                await stream_finalizer.run()

        response_headers = _decoded_response_headers(response.headers)
        response_headers.pop("content-encoding", None)
        response_headers.pop("content-length", None)

        return ClosingStreamingResponse(
            stream_with_cost(max_cost_for_model),
            finalizer=stream_finalizer,
            ended=guarded_chunks.ended,
            cut_event=messages_dispatch.ANSWER_CUT_EVENT,
            status_code=response.status_code,
            headers=response_headers,
        )

    async def handle_non_streaming_messages_completion(
        self,
        response: httpx.Response,
        key: ApiKey,
        session: AsyncSession,
        deducted_max_cost: int,
        requested_model: str | None = None,
        model_obj: Model | None = None,
        reservation_snapshot: ReservationSnapshot | None = None,
        request_body: bytes | None = None,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> Response:
        try:
            content = await response.aread()
            response_json = json.loads(content)

            if requested_model:
                if "model" in response_json:
                    response_json["model"] = requested_model
                if (
                    "message" in response_json
                    and isinstance(response_json["message"], dict)
                    and "model" in response_json["message"]
                ):
                    response_json["message"]["model"] = requested_model

            if not isinstance(response_json.get("usage"), dict):
                usage_estimator = MissingUsageEstimator(
                    request_body, model_obj, count_native_tool_output=True
                )
                usage_estimator.observe(response_json)
                estimated = usage_estimator.estimated_usage(response_json.get("model"))
                if estimated is not None:
                    response_json["usage"] = {
                        **estimated,
                        # Bill the variant the hold was scaled for.
                        **_requested_dimensions(usage_estimator.body),
                    }

            cost_data = await adjust_payment_for_tokens(
                key,
                _billing_response_with_service_tier(
                    response_json,
                    upstream=self,
                    response=response,
                    request_body=request_body,
                    model_obj=model_obj,
                ),
                session,
                deducted_max_cost,
                model_obj,
                self.provider_fee,
                reservation_snapshot,
                terminal_outcome=terminal_outcome,
            )

            self.inject_cost_metadata(response_json, cost_data, key)

            allowed_headers = {
                "content-type",
                "cache-control",
                "date",
                "vary",
                "access-control-allow-origin",
                "access-control-allow-methods",
                "access-control-allow-headers",
                "access-control-allow-credentials",
                "access-control-expose-headers",
                "access-control-max-age",
            }

            response_headers = {
                k: v
                for k, v in response.headers.items()
                if k.lower() in allowed_headers
            }

            # Inject the same cost headers used by every paid response path.
            _inject_cost_response_headers(response_headers, cost_data)

            return Response(
                content=json.dumps(response_json).encode(),
                status_code=response.status_code,
                headers=response_headers,
                media_type="application/json",
            )
        except Exception:
            raise

    # ------------------------------------------------------------------
    # Litellm /v1/messages dispatch (thin wrappers)
    #
    # The actual translation logic lives in ``messages_dispatch``. These
    # method shims exist so subclasses and tests can keep the original
    # provider-bound API.
    # ------------------------------------------------------------------

    _coerce_litellm_payload = staticmethod(messages_dispatch.coerce_litellm_payload)
    _parse_sse_blocks = staticmethod(messages_dispatch.parse_sse_blocks)
    _events_from_chunk = staticmethod(messages_dispatch.events_from_chunk)

    async def _aggregate_anthropic_events_to_message(
        self, iterator: AsyncIterator[Any]
    ) -> dict:
        return await messages_dispatch.aggregate_anthropic_events_to_message(iterator)

    def transform_messages_stream(
        self, stream: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        return stream

    def adapt_messages_request(self, body: dict, model_obj: Model) -> str:
        """Rewrite an allowlisted /v1/messages body for this upstream.

        Returns a suffix appended to the upstream model name, empty when the
        provider needs none. Subclasses override this to express an Anthropic
        feature the upstream spells differently; the base forwards the body
        untouched.
        """
        return ""

    async def _dispatch_anthropic_messages(
        self,
        request_body: bytes | None,
        model_obj: Model,
        *,
        log_extra: dict[str, Any] | None = None,
    ) -> tuple[bool, Any, str | None]:
        return await messages_dispatch.dispatch_anthropic_messages(
            request_body=request_body,
            model_obj=model_obj,
            base_url=self.base_url,
            api_key=self.api_key,
            provider_prefix=self.get_litellm_provider_prefix(),
            transform_model_name=self.transform_model_name,
            adapt_request=lambda body: self.adapt_messages_request(body, model_obj),
            transform_stream=self.transform_messages_stream,
            log_extra=log_extra,
        )

    async def _forward_messages_via_litellm(
        self,
        request_body: bytes | None,
        key: ApiKey,
        session: AsyncSession,
        max_cost_for_model: int,
        model_obj: Model,
        reservation_snapshot: ReservationSnapshot | None = None,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> Response | StreamingResponse:
        """Translate /v1/messages to upstream chat/completions via litellm.

        Used when the upstream provider does not natively serve Anthropic
        Messages (i.e. supports_anthropic_messages is False). Cost
        tracking and metadata injection mirror the native messages path.
        """
        stream, result, requested_model = await self._dispatch_anthropic_messages(
            request_body,
            model_obj,
            log_extra={"key_hash": key.hashed_key[:8] + "..."},
        )

        if stream:
            return self._stream_litellm_messages(
                cast(AsyncIterator[Any], result),
                key,
                max_cost_for_model,
                requested_model,
                model_obj,
                reservation_snapshot,
                request_body,
                terminal_outcome,
            )

        response_json = messages_dispatch.coerce_litellm_payload(result)
        if requested_model and "model" in response_json:
            response_json["model"] = requested_model
        if not isinstance(response_json.get("usage"), dict):
            usage_estimator = MissingUsageEstimator(request_body, model_obj)
            usage_estimator.observe(response_json)
            response_json["usage"] = usage_estimator.response_data(
                response_json.get("model")
            )["usage"]

        cost_data = await adjust_payment_for_tokens(
            key,
            response_json,
            session,
            max_cost_for_model,
            model_obj,
            self.provider_fee,
            reservation_snapshot,
            terminal_outcome=terminal_outcome,
        )
        self.inject_cost_metadata(response_json, cost_data, key)

        # Inject the same cost headers used by every paid response path.
        response_headers: dict[str, str] = {}
        _inject_cost_response_headers(response_headers, cost_data)

        return Response(
            content=json.dumps(response_json).encode(),
            status_code=200,
            headers=response_headers,
            media_type="application/json",
        )

    async def _forward_x_cashu_messages_via_litellm(
        self,
        request_body: bytes,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        model_obj: Model,
        mint: str | None = None,
        request_id: str | None = None,
        _refund: _XCashuRefund | None = None,
    ) -> Response | StreamingResponse:
        """Dispatch /v1/messages via litellm for x-cashu payments.

        Computes cost from upstream usage, refunds the unspent balance via
        an X-Cashu response header, and returns the Anthropic-shaped body.
        """
        _refund = _refund or _XCashuRefund(self)
        stream, result, requested_model = await self._dispatch_anthropic_messages(
            request_body,
            model_obj,
            log_extra={"payment_unit": unit, "payment_amount": amount},
        )

        if stream:
            return await self._stream_x_cashu_litellm_messages(
                cast(AsyncIterator[Any], result),
                amount,
                unit,
                max_cost_for_model,
                requested_model,
                mint,
                request_id,
                model_obj,
                _refund=_refund,
                request_body=request_body,
            )

        response_json = messages_dispatch.coerce_litellm_payload(result)
        terminal_outcome = terminal_outcome_context(request_id, model_obj)
        self._apply_provider_field(response_json)
        if requested_model and "model" in response_json:
            response_json["model"] = requested_model

        response_headers: dict[str, str] = {}
        refund_amount_sent = 0
        # A refund whose send raised may still have reached the client.
        refund_attempted = 0
        try:
            cost_data = await self.get_x_cashu_cost(
                response_json, max_cost_for_model, model_obj
            )

            if (
                cost_data
                and "usage" in response_json
                and isinstance(response_json["usage"], dict)
            ):
                _inject_cost_into_usage(response_json, cost_data)
                self._fold_cache_into_input_tokens(response_json["usage"])

            if cost_data:
                _inject_cost_response_headers(response_headers, cost_data)
                refund_amount = messages_dispatch.compute_refund(
                    amount, unit, cost_data.total_msats
                )
                if refund_amount > 0:
                    try:
                        refund_attempted = refund_amount
                        refund_token = await _refund.send(
                            refund_amount,
                            unit,
                            mint,
                            request_id=request_id,
                        )
                    except BaseException:
                        mark_terminal_outcome_unknown(
                            terminal_outcome,
                            "X-Cashu LiteLLM refund commit ambiguous",
                            revenue_msats=cashu_retained_msats(
                                amount, unit, refund_amount
                            ),
                        )
                        raise
                    response_headers["X-Cashu"] = refund_token
                    refund_amount_sent = refund_amount
                    logger.info(
                        "Refund processed for non-streaming /v1/messages via litellm",
                        extra={
                            "refund_amount": refund_amount,
                            "unit": unit,
                            "model": response_json.get("model", "unknown"),
                        },
                    )

                record_x_cashu_terminal_outcome(
                    terminal_outcome,
                    cost_data,
                    amount=amount,
                    unit=unit,
                    refund_amount=refund_amount_sent,
                )
        except Exception as exc:
            mark_terminal_outcome_unknown(
                terminal_outcome,
                "X-Cashu LiteLLM settlement failed",
                revenue_msats=_retained_after_failed_settlement(
                    amount, unit, max_cost_for_model, refund_attempted
                ),
            )
            logger.error(
                "Error settling non-streaming /v1/messages",
                extra={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "amount": amount,
                    "unit": unit,
                },
            )
            return await _refund.serve_body(
                json.dumps(response_json).encode(),
                200,
                {},
                amount,
                unit,
                max_cost_for_model,
                mint,
                request_id,
                media_type="application/json",
            )

        return Response(
            content=json.dumps(response_json).encode(),
            status_code=200,
            headers=response_headers,
            media_type="application/json",
        )

    _compute_refund = staticmethod(messages_dispatch.compute_refund)

    def _stream_litellm_messages(
        self,
        iterator: AsyncIterator[Any],
        key: ApiKey,
        max_cost_for_model: int,
        requested_model: str | None,
        model_obj: Model | None = None,
        reservation_snapshot: ReservationSnapshot | None = None,
        request_body: bytes | None = None,
        terminal_outcome: TerminalOutcomeContext | None = None,
    ) -> StreamingResponse:
        """Re-emit a litellm Anthropic-event iterator as live SSE bytes
        with cost reconciliation appended at end of stream."""

        usage_estimator = MissingUsageEstimator(request_body, model_obj)
        usage_finalized = False
        last_model_seen: str | None = None
        usage_presence = UsageFieldPresence()
        outcome_state = TerminalOutcomeState()

        async def finalize_without_usage(*, charge_prompt: bool = True) -> bytes | None:
            nonlocal usage_finalized
            if usage_finalized:
                return None
            if outcome_state.ended():
                logger.warning(
                    "Finalizing /v1/messages stream with locally estimated "
                    "usage because the upstream omitted `usage` from SSE. "
                    "Check that the upstream emits a final usage chunk; the "
                    "reservation ceiling will not be used as the charge.",
                    extra={
                        "key_hash": key.hashed_key[:8] + "...",
                        "model": last_model_seen or "unknown",
                        "provider": self.provider_type or self.base_url,
                        "max_cost_msats": max_cost_for_model,
                    },
                )
            async with create_session() as new_session:
                fresh_key = await new_session.get(key.__class__, key.hashed_key)
                if not fresh_key:
                    mark_terminal_outcome_unknown(
                        terminal_outcome, "LiteLLM Messages billing key missing"
                    )
                    usage_finalized = True
                    return None
                try:
                    cost_data = await adjust_payment_for_tokens(
                        fresh_key,
                        usage_estimator.response_data(last_model_seen)
                        if charge_prompt
                        else usage_estimator.billing_data(None, last_model_seen),
                        new_session,
                        max_cost_for_model,
                        model_obj,
                        self.provider_fee,
                        reservation_snapshot,
                        terminal_outcome=terminal_outcome,
                        usage_presence=usage_presence,
                    )
                    usage_finalized = True
                    return (
                        f"event: cost\ndata: {json.dumps({'cost': cost_data})}\n\n"
                    ).encode()
                except Exception as e:
                    mark_terminal_outcome_unknown(
                        terminal_outcome, "LiteLLM Messages settlement failed"
                    )
                    logger.critical(
                        "Error during LiteLLM Messages usage finalization — CRITICAL",
                        extra={
                            "key_hash": key.hashed_key[:8] + "...",
                            "error": str(e),
                        },
                        exc_info=True,
                    )
                    usage_finalized = await self._release_failed_streaming_reservation(
                        fresh_key,
                        new_session,
                        reservation_snapshot,
                    )
                    raise

        async def finalize_stream() -> None:
            try:
                if not usage_finalized:
                    await finalize_without_usage()
            except Exception:
                mark_terminal_outcome_unknown(
                    terminal_outcome, "LiteLLM Messages settlement incomplete"
                )
            finally:
                await aclose_if_needed(iterator)

        stream_finalizer = PersistentStreamFinalizer(finalize_stream)

        async def annotated_events() -> AsyncGenerator[
            messages_dispatch.AnnotatedEvent, None
        ]:
            try:
                async for annotated in messages_dispatch.stream_annotated_events(
                    iterator, requested_model
                ):
                    yield annotated
            except Exception:
                # After the last event nothing is missing: bill what was reported.
                if not outcome_state.finished:
                    self._record_break(model_obj)
                    raise

        async def stream_with_cost() -> AsyncGenerator[bytes, None]:
            nonlocal usage_finalized, last_model_seen, usage_presence
            input_tokens = 0
            output_tokens = 0
            cache_read_input_tokens = 0
            cache_creation_input_tokens = 0
            total_cost = 0.0
            input_cost = 0.0
            output_cost = 0.0

            try:
                async for annotated in annotated_events():
                    usage_presence = usage_presence.merged(
                        event_usage_presence(annotated.event)
                    )
                    usage_estimator.observe(annotated.event)
                    outcome_state.observe(annotated.event)
                    if annotated.model:
                        last_model_seen = annotated.model
                    # Anthropic SSE reports usage cumulatively across
                    # message_start + message_delta — take the max snapshot
                    # rather than summing, otherwise input tokens
                    # double-count.
                    input_tokens = max(input_tokens, annotated.input_tokens)
                    output_tokens = max(output_tokens, annotated.output_tokens)
                    cache_read_input_tokens = max(
                        cache_read_input_tokens,
                        annotated.cache_read_input_tokens,
                    )
                    cache_creation_input_tokens = max(
                        cache_creation_input_tokens,
                        annotated.cache_creation_input_tokens,
                    )
                    total_cost = max(total_cost, annotated.total_cost)
                    input_cost = max(input_cost, annotated.input_cost)
                    output_cost = max(output_cost, annotated.output_cost)
                    yield annotated.sse_bytes
                outcome_state.closed = True
                if not outcome_state.ended():
                    self._record_break(model_obj)

                if (
                    input_tokens > 0
                    or output_tokens > 0
                    or cache_read_input_tokens > 0
                    or cache_creation_input_tokens > 0
                    or total_cost > 0
                ):
                    async with create_session() as new_session:
                        fresh_key = await new_session.get(key.__class__, key.hashed_key)
                        if fresh_key:
                            try:
                                rebuilt_usage: dict = {
                                    "input_tokens": input_tokens,
                                    "output_tokens": output_tokens,
                                    "cache_read_input_tokens": (
                                        cache_read_input_tokens
                                    ),
                                    "cache_creation_input_tokens": (
                                        cache_creation_input_tokens
                                    ),
                                }
                                messages_dispatch.embed_usd_costs(
                                    rebuilt_usage,
                                    total_cost,
                                    input_cost,
                                    output_cost,
                                )
                                combined_data: dict = {
                                    "model": last_model_seen or "unknown",
                                    "usage": rebuilt_usage,
                                }
                                cost_data = await adjust_payment_for_tokens(
                                    fresh_key,
                                    combined_data,
                                    new_session,
                                    max_cost_for_model,
                                    model_obj,
                                    self.provider_fee,
                                    reservation_snapshot,
                                    terminal_outcome=terminal_outcome,
                                    usage_presence=usage_presence,
                                )
                                self.inject_cost_metadata(
                                    combined_data, cost_data, fresh_key
                                )
                                usage_finalized = True
                                yield (
                                    f"event: cost\ndata: "
                                    f"{json.dumps({'cost': cost_data})}\n\n"
                                ).encode()
                            except Exception as e:
                                mark_terminal_outcome_unknown(
                                    terminal_outcome,
                                    "LiteLLM Messages stream settlement failed",
                                )
                                logger.critical(
                                    "Error during LiteLLM Messages usage finalization — CRITICAL",
                                    extra={
                                        "key_hash": key.hashed_key[:8] + "...",
                                        "error": str(e),
                                    },
                                    exc_info=True,
                                )
                                usage_finalized = (
                                    await self._release_failed_streaming_reservation(
                                        fresh_key,
                                        new_session,
                                        reservation_snapshot,
                                    )
                                )
                                raise

                if not usage_finalized:
                    cost_event = await finalize_without_usage(charge_prompt=False)
                    if cost_event is not None:
                        yield cost_event

            except Exception:
                if not usage_finalized:
                    await finalize_without_usage(charge_prompt=False)
                raise
            finally:
                await stream_finalizer.run()

        return ClosingStreamingResponse(
            stream_with_cost(),
            finalizer=stream_finalizer,
            ended=outcome_state.ended,
            cut_event=messages_dispatch.ANSWER_CUT_EVENT,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    async def _stream_x_cashu_litellm_messages(
        self,
        iterator: AsyncIterator[Any],
        amount: int,
        unit: str,
        max_cost_for_model: int,
        requested_model: str | None,
        mint: str | None,
        request_id: str | None,
        model_obj: Model | None = None,
        _refund: _XCashuRefund | None = None,
        request_body: bytes | None = None,
    ) -> StreamingResponse | Response:
        """Buffer a litellm stream end-to-end, compute cost, then replay.

        Note this is **not** true streaming — the full event sequence is
        accumulated into memory before a single byte is sent to the
        client. The constraint is the ``X-Cashu`` refund token, which must
        be set as a response *header* and therefore has to be known before
        the response begins. The bearer-key path
        (:meth:`_stream_litellm_messages`) avoids this by emitting cost as
        a trailing ``event: cost`` SSE message; switching x-cashu to the
        same trailing-event contract would let this path stream live, at
        the cost of a wire-format change for clients that read ``X-Cashu``
        from headers today.
        """
        _refund = _refund or _XCashuRefund(self)
        messages_body = json.loads(request_body) if request_body else {}
        estimation_body = {
            key: value
            for key, value in messages_body.items()
            if key in messages_dispatch.ALLOWED_MESSAGES_REQUEST_FIELDS
        }
        usage_estimator = MissingUsageEstimator(
            json.dumps(estimation_body).encode(),
            model_obj,
            count_native_tool_output=True,
        )
        buffered: list[messages_dispatch.AnnotatedEvent] = []
        last_model_seen: str | None = None
        input_tokens = 0
        output_tokens = 0
        cache_read_input_tokens = 0
        cache_creation_input_tokens = 0
        usage_presence = UsageFieldPresence()
        total_cost = 0.0
        input_cost = 0.0
        output_cost = 0.0
        terminal_outcome = terminal_outcome_context(request_id, model_obj)

        try:
            annotated_events = messages_dispatch.stream_annotated_events(
                iterator, requested_model
            )
            async for annotated in annotated_events:
                usage_estimator.observe(annotated.event)
                usage_presence = usage_presence.merged(
                    event_usage_presence(annotated.event)
                )
                if annotated.model:
                    last_model_seen = annotated.model
                # See _stream_litellm_messages for why this is max() not +=.
                input_tokens = max(input_tokens, annotated.input_tokens)
                output_tokens = max(output_tokens, annotated.output_tokens)
                cache_read_input_tokens = max(
                    cache_read_input_tokens, annotated.cache_read_input_tokens
                )
                cache_creation_input_tokens = max(
                    cache_creation_input_tokens,
                    annotated.cache_creation_input_tokens,
                )
                total_cost = max(total_cost, annotated.total_cost)
                input_cost = max(input_cost, annotated.input_cost)
                output_cost = max(output_cost, annotated.output_cost)
                buffered.append(annotated)
        except Exception as exc:
            # Buffering lets us return an HTTP error before sending headers.
            if messages_dispatch.is_provider_exception(exc):
                raise messages_dispatch.upstream_error_from_exception(
                    exc,
                    log_message="Upstream stream failed mid-flight",
                    log_extra={
                        "model": last_model_seen or requested_model or "unknown",
                        "provider": self.provider_type or self.base_url,
                        "request_id": request_id,
                    },
                ) from exc
            raise

        response_headers: dict[str, str] = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        }
        refund_amount_sent = 0
        # A refund whose send raised may still have reached the client.
        refund_attempted = 0
        settlement_failed = False

        usage: dict | None
        if (
            input_tokens > 0
            or output_tokens > 0
            or cache_read_input_tokens > 0
            or cache_creation_input_tokens > 0
            or total_cost > 0
        ):
            usage = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": cache_read_input_tokens,
                "cache_creation_input_tokens": cache_creation_input_tokens,
            }
            messages_dispatch.embed_usd_costs(
                usage, total_cost, input_cost, output_cost
            )
        else:
            # Like the other x-cashu paths: estimate from the request and the
            # generated text, and refund it all when nothing was generated.
            usage = usage_estimator.estimated_usage(last_model_seen)
            logger.warning(
                "x-cashu /v1/messages stream finished with no usage data, "
                "settling from a local estimate",
                extra={
                    "model": last_model_seen or "unknown",
                    "provider": self.provider_type or self.base_url,
                    "amount": amount,
                    "unit": unit,
                    "estimated_usage": usage,
                },
            )

        cost_data: CostData | MaxCostData | None = None
        response_data: dict = {"model": last_model_seen or "unknown", "usage": usage}
        try:
            cost_data = await self.get_x_cashu_cost(
                response_data,
                max_cost_for_model,
                model_obj,
                usage_presence,
            )
            if cost_data:
                refund_amount = messages_dispatch.compute_refund(
                    amount, unit, cost_data.total_msats
                )
                if refund_amount > 0:
                    refund_attempted = refund_amount
                    refund_token = await _refund.send(
                        refund_amount,
                        unit,
                        mint,
                        request_id=request_id,
                    )
                    response_headers["X-Cashu"] = refund_token
                    refund_amount_sent = refund_amount
                    logger.info(
                        "Refund processed for streaming /v1/messages via litellm",
                        extra={
                            "refund_amount": refund_amount,
                            "unit": unit,
                            "model": last_model_seen,
                        },
                    )
        except asyncio.CancelledError:
            mark_terminal_outcome_unknown(
                terminal_outcome,
                "X-Cashu LiteLLM stream settlement cancelled",
                revenue_msats=cashu_retained_msats(amount, unit, refund_attempted),
            )
            raise
        except Exception as exc:
            settlement_failed = True
            mark_terminal_outcome_unknown(
                terminal_outcome,
                "X-Cashu LiteLLM stream settlement failed",
                revenue_msats=_retained_after_failed_settlement(
                    amount, unit, max_cost_for_model, refund_attempted
                ),
            )
            logger.error(
                "Error calculating cost for streaming /v1/messages",
                extra={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "amount": amount,
                    "unit": unit,
                },
            )
            return await _refund.serve_body(
                b"".join(annotated.sse_bytes for annotated in buffered),
                200,
                response_headers,
                amount,
                unit,
                max_cost_for_model,
                mint,
                request_id,
                media_type="text/event-stream",
            )

        if not settlement_failed:
            record_x_cashu_terminal_outcome(
                replace(terminal_outcome, **usage_presence.sources_dict()),
                cost_data,
                amount=amount,
                unit=unit,
                refund_amount=refund_amount_sent,
            )

        if cost_data:
            _inject_cost_response_headers(response_headers, cost_data)
            for index, annotated in enumerate(buffered):
                event = annotated.event
                changed = False
                message = event.get("message")
                if isinstance(message, dict) and isinstance(message.get("usage"), dict):
                    _inject_cost_into_usage(message, cost_data)
                    changed = True
                if isinstance(event.get("usage"), dict):
                    _inject_cost_into_usage(event, cost_data)
                    changed = True
                if changed:
                    event_type = str(event.get("type") or "")
                    prefix = f"event: {event_type}\n" if event_type else ""
                    buffered[index] = annotated._replace(
                        sse_bytes=(f"{prefix}data: {json.dumps(event)}\n\n".encode())
                    )

        async def replay() -> AsyncGenerator[bytes, None]:
            for annotated in buffered:
                yield annotated.sse_bytes

        return ClosingStreamingResponse(
            replay(),
            media_type="text/event-stream",
            headers=response_headers,
        )

    async def forward_request(
        self,
        request: Request,
        path: str,
        headers: dict,
        request_body: bytes | None,
        key: ApiKey,
        max_cost_for_model: int,
        session: AsyncSession,
        model_obj: Model,
        reservation_snapshot: ReservationSnapshot | None = None,
    ) -> Response | StreamingResponse:
        """Forward authenticated request to upstream service with cost tracking.

        Args:
            request: Original FastAPI request
            path: Request path
            headers: Prepared headers for upstream
            request_body: Request body bytes, if any
            key: API key for authenticated user
            max_cost_for_model: Maximum cost deducted upfront
            session: Database session for balance updates

        Returns:
            Response or StreamingResponse from upstream with cost tracking
        """
        completion_path = _openai_completion_path(path)
        # Classify on the client route: providers may remap it upstream.
        image_generation = is_image_generation_path(path)
        client_path = path
        path = self.normalize_request_path(path, model_obj)
        terminal_outcome = terminal_outcome_context(
            getattr(request.state, "request_id", None), model_obj
        )
        route = path.rstrip("/")

        if (
            route.endswith("messages/count_tokens")
            and not self.supports_anthropic_messages
        ):
            # Counted locally for free: release the reservation, or it stays
            # locked until the stale-reservation sweep.
            result = count_tokens_locally(request_body, model_obj)
            await revert_pay_for_request(
                key, session, max_cost_for_model, reservation_snapshot
            )
            return result

        if (
            route.endswith("messages")
            and not route.endswith("count_tokens")
            and not self.supports_anthropic_messages
        ):
            return await self._forward_messages_via_litellm(
                request_body=request_body,
                key=key,
                session=session,
                max_cost_for_model=max_cost_for_model,
                model_obj=model_obj,
                reservation_snapshot=reservation_snapshot,
                terminal_outcome=terminal_outcome,
            )

        original_model_id = (
            (model_obj.forwarded_model_id or model_obj.id) if model_obj else None
        )

        transformed_body = self.prepare_request_body(
            request_body,
            model_obj,
            include_stream_usage=completion_path is not None,
        )
        if image_generation:
            path, transformed_body = self.adapt_image_request(
                path, transformed_body, model_obj
            )
        url = self.build_request_url(path, model_obj)

        logger.debug(
            "Forwarding request to upstream",
            extra={
                "url": url,
                "method": request.method,
                "path": path,
                "model": original_model_id or "unknown",
                "provider": self.provider_type,
                "key_hash": key.hashed_key[:8] + "...",
            },
        )

        response: httpx.Response | None = None
        response_handoff = ResponseHandoff()

        try:
            client = acquire_upstream_http_client(url)
            if transformed_body is not None:
                response = await client.send(
                    client.build_request(
                        request.method,
                        url,
                        headers=headers,
                        content=transformed_body,
                        params=self.prepare_params(path, request.query_params),
                    ),
                    stream=True,
                )
            else:
                response = await client.send(
                    client.build_request(
                        request.method,
                        url,
                        headers=headers,
                        content=request.stream(),
                        params=self.prepare_params(path, request.query_params),
                    ),
                    stream=True,
                )
            response_handoff.acquire(response)

            if response.status_code != 200:
                if response.status_code >= 500:
                    try:
                        body_bytes = await response.aread()
                    except Exception:
                        body_bytes = b""
                    # Redact provider account identifiers before the body text
                    # reaches logs or the raised error.
                    body_preview = redact_org_ids(
                        body_bytes.decode("utf-8", errors="ignore").strip()[:500]
                    )
                    rate_limit = classify_rate_limit(
                        response.status_code,
                        body_preview,
                        dict(response.headers),
                    )
                    logger.error(
                        "Upstream %s returned %s for model=%s path=%s: %s",
                        self.provider_type,
                        response.status_code,
                        original_model_id or "unknown",
                        path,
                        body_preview or "<empty>",
                        extra={
                            "provider": self.provider_type,
                            "model": original_model_id or "unknown",
                            "status_code": response.status_code,
                            "error_code": rate_limit.code if rate_limit else None,
                            "reason_phrase": response.reason_phrase,
                            "path": path,
                            "body_preview": body_preview,
                        },
                    )
                    await response_handoff.close()
                    raise UpstreamError(
                        f"Upstream {self.provider_type} returned {response.status_code} "
                        f"for model {original_model_id or 'unknown'}: "
                        f"{body_preview[:200] or '<empty>'}",
                        status_code=response.status_code,
                        code=rate_limit.code if rate_limit else None,
                        details=rate_limit.as_details() if rate_limit else None,
                        from_upstream_response=True,
                        upstream_body=body_preview,
                    )

                try:
                    mapped_error = await self.forward_upstream_error_response(
                        request, path, response, model_id=original_model_id
                    )
                finally:
                    await response_handoff.close()
                return mapped_error

            if (
                completion_path is not None
                or route.endswith("embeddings")
                or route.endswith("messages")
                or route.endswith("messages/count_tokens")
                or route.endswith("systemone")
                or route.endswith("decisions")
            ):
                if route.endswith("messages"):
                    client_wants_streaming = False
                    if request_body:
                        try:
                            request_data = json.loads(request_body)
                            client_wants_streaming = request_data.get("stream", False)
                        except json.JSONDecodeError:
                            pass

                    content_type = response.headers.get("content-type", "")
                    upstream_is_streaming = "text/event-stream" in content_type
                    is_streaming = client_wants_streaming and upstream_is_streaming

                    if is_streaming and response.status_code == 200:
                        result = await self.handle_streaming_messages_completion(
                            response,
                            key,
                            max_cost_for_model,
                            requested_model=original_model_id,
                            model_obj=model_obj,
                            reservation_snapshot=reservation_snapshot,
                            request_body=request_body,
                            terminal_outcome=terminal_outcome,
                        )
                        response_handoff.handoff()
                        return result

                    if response.status_code == 200:
                        try:
                            return await self.handle_non_streaming_messages_completion(
                                response,
                                key,
                                session,
                                max_cost_for_model,
                                requested_model=original_model_id,
                                model_obj=model_obj,
                                reservation_snapshot=reservation_snapshot,
                                request_body=request_body,
                                terminal_outcome=terminal_outcome,
                            )
                        finally:
                            await response_handoff.close()

                if route.endswith("messages/count_tokens"):
                    if response.status_code == 200:
                        try:
                            content = await response.aread()
                        finally:
                            await response_handoff.close()
                        await revert_pay_for_request(
                            key, session, max_cost_for_model, reservation_snapshot
                        )
                        return Response(
                            content=content,
                            status_code=200,
                            media_type="application/json",
                        )

                if completion_path is not None:
                    client_wants_streaming = False
                    if request_body:
                        try:
                            request_data = json.loads(request_body)
                            client_wants_streaming = request_data.get("stream", False)
                            logger.debug(
                                "Chat completion request analysis",
                                extra={
                                    "client_wants_streaming": client_wants_streaming,
                                    "model": request_data.get("model", "unknown"),
                                    "key_hash": key.hashed_key[:8] + "...",
                                },
                            )
                        except json.JSONDecodeError:
                            logger.warning(
                                "Failed to parse request body JSON for streaming detection"
                            )

                    content_type = response.headers.get("content-type", "")
                    upstream_is_streaming = "text/event-stream" in content_type
                    is_streaming = client_wants_streaming and upstream_is_streaming

                    logger.debug(
                        "Response type analysis",
                        extra={
                            "is_streaming": is_streaming,
                            "client_wants_streaming": client_wants_streaming,
                            "upstream_is_streaming": upstream_is_streaming,
                            "content_type": content_type,
                            "key_hash": key.hashed_key[:8] + "...",
                        },
                    )

                    if is_streaming and response.status_code == 200:
                        result = await self.handle_streaming_chat_completion(
                            response,
                            key,
                            max_cost_for_model,
                            requested_model=original_model_id,
                            model_obj=model_obj,
                            reservation_snapshot=reservation_snapshot,
                            request_body=request_body,
                            legacy_completion=completion_path == "completions",
                            terminal_outcome=terminal_outcome,
                        )
                        response_handoff.handoff()
                        return result

                # Handle both non-streaming chat completions and embeddings
                if response.status_code == 200:
                    try:
                        return await self.handle_non_streaming_chat_completion(
                            response,
                            key,
                            session,
                            max_cost_for_model,
                            requested_model=original_model_id,
                            model_obj=model_obj,
                            reservation_snapshot=reservation_snapshot,
                            request_body=request_body,
                            legacy_completion=completion_path == "completions",
                            terminal_outcome=terminal_outcome,
                        )
                    finally:
                        await response_handoff.close()

            if reservation_snapshot is None:
                reservation_snapshot = await get_reservation_snapshot(key, session)

            if image_generation and response.status_code == 200:
                try:
                    return await self.handle_image_generation(
                        response,
                        key,
                        session,
                        max_cost_for_model,
                        model_obj,
                        reservation_snapshot=reservation_snapshot,
                        request_body=request_body,
                        path=client_path,
                        terminal_outcome=terminal_outcome,
                    )
                finally:
                    await response_handoff.close()

            logger.debug(
                "Streaming non-chat response",
                extra={
                    "path": path,
                    "status_code": response.status_code,
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )

            result = await self._generic_streaming_response(
                response,
                key.hashed_key,
                max_cost_for_model,
                path,
                model_obj,
                self.provider_fee,
                reservation_snapshot,
                terminal_outcome=terminal_outcome,
            )
            response_handoff.handoff()
            return result

        except UpstreamError:
            await response_handoff.close()
            raise

        except httpx.RequestError as exc:
            await response_handoff.close()
            error_type = type(exc).__name__
            error_details = str(exc)

            logger.error(
                "HTTP request error to upstream",
                extra={
                    "error_type": error_type,
                    "error_details": error_details,
                    "method": request.method,
                    "url": url,
                    "path": path,
                    "query_params": dict(request.query_params),
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )

            # Don't revert here — proxy.py owns payment revert to avoid double-revert
            if isinstance(exc, httpx.PoolTimeout):
                error_message = "Upstream connection pool is busy"
                status_code = 503
            elif isinstance(exc, httpx.ConnectError):
                error_message = "Unable to connect to upstream service"
                status_code = 502
            elif isinstance(exc, httpx.TimeoutException):
                error_message = "Upstream service request timed out"
                status_code = 502
            elif isinstance(exc, httpx.NetworkError):
                error_message = "Network error while connecting to upstream service"
                status_code = 502
            else:
                error_message = f"Error connecting to upstream service: {error_type}"
                status_code = 502

            raise UpstreamError(error_message, status_code=status_code)

        except Exception as exc:
            await response_handoff.close()
            tb = traceback.format_exc()

            logger.error(
                "Unexpected error in upstream forwarding",
                extra={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "method": request.method,
                    "url": url,
                    "path": path,
                    "query_params": dict(request.query_params),
                    "key_hash": key.hashed_key[:8] + "...",
                    "traceback": tb,
                },
            )

            # Don't revert here — proxy.py owns payment revert to avoid double-revert
            raise UpstreamError(
                "An unexpected server error occurred",
                status_code=500,
                scope=ERROR_SCOPE_NODE,
            )

        except BaseException:
            await response_handoff.close(suppress_errors=True)
            raise

    supports_ehbp: bool = False

    def get_confidential_inference_profile(
        self,
    ) -> "ConfidentialInferenceProfile | None":
        """Return provider policy for encrypted/confidential inference forwarding."""
        return None

    def get_ehbp_forwarding_target(
        self, path: str, model_obj: Model
    ) -> "EHBPForwardingTarget":
        """Return the EHBP forwarding target for this provider.

        Providers must explicitly opt in by setting ``supports_ehbp = True``
        and overriding this method. Most upstreams do not accept EHBP-encrypted
        request bodies, so the base provider intentionally does not provide a
        default endpoint.
        """
        raise NotImplementedError(
            f"Provider {self.provider_type} does not support EHBP forwarding"
        )

    async def forward_responses_request(
        self,
        request: Request,
        path: str,
        headers: dict,
        request_body: bytes | None,
        key: ApiKey,
        max_cost_for_model: int,
        session: AsyncSession,
        model_obj: Model,
        reservation_snapshot: ReservationSnapshot | None = None,
    ) -> Response | StreamingResponse:
        """Forward authenticated Responses API request to upstream service with cost tracking.

        Args:
            request: Original FastAPI request
            path: Request path
            headers: Prepared headers for upstream
            request_body: Request body bytes, if any
            key: API key for authenticated user
            max_cost_for_model: Maximum cost deducted upfront
            session: Database session for balance updates
            model_obj: Model object for the request

        Returns:
            Response or StreamingResponse from upstream with cost tracking
        """
        # Classify on the client route: providers may remap it upstream.
        is_responses = path.removeprefix("v1/").startswith("responses")
        path = self.normalize_request_path(path, model_obj)
        terminal_outcome = terminal_outcome_context(
            getattr(request.state, "request_id", None), model_obj
        )
        url = self.build_request_url(path, model_obj)

        original_model_id = (
            (model_obj.forwarded_model_id or model_obj.id) if model_obj else None
        )

        transformed_body = self.prepare_responses_request_body(request_body, model_obj)

        logger.debug(
            "Forwarding Responses API request to upstream",
            extra={
                "url": url,
                "method": request.method,
                "path": path,
                "model": original_model_id or "unknown",
                "provider": self.provider_type,
                "key_hash": key.hashed_key[:8] + "...",
            },
        )

        response: httpx.Response | None = None
        response_handoff = ResponseHandoff()

        try:
            client = acquire_upstream_http_client(url)
            if transformed_body is not None:
                response = await client.send(
                    client.build_request(
                        request.method,
                        url,
                        headers=headers,
                        content=transformed_body,
                        params=self.prepare_params(path, request.query_params),
                    ),
                    stream=True,
                )
            else:
                response = await client.send(
                    client.build_request(
                        request.method,
                        url,
                        headers=headers,
                        content=request.stream(),
                        params=self.prepare_params(path, request.query_params),
                    ),
                    stream=True,
                )
            response_handoff.acquire(response)

            if response.status_code != 200:
                if response.status_code >= 500:
                    try:
                        body_bytes = await response.aread()
                    except Exception:
                        body_bytes = b""
                    # Redact provider account identifiers before the body text
                    # reaches logs or the raised error.
                    body_preview = redact_org_ids(
                        body_bytes.decode("utf-8", errors="ignore").strip()[:500]
                    )
                    rate_limit = classify_rate_limit(
                        response.status_code,
                        body_preview,
                        dict(response.headers),
                    )
                    logger.error(
                        "Upstream %s returned %s for model=%s path=%s: %s",
                        self.provider_type,
                        response.status_code,
                        original_model_id or "unknown",
                        path,
                        body_preview or "<empty>",
                        extra={
                            "provider": self.provider_type,
                            "model": original_model_id or "unknown",
                            "status_code": response.status_code,
                            "error_code": rate_limit.code if rate_limit else None,
                            "path": path,
                            "body_preview": body_preview,
                        },
                    )
                    await response_handoff.close()
                    raise UpstreamError(
                        f"Upstream {self.provider_type} returned {response.status_code} "
                        f"for model {original_model_id or 'unknown'}: "
                        f"{body_preview[:200] or '<empty>'}",
                        status_code=response.status_code,
                        code=rate_limit.code if rate_limit else None,
                        details=rate_limit.as_details() if rate_limit else None,
                        from_upstream_response=True,
                        upstream_body=body_preview,
                    )

                try:
                    mapped_error = await self.forward_upstream_error_response(
                        request, path, response, model_id=original_model_id
                    )
                finally:
                    await response_handoff.close()
                return mapped_error

            if is_responses:
                content_type = response.headers.get("content-type", "")
                is_streaming = "text/event-stream" in content_type

                logger.debug(
                    "Responses API response type analysis",
                    extra={
                        "is_streaming": is_streaming,
                        "content_type": content_type,
                        "key_hash": key.hashed_key[:8] + "...",
                    },
                )

                if is_streaming and response.status_code == 200:
                    result = await self.handle_streaming_responses_completion(
                        response,
                        key,
                        max_cost_for_model,
                        requested_model=original_model_id,
                        model_obj=model_obj,
                        reservation_snapshot=reservation_snapshot,
                        request_body=transformed_body,
                        terminal_outcome=terminal_outcome,
                    )
                    response_handoff.handoff()
                    return result

                if response.status_code == 200:
                    try:
                        return await self.handle_non_streaming_responses_completion(
                            response,
                            key,
                            session,
                            max_cost_for_model,
                            requested_model=original_model_id,
                            model_obj=model_obj,
                            reservation_snapshot=reservation_snapshot,
                            request_body=transformed_body,
                            terminal_outcome=terminal_outcome,
                        )
                    finally:
                        await response_handoff.close()

            if reservation_snapshot is None:
                reservation_snapshot = await get_reservation_snapshot(key, session)

            logger.debug(
                "Streaming non-Responses API response",
                extra={
                    "path": path,
                    "status_code": response.status_code,
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )

            result = await self._generic_streaming_response(
                response,
                key.hashed_key,
                max_cost_for_model,
                path,
                model_obj,
                self.provider_fee,
                reservation_snapshot,
                terminal_outcome=terminal_outcome,
            )
            response_handoff.handoff()
            return result

        except UpstreamError:
            await response_handoff.close()
            raise

        except httpx.RequestError as exc:
            await response_handoff.close()
            error_type = type(exc).__name__
            error_details = str(exc)

            logger.error(
                "HTTP request error to upstream Responses API",
                extra={
                    "error_type": error_type,
                    "error_details": error_details,
                    "method": request.method,
                    "url": url,
                    "path": path,
                    "query_params": dict(request.query_params),
                    "key_hash": key.hashed_key[:8] + "...",
                },
            )

            # Don't revert here — proxy.py owns payment revert to avoid double-revert
            if isinstance(exc, httpx.PoolTimeout):
                error_message = "Upstream connection pool is busy"
                status_code = 503
            elif isinstance(exc, httpx.ConnectError):
                error_message = "Unable to connect to upstream service"
                status_code = 502
            elif isinstance(exc, httpx.TimeoutException):
                error_message = "Upstream service request timed out"
                status_code = 502
            elif isinstance(exc, httpx.NetworkError):
                error_message = "Network error while connecting to upstream service"
                status_code = 502
            else:
                error_message = f"Error connecting to upstream service: {error_type}"
                status_code = 502

            raise UpstreamError(error_message, status_code=status_code)

        except Exception as exc:
            await response_handoff.close()
            tb = traceback.format_exc()

            logger.error(
                "Unexpected error in upstream Responses API forwarding",
                extra={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "method": request.method,
                    "url": url,
                    "path": path,
                    "query_params": dict(request.query_params),
                    "key_hash": key.hashed_key[:8] + "...",
                    "traceback": tb,
                },
            )

            # Don't revert here — proxy.py owns payment revert to avoid double-revert
            raise UpstreamError(
                "An unexpected server error occurred",
                status_code=500,
                scope=ERROR_SCOPE_NODE,
            )

        except BaseException:
            await response_handoff.close(suppress_errors=True)
            raise

    async def forward_get_request(
        self,
        request: Request,
        path: str,
        headers: dict,
    ) -> Response | StreamingResponse:
        """Forward unauthenticated GET request to upstream service.

        Args:
            request: Original FastAPI request
            path: Request path
            headers: Prepared headers for upstream

        Returns:
            StreamingResponse from upstream
        """
        path = self.normalize_request_path(path)
        url = self.build_request_url(path)

        logger.debug(
            "Forwarding GET request to upstream",
            extra={
                "url": url,
                "method": request.method,
                "path": path,
                "provider": self.provider_type,
            },
        )

        response: httpx.Response | None = None
        try:
            client = acquire_upstream_http_client(url)
            response = await client.send(
                client.build_request(
                    request.method,
                    url,
                    headers=headers,
                    content=request.stream(),
                    params=self.prepare_params(path, request.query_params),
                ),
            )

            logger.debug(
                "GET request forwarded",
                extra={
                    "path": path,
                    "status_code": response.status_code,
                    "provider": self.provider_type,
                },
            )
            if response.status_code != 200:
                return await self.forward_upstream_error_response(
                    request, path, response
                )

            response_headers = _decoded_response_headers(response.headers)
            response_headers.pop("content-encoding", None)
            response_headers.pop("content-length", None)
            return Response(
                content=response.content,
                status_code=response.status_code,
                headers=response_headers,
            )
        except UpstreamError:
            raise
        except httpx.PoolTimeout:
            logger.warning(
                "Upstream connection pool exhausted on GET",
                extra={"path": path, "url": url, "provider": self.provider_type},
            )
            return create_error_response(
                "service_unavailable",
                "Upstream connection pool is busy",
                503,
                request=request,
            )
        except httpx.RequestError as exc:
            logger.warning(
                "Upstream request error on GET",
                extra={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "path": path,
                    "url": url,
                    "provider": self.provider_type,
                },
            )
            return create_error_response(
                "upstream_error",
                "Unable to reach upstream service",
                502,
                request=request,
            )
        except Exception as exc:
            logger.error(
                "Error forwarding GET request",
                extra={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "method": request.method,
                    "url": url,
                    "path": path,
                    "query_params": dict(request.query_params),
                    "traceback": traceback.format_exc(),
                },
            )
            return create_error_response(
                "internal_error",
                "An unexpected server error occurred",
                500,
                request=request,
            )
        finally:
            await aclose_if_needed(response)

    async def get_x_cashu_cost(
        self,
        response_data: dict,
        max_cost_for_model: int,
        model_obj: Model | None,
        usage_presence: UsageFieldPresence | None = None,
    ) -> MaxCostData | CostData | None:
        """Calculate cost for X-Cashu payment based on response data.

        Args:
            response_data: Response data containing model and usage information
            max_cost_for_model: Maximum cost for the model
            model_obj: The model that actually served the request; billed
                directly instead of re-deriving pricing from the upstream's
                echoed model string

        Returns:
            Cost data object (MaxCostData or CostData) or None if calculation fails
        """
        model = response_data.get("model", None)
        logger.debug(
            "Calculating cost for response",
            extra={"model": model, "has_usage": "usage" in response_data},
        )

        match await calculate_cost(
            response_data,
            max_cost_for_model,
            model_obj,
            self.provider_fee,
            usage_presence,
        ):
            case MaxCostData() as cost:
                logger.debug(
                    "Using max cost pricing",
                    extra={"model": model, "max_cost_msats": cost.total_msats},
                )
                return cost
            case CostData() as cost:
                logger.debug(
                    "Using token-based pricing",
                    extra={
                        "model": model,
                        "total_cost_msats": cost.total_msats,
                        "input_msats": cost.input_msats,
                        "output_msats": cost.output_msats,
                    },
                )
                return cost
            case CostDataError() as error:
                # Content was already served, so refund instead of raising.
                logger.error(
                    "Cost calculation error, refunding the prepayment",
                    extra={
                        "model": model,
                        "error_message": error.message,
                        "error_code": error.code,
                    },
                )
                return unpriced_cost(response_data, usage_presence)
        return None

    async def send_refund(
        self,
        amount: int,
        unit: str,
        mint: str | None = None,
        request_id: str | None = None,
    ) -> str:
        """Create and send a refund token to the user.

        Args:
            amount: Refund amount
            unit: Unit of the refund (sat or msat)
            mint: Optional mint URL for the refund token
            request_id: Optional HTTP request ID for tracking

        Returns:
            Refund token string
        """
        logger.debug(
            "Creating refund token",
            extra={"amount": amount, "unit": unit, "mint": mint},
        )

        try:
            # Token creation may swap proofs, so it is unsafe to retry.
            refund_token = await send_token(amount, unit=unit, mint_url=mint)
        except Exception as error:
            logger.error(
                "Failed to create refund token",
                extra={
                    "request_id": request_id,
                    "error": str(error),
                    "error_type": type(error).__name__,
                    "amount": amount,
                    "unit": unit,
                    "mint": mint,
                },
            )
            error_type = (
                _XCashuRefundNotCreated
                if isinstance(error, NoSpendableMint)
                else HTTPException
            )
            raise error_type(
                status_code=401,
                detail={
                    "error": {
                        "message": f"failed to create refund: {error}",
                        "type": "invalid_request_error",
                        "code": "send_token_failed",
                    }
                },
            ) from error

        logger.info(
            "Refund token created successfully",
            extra={
                "amount": amount,
                "unit": unit,
                "mint": mint,
                "token_preview": refund_token[:20] + "..."
                if len(refund_token) > 20
                else refund_token,
            },
        )
        try:
            await store_cashu_transaction(
                token=refund_token,
                amount=amount,
                unit=unit,
                mint_url=token_mint_url(refund_token, mint),
                typ="out",
                request_id=request_id,
            )
        except Exception as error:
            logger.error(
                "Failed to store X-Cashu refund transaction",
                extra={"request_id": request_id, "amount": amount, "unit": unit},
            )
            raise _XCashuRefundError(refund_token) from error
        return refund_token

    async def handle_x_cashu_streaming_response(
        self,
        content_str: str,
        response: httpx.Response,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        mint: str | None = None,
        request_id: str | None = None,
        model_obj: Model | None = None,
        request_body: bytes | None = None,
        terminal_outcome: TerminalOutcomeContext | None = None,
        _refund: _XCashuRefund | None = None,
    ) -> StreamingResponse:
        """Handle streaming response for X-Cashu payment, calculating refund if needed.

        Args:
            content_str: Response content as string
            response: Original httpx response
            amount: Payment amount received
            unit: Payment unit (sat or msat)
            max_cost_for_model: Maximum cost for the model

        Returns:
            StreamingResponse with refund token in header if applicable
        """
        _refund = _refund or _XCashuRefund(self)
        logger.debug(
            "Processing streaming response",
            extra={
                "amount": amount,
                "unit": unit,
                "content_lines": len(content_str.strip().split("\n")),
            },
        )

        response_headers = _decoded_response_headers(response.headers)
        if "transfer-encoding" in response_headers:
            del response_headers["transfer-encoding"]
        if "content-encoding" in response_headers:
            del response_headers["content-encoding"]

        usage_data = None
        model = None
        cost_data: CostData | MaxCostData | None = None
        usage_estimator = MissingUsageEstimator(request_body, model_obj)
        refund_amount_sent = 0
        # A refund whose send raised may still have reached the client.
        refund_attempted = 0
        settlement_failed = False
        outcome_state = TerminalOutcomeState()

        events: list[tuple[list[str], dict | None]] = []
        for lines in _sse_event_lines(content_str):
            data_lines = [
                line[5:].removeprefix(" ").rstrip("\r\n")
                for line in lines
                if line.startswith("data:")
            ]
            data_json = None
            if data_lines:
                try:
                    payload = json.loads("\n".join(data_lines))
                except json.JSONDecodeError:
                    pass
                else:
                    if isinstance(payload, dict):
                        data_json = payload
            events.append((lines, data_json))
            if data_json is None:
                continue
            # Terminal tracking excludes upstream Routstr cost summaries.
            if not any(
                line.startswith("event:") and line[6:].strip() == "cost"
                for line in lines
            ):
                outcome_state.observe(data_json)
            # OpenAI format: usage and model at top level
            usage = data_json.get("usage")
            if "usage" in data_json and (usage is None or isinstance(usage, dict)):
                if isinstance(usage, dict):
                    usage_data = {**(usage_data or {}), **usage}
                model = data_json.get("model") or model
            elif "model" in data_json and not model:
                model = data_json["model"]
            # Anthropic format: model and input usage inside "message" key
            msg = data_json.get("message")
            if isinstance(msg, dict):
                if not model and msg.get("model"):
                    model = msg["model"]
                if (
                    isinstance(message_usage := msg.get("usage"), dict)
                    and message_usage
                ):
                    if not usage_data:
                        usage_data = message_usage
                    else:
                        # Merge: message_start has input_tokens, message_delta has output_tokens
                        merged = dict(usage_data)
                        for k, v in message_usage.items():
                            if (
                                isinstance(v, (int, float))
                                and not isinstance(v, bool)
                                and isinstance(merged.get(k, 0), (int, float))
                                and not isinstance(merged.get(k, 0), bool)
                            ):
                                merged[k] = merged.get(k, 0) + v
                            else:
                                merged[k] = v
                        usage_data = merged
            usage_estimator.observe(data_json)

        if not usage_data:
            usage_data = usage_estimator.estimated_usage(model)
            if usage_data:
                logger.warning(
                    "No usage in streaming response, billing from local token estimate",
                    extra={
                        "model": model,
                        "amount": amount,
                        "unit": unit,
                        "estimated_usage": usage_data,
                    },
                )

        logger.debug(
            "Calculating cost for streaming response",
            extra={
                "model": model,
                "usage_data": usage_data,
                "amount": amount,
                "unit": unit,
            },
        )

        response_data = _billing_response_with_service_tier(
            {
                "usage": usage_data,
                "model": model or "unknown",
                **usage_estimator.envelope_cost,
            },
            upstream=self,
            response=response,
            request_body=request_body,
            model_obj=model_obj,
            observed_dimensions=usage_estimator.observed_dimensions,
        )
        try:
            cost_data = await self.get_x_cashu_cost(
                response_data, max_cost_for_model, model_obj
            )
            if cost_data is not None and cost_data.total_msats == 0:
                self._log_full_refund(
                    route="chat.streaming",
                    model=model,
                    content_str=content_str,
                    amount=amount,
                    unit=unit,
                )
            if cost_data:
                if unit == "msat":
                    refund_amount = amount - cost_data.total_msats
                elif unit == "sat":
                    refund_amount = amount - (cost_data.total_msats + 999) // 1000
                else:
                    raise ValueError(f"Invalid unit: {unit}")

                if refund_amount > 0:
                    logger.debug(
                        "Processing refund for streaming response",
                        extra={
                            "original_amount": amount,
                            "cost_msats": cost_data.total_msats,
                            "refund_amount": refund_amount,
                            "unit": unit,
                            "model": model,
                        },
                    )

                    refund_attempted = refund_amount
                    refund_token = await _refund.send(
                        refund_amount,
                        unit,
                        mint,
                        request_id=request_id,
                    )
                    response_headers["X-Cashu"] = refund_token
                    refund_amount_sent = refund_amount

                    logger.info(
                        "Refund processed for streaming response",
                        extra={
                            "refund_amount": refund_amount,
                            "unit": unit,
                            "refund_token_preview": refund_token[:20] + "..."
                            if len(refund_token) > 20
                            else refund_token,
                        },
                    )
                else:
                    logger.debug(
                        "No refund needed for streaming response",
                        extra={
                            "amount": amount,
                            "cost_msats": cost_data.total_msats,
                            "model": model,
                        },
                    )

                # Inject cost breakdown headers so the SDK's
                # extractUsageFromResponseHeaders can populate
                # inputMsats/outputMsats/totalMsats for x-cashu requests.
                _inject_cost_response_headers(response_headers, cost_data)
        except asyncio.CancelledError:
            if terminal_outcome is not None:
                mark_terminal_outcome_unknown(
                    terminal_outcome,
                    "X-Cashu streaming settlement cancelled",
                    revenue_msats=cashu_retained_msats(amount, unit, refund_attempted),
                )
            raise
        except Exception as e:
            settlement_failed = True
            if terminal_outcome is not None:
                mark_terminal_outcome_unknown(
                    terminal_outcome,
                    "X-Cashu streaming settlement failed",
                    revenue_msats=_retained_after_failed_settlement(
                        amount, unit, max_cost_for_model, refund_attempted
                    ),
                )
            logger.error(
                "Error calculating cost for streaming response",
                extra={
                    "error": str(e),
                    "error_type": type(e).__name__,
                    "model": model,
                    "amount": amount,
                    "unit": unit,
                },
            )
            raise

        if not settlement_failed:
            if terminal_outcome is not None:
                record_x_cashu_terminal_outcome(
                    terminal_outcome,
                    cost_data,
                    amount=amount,
                    unit=unit,
                    refund_amount=refund_amount_sent,
                    usage=outcome_state.usage or usage_data,
                )

        provider_seen: str | None = None
        for lines, data_json in events:
            if data_json is None:
                continue
            provider_before = data_json.get("provider")
            provider_seen = self._stamp_streamed_provider(data_json, provider_seen)
            changed = data_json.get("provider") != provider_before
            if (
                cost_data
                and isinstance(usage := data_json.get("usage"), dict)
                and usage
            ):
                _inject_cost_into_usage(data_json, cost_data)
                changed = True
            if changed:
                replacement = "data: " + json.dumps(data_json)
                for i, line in enumerate(lines):
                    if line.startswith("data:"):
                        ending = line[len(line.rstrip("\r\n")) :]
                        lines[i] = replacement + ending
                        # Keep subsequent fields so adjacent CR and LF cannot fuse.
                        replacement = "data:"

        async def generate() -> AsyncGenerator[bytes, None]:
            for lines, _ in events:
                yield "".join(lines).encode("utf-8")

        return ClosingStreamingResponse(
            generate(),
            status_code=response.status_code,
            headers=response_headers,
            media_type="text/plain",
        )

    async def handle_x_cashu_non_streaming_response(
        self,
        content_str: str,
        response: httpx.Response,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        mint: str | None = None,
        request_id: str | None = None,
        model_obj: Model | None = None,
        request_body: bytes | None = None,
        terminal_outcome: TerminalOutcomeContext | None = None,
        _refund: _XCashuRefund | None = None,
    ) -> Response:
        """Handle non-streaming response for X-Cashu payment, calculating refund if needed.

        Args:
            content_str: Response content as string
            response: Original httpx response
            amount: Payment amount received
            unit: Payment unit (sat or msat)
            max_cost_for_model: Maximum cost for the model

        Returns:
            Response with refund token in header if applicable
        """
        _refund = _refund or _XCashuRefund(self)
        logger.debug(
            "Processing non-streaming response",
            extra={"amount": amount, "unit": unit, "content_length": len(content_str)},
        )
        refund_attempted = 0

        try:
            response_json = json.loads(content_str)
            self._apply_provider_field(response_json)
            _apply_estimated_usage(
                response_json, request_body, model_obj, amount, unit, "chat"
            )
            cost_data = await self.get_x_cashu_cost(
                _billing_response_with_service_tier(
                    response_json,
                    upstream=self,
                    response=response,
                    request_body=request_body,
                    model_obj=model_obj,
                ),
                max_cost_for_model,
                model_obj,
            )
            if cost_data is not None and cost_data.total_msats == 0:
                self._log_full_refund(
                    route="chat",
                    model=response_json.get("model"),
                    content_str=content_str,
                    amount=amount,
                    unit=unit,
                )

            if cost_data and "usage" in response_json:
                # Inject cost breakdown into both the response body (so the
                # SDK's body extractor picks up the msats breakdown) and the
                # response headers (so the SDK's header extractor works too).
                _inject_cost_into_usage(response_json, cost_data)

            if not cost_data:
                logger.error(
                    "Failed to calculate cost for response",
                    extra={
                        "amount": amount,
                        "unit": unit,
                        "response_model": response_json.get("model", "unknown"),
                    },
                )
                # Nothing billable was measured, so the payment is refunded.
                return await _refund.error_response(
                    ValueError("cost calculation failed"),
                    amount,
                    unit,
                    mint,
                    request_id,
                )

            response_headers = _decoded_response_headers(response.headers)
            _inject_cost_response_headers(response_headers, cost_data)

            if unit == "msat":
                refund_amount = amount - cost_data.total_msats
            elif unit == "sat":
                refund_amount = amount - (cost_data.total_msats + 999) // 1000
            else:
                raise ValueError(f"Invalid unit: {unit}")

            logger.debug(
                "Processing non-streaming response cost calculation",
                extra={
                    "original_amount": amount,
                    "cost_msats": cost_data.total_msats,
                    "refund_amount": refund_amount,
                    "unit": unit,
                    "model": response_json.get("model", "unknown"),
                },
            )

            if refund_amount > 0:
                try:
                    refund_attempted = refund_amount
                    refund_token = await _refund.send(
                        refund_amount,
                        unit,
                        mint,
                        request_id=request_id,
                    )
                except BaseException:
                    if terminal_outcome is not None:
                        mark_terminal_outcome_unknown(
                            terminal_outcome,
                            "X-Cashu refund commit ambiguous",
                            revenue_msats=cashu_retained_msats(
                                amount, unit, refund_amount
                            ),
                        )
                    raise
                response_headers["X-Cashu"] = refund_token

                logger.info(
                    "Refund processed for non-streaming response",
                    extra={
                        "refund_amount": refund_amount,
                        "unit": unit,
                        "refund_token_preview": refund_token[:20] + "..."
                        if len(refund_token) > 20
                        else refund_token,
                    },
                )

            if terminal_outcome is not None:
                record_x_cashu_terminal_outcome(
                    terminal_outcome,
                    cost_data,
                    amount=amount,
                    unit=unit,
                    refund_amount=max(0, refund_amount),
                )

            return Response(
                content=json.dumps(response_json),
                status_code=response.status_code,
                headers=response_headers,
                media_type="application/json",
            )
        except json.JSONDecodeError as e:
            logger.error(
                "Failed to parse JSON from upstream response",
                extra={
                    "error": str(e),
                    "content_preview": content_str[:200] + "..."
                    if len(content_str) > 200
                    else content_str,
                    "amount": amount,
                    "unit": unit,
                },
            )

            emergency_refund = amount
            refund_token = await _refund.send(
                emergency_refund, unit, mint, request_id=request_id
            )
            response.headers["X-Cashu"] = refund_token

            logger.warning(
                "Emergency refund issued due to JSON parse error",
                extra={
                    "original_amount": amount,
                    "refund_amount": emergency_refund,
                },
            )

            return Response(
                content=content_str,
                status_code=response.status_code,
                headers=_decoded_response_headers(response.headers),
                media_type="application/json",
            )
        except Exception:
            if terminal_outcome is not None:
                mark_terminal_outcome_unknown(
                    terminal_outcome,
                    "X-Cashu settlement failed",
                    revenue_msats=_retained_after_failed_settlement(
                        amount, unit, max_cost_for_model, refund_attempted
                    ),
                )
            raise

    async def handle_x_cashu_chat_completion(
        self,
        response: httpx.Response,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        mint: str | None = None,
        request_id: str | None = None,
        model_obj: Model | None = None,
        request_body: bytes | None = None,
        terminal_outcome: TerminalOutcomeContext | None = None,
        _refund: _XCashuRefund | None = None,
    ) -> StreamingResponse | Response:
        """Handle chat completion response for X-Cashu payment, detecting streaming vs non-streaming.

        Args:
            response: Response from upstream
            amount: Payment amount received
            unit: Payment unit (sat or msat)
            max_cost_for_model: Maximum cost for the model

        Returns:
            StreamingResponse or Response depending on response type
        """
        _refund = _refund or _XCashuRefund(self)
        logger.debug(
            "Handling chat completion response",
            extra={"amount": amount, "unit": unit, "status_code": response.status_code},
        )

        content: bytes | None = None
        try:
            content = await response.aread()
            content_str = (
                content.decode("utf-8") if isinstance(content, bytes) else content
            )
            is_streaming = _is_sse_body(
                response.headers.get("content-type"), content_str
            )

            logger.debug(
                "Chat completion response analysis",
                extra={
                    "is_streaming": is_streaming,
                    "content_length": len(content_str),
                    "amount": amount,
                    "unit": unit,
                },
            )

            if is_streaming:
                return await self.handle_x_cashu_streaming_response(
                    content_str,
                    response,
                    amount,
                    unit,
                    max_cost_for_model,
                    mint,
                    request_id=request_id,
                    model_obj=model_obj,
                    request_body=request_body,
                    terminal_outcome=terminal_outcome,
                    _refund=_refund,
                )
            else:
                return await self.handle_x_cashu_non_streaming_response(
                    content_str,
                    response,
                    amount,
                    unit,
                    max_cost_for_model,
                    mint,
                    request_id=request_id,
                    model_obj=model_obj,
                    request_body=request_body,
                    terminal_outcome=terminal_outcome,
                    _refund=_refund,
                )

        except Exception as e:
            logger.error(
                "Error processing chat completion response",
                extra={
                    "error": str(e),
                    "error_type": type(e).__name__,
                    "amount": amount,
                    "unit": unit,
                },
            )
            return await _refund.fallback(
                response, content, e, amount, unit, max_cost_for_model, mint, request_id
            )

    async def forward_x_cashu_request(
        self,
        request: Request,
        path: str,
        headers: dict,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        model_obj: Model,
        mint: str | None = None,
        *,
        request_body: bytes | None = None,
        _refund: _XCashuRefund | None = None,
    ) -> Response | StreamingResponse:
        """Forward request paid with X-Cashu token to upstream service.

        Args:
            request: Original FastAPI request
            path: Request path
            headers: Prepared headers for upstream
            amount: Payment amount from X-Cashu token
            unit: Payment unit (sat or msat)
            max_cost_for_model: Maximum cost for the model
            model_obj: Model object for the request

        Returns:
            Response or StreamingResponse with refund if applicable
        """
        _refund = _refund or _XCashuRefund(self)
        completion_path = _openai_completion_path(path)
        # Same URL as the API-key path, so provider overrides (Ollama /v1,
        # Azure deployments) apply.
        url = self.build_request_url(
            self.normalize_request_path(path, model_obj), model_obj
        )
        if path.startswith("v1/"):
            path = path.replace("v1/", "")

        if request_body is None:
            request_body = await request.body()

        if (
            path.endswith("messages/count_tokens")
            and not self.supports_anthropic_messages
        ):
            result = count_tokens_locally(request_body, model_obj)
            refund_token = await _refund.send(
                amount,
                unit,
                mint,
                request_id=getattr(request.state, "request_id", None),
            )
            result.headers["X-Cashu"] = refund_token
            return result

        if (
            path.endswith("messages")
            and not path.endswith("count_tokens")
            and not self.supports_anthropic_messages
        ):
            return await self._forward_x_cashu_messages_via_litellm(
                request_body=request_body,
                amount=amount,
                unit=unit,
                max_cost_for_model=max_cost_for_model,
                model_obj=model_obj,
                mint=mint,
                request_id=getattr(request.state, "request_id", None),
                _refund=_refund,
            )

        transformed_body = self.prepare_request_body(
            request_body,
            model_obj,
            include_stream_usage=completion_path is not None,
        )

        logger.debug(
            "Forwarding request to upstream",
            extra={
                "url": url,
                "method": request.method,
                "path": path,
                "amount": amount,
                "unit": unit,
            },
        )

        client = build_x_cashu_client()
        response: httpx.Response | None = None
        try:
            response = await client.send(
                client.build_request(
                    request.method,
                    url,
                    headers=headers,
                    content=transformed_body if transformed_body else request_body,
                    params=self.prepare_params(path, request.query_params),
                ),
                stream=True,
            )

            if response.status_code != 200:
                logger.error(
                    "Received upstream response",
                    extra={
                        "reason_phrase": response.reason_phrase,
                        "status_code": response.status_code,
                        "path": path,
                        "response_headers": dict(response.headers),
                    },
                )
            else:
                logger.debug(
                    "Received upstream response",
                    extra={
                        "status_code": response.status_code,
                        "path": path,
                        "response_headers": dict(response.headers),
                    },
                )

            if response.status_code != 200:
                logger.warning(
                    "Upstream request failed, processing refund",
                    extra={
                        "status_code": response.status_code,
                        "path": path,
                        "amount": amount,
                        "unit": unit,
                    },
                )

                refund_token = await _refund.send(
                    amount,
                    unit,
                    mint,
                    request_id=getattr(request.state, "request_id", None),
                )

                logger.info(
                    "Refund processed for failed upstream request",
                    extra={
                        "status_code": response.status_code,
                        "refund_amount": amount,
                        "unit": unit,
                        "refund_token_preview": refund_token[:20] + "..."
                        if len(refund_token) > 20
                        else refund_token,
                    },
                )

                if response.status_code == 400 and completion_path is not None:
                    await self._note_max_tokens_rejection(
                        response, request_body, model_obj
                    )

                error_response = Response(
                    content=json.dumps(
                        {
                            "error": {
                                "message": "Error forwarding request to upstream",
                                "type": "upstream_error",
                                # Pass the status as the code so a provider
                                # 4xx keeps the legacy numeric ``code``.
                                "code": client_code_for_upstream_error(
                                    response.status_code, response.status_code
                                ),
                                "upstream_status": response.status_code,
                                "refund_token": refund_token,
                            }
                        }
                    ),
                    status_code=client_status_for_upstream_error(response.status_code),
                    media_type="application/json",
                )
                error_response.headers["X-Cashu"] = refund_token
                error_response.headers[ERROR_SCOPE_HEADER] = ERROR_SCOPE_UPSTREAM
                await close_upstream_exchange(response, client)
                return error_response

            if _x_cashu_path_has_settlement_handler(path):
                logger.debug(
                    "Processing completion/embeddings/messages response",
                    extra={"path": path, "amount": amount, "unit": unit},
                )

                result = await self.handle_x_cashu_chat_completion(
                    response,
                    amount,
                    unit,
                    max_cost_for_model,
                    mint,
                    request_id=getattr(request.state, "request_id", None),
                    model_obj=model_obj,
                    request_body=request_body,
                    terminal_outcome=None
                    if path.endswith("messages/count_tokens")
                    else terminal_outcome_context(
                        getattr(request.state, "request_id", None), model_obj
                    ),
                    _refund=_refund,
                )
                if isinstance(result, StreamingResponse) and not response.is_closed:
                    return attach_upstream_stream_owner(result, response, client)
                await close_upstream_exchange(response, client)
                return result

            logger.debug(
                "Streaming non-chat response",
                extra={"path": path, "status_code": response.status_code},
            )

            return ClosingStreamingResponse(
                OwnedUpstreamStream(response.aiter_bytes(), response, client),
                status_code=response.status_code,
                headers=_decoded_response_headers(response.headers),
            )
        except asyncio.CancelledError:
            await close_upstream_exchange(response, client)
            raise
        except Exception as exc:
            await close_upstream_exchange(response, client)
            tb = traceback.format_exc()
            logger.error(
                "Unexpected error in upstream forwarding",
                extra={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "method": request.method,
                    "url": url,
                    "path": path,
                    "query_params": dict(request.query_params),
                    "traceback": tb,
                },
            )
            return await _refund.error_response(
                exc, amount, unit, mint, getattr(request.state, "request_id", None)
            )

    async def handle_x_cashu_responses(
        self,
        request: Request,
        x_cashu_token: str,
        path: str,
        max_cost_for_model: int,
        model_obj: Model,
        *,
        request_body: bytes | None = None,
    ) -> Response | StreamingResponse:
        """Handle X-Cashu payment for Responses API requests.

        Args:
            request: Original FastAPI request
            x_cashu_token: X-Cashu token from request header
            path: Request path
            max_cost_for_model: Maximum cost for the model
            model_obj: Model object for the request

        Returns:
            Response or StreamingResponse from upstream with refund if applicable
        """
        logger.debug(
            "Processing X-Cashu payment for Responses API",
            extra={
                "path": path,
                "method": request.method,
                "token_preview": x_cashu_token[:20] + "..."
                if len(x_cashu_token) > 20
                else x_cashu_token,
            },
        )

        _refund = _XCashuRefund(self)
        redeemed = False
        x_cashu_settlement.payment_started()
        try:
            headers = dict(request.headers)
            request_id = getattr(request.state, "request_id", None)
            deposit = (
                Deposit(x_cashu_token, request_id=request_id) if request_id else None
            )
            amount, unit, mint = await recieve_token(x_cashu_token, deposit=deposit)
            # Reject a zero/negative redemption (empty/dust token, or a value
            # fully consumed by fees) before marking the token redeemed, so it
            # classifies as cashu_token_zero_value like the bearer/top-up paths
            # rather than being forwarded as a free request.
            if amount <= 0:
                raise ValueError(
                    f"Redeemed token amount must be positive, got {amount} {unit}"
                )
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
            headers = self.prepare_headers(dict(request.headers))

            logger.info(
                "X-Cashu token redeemed for Responses API",
                extra={"amount": amount, "unit": unit, "path": path, "mint": mint},
            )

            result = await self.forward_x_cashu_responses_request(
                request,
                path,
                headers,
                amount,
                unit,
                max_cost_for_model,
                model_obj,
                mint,
                request_body=request_body,
                _refund=_refund,
            )
            if not await _refund.settle(request_id):
                return _x_cashu_unsettled_response(request)
            return result
        except asyncio.CancelledError:
            if redeemed:
                await _refund.settle_cancelled(
                    amount, unit, mint, getattr(request.state, "request_id", None)
                )
            raise
        except Exception as e:
            error_message = str(e)
            logger.error(
                "X-Cashu payment for Responses API failed",
                extra={
                    "error": error_message,
                    "error_type": type(e).__name__,
                    "path": path,
                    "method": request.method,
                },
            )

            # Post-redemption the token is spent; a forwarding failure must not
            # be reported as a retryable redemption error (see handle_x_cashu).
            if redeemed:
                return await _refund.error_response(
                    e, amount, unit, mint, getattr(request.state, "request_id", None)
                )

            classified = classify_redemption_error(e)
            if classified is None:
                return create_error_response(
                    "api_error",
                    "Internal error during token redemption",
                    500,
                    request=request,
                    code="internal_error",
                )
            error_type, status_code, message, error_code = classified
            # Echo the token back only when it is still spendable, so clients
            # can recover it; a spent/consumed token is never re-offered.
            echo_token = None if error_code in SPENT_TOKEN_CODES else x_cashu_token
            return create_error_response(
                error_type,
                message,
                status_code,
                request=request,
                token=echo_token,
                code=error_code,
            )
        finally:
            x_cashu_settlement.payment_finished()

    async def forward_x_cashu_responses_request(
        self,
        request: Request,
        path: str,
        headers: dict,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        model_obj: Model,
        mint: str | None = None,
        *,
        request_body: bytes | None = None,
        _refund: _XCashuRefund | None = None,
    ) -> Response | StreamingResponse:
        """Forward Responses API request paid with X-Cashu token to upstream service.

        Args:
            request: Original FastAPI request
            path: Request path
            headers: Prepared headers for upstream
            amount: Payment amount from X-Cashu token
            unit: Payment unit (sat or msat)
            max_cost_for_model: Maximum cost for the model
            model_obj: Model object for the request
            mint: Mint URL for refund tokens

        Returns:
            Response or StreamingResponse with refund if applicable
        """
        _refund = _refund or _XCashuRefund(self)
        url = self.build_request_url(
            self.normalize_request_path(path, model_obj), model_obj
        )
        if path.startswith("v1/"):
            path = path.replace("v1/", "")

        if request_body is None:
            request_body = await request.body()
        transformed_body = self.prepare_responses_request_body(request_body, model_obj)

        logger.debug(
            "Forwarding Responses API request to upstream with X-Cashu payment",
            extra={
                "url": url,
                "method": request.method,
                "path": path,
                "amount": amount,
                "unit": unit,
            },
        )

        client = build_x_cashu_client()
        response: httpx.Response | None = None
        try:
            response = await client.send(
                client.build_request(
                    request.method,
                    url,
                    headers=headers,
                    content=transformed_body if transformed_body else request_body,
                    params=self.prepare_params(path, request.query_params),
                ),
                stream=True,
            )

            logger.debug(
                "Received upstream Responses API response",
                extra={
                    "status_code": response.status_code,
                    "path": path,
                    "response_headers": dict(response.headers),
                },
            )

            if response.status_code != 200:
                logger.warning(
                    "Upstream Responses API request failed, processing refund",
                    extra={
                        "status_code": response.status_code,
                        "path": path,
                        "amount": amount,
                        "unit": unit,
                    },
                )

                refund_token = await _refund.send(
                    amount,
                    unit,
                    mint,
                    request_id=getattr(request.state, "request_id", None),
                )

                logger.info(
                    "Refund processed for failed upstream Responses API request",
                    extra={
                        "status_code": response.status_code,
                        "refund_amount": amount,
                        "unit": unit,
                        "refund_token_preview": refund_token[:20] + "..."
                        if len(refund_token) > 20
                        else refund_token,
                    },
                )

                error_response = Response(
                    content=json.dumps(
                        {
                            "error": {
                                "message": "Error forwarding Responses API request to upstream",
                                "type": "upstream_error",
                                # Pass the status as the code so a provider
                                # 4xx keeps the legacy numeric ``code``.
                                "code": client_code_for_upstream_error(
                                    response.status_code, response.status_code
                                ),
                                "upstream_status": response.status_code,
                                "refund_token": refund_token,
                            }
                        }
                    ),
                    status_code=client_status_for_upstream_error(response.status_code),
                    media_type="application/json",
                )
                error_response.headers["X-Cashu"] = refund_token
                error_response.headers[ERROR_SCOPE_HEADER] = ERROR_SCOPE_UPSTREAM
                await close_upstream_exchange(response, client)
                return error_response

            if path.startswith("responses"):
                logger.debug(
                    "Processing Responses API response",
                    extra={"path": path, "amount": amount, "unit": unit},
                )

                result = await self.handle_x_cashu_responses_completion(
                    response,
                    amount,
                    unit,
                    max_cost_for_model,
                    mint,
                    request_id=getattr(request.state, "request_id", None),
                    model_obj=model_obj,
                    request_body=request_body,
                    _refund=_refund,
                )
                if isinstance(result, StreamingResponse) and not response.is_closed:
                    return attach_upstream_stream_owner(result, response, client)
                await close_upstream_exchange(response, client)
                return result

            logger.debug(
                "Streaming non-responses response",
                extra={"path": path, "status_code": response.status_code},
            )

            return ClosingStreamingResponse(
                OwnedUpstreamStream(response.aiter_bytes(), response, client),
                status_code=response.status_code,
                headers=_decoded_response_headers(response.headers),
            )
        except asyncio.CancelledError:
            await close_upstream_exchange(response, client)
            raise
        except Exception as exc:
            await close_upstream_exchange(response, client)
            tb = traceback.format_exc()
            logger.error(
                "Unexpected error in upstream Responses API forwarding",
                extra={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "method": request.method,
                    "url": url,
                    "path": path,
                    "query_params": dict(request.query_params),
                    "traceback": tb,
                },
            )
            return await _refund.error_response(
                exc, amount, unit, mint, getattr(request.state, "request_id", None)
            )

    async def handle_x_cashu_responses_completion(
        self,
        response: httpx.Response,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        mint: str | None = None,
        request_id: str | None = None,
        model_obj: Model | None = None,
        request_body: bytes | None = None,
        _refund: _XCashuRefund | None = None,
    ) -> StreamingResponse | Response:
        """Handle Responses API completion response for X-Cashu payment.

        Args:
            response: Response from upstream
            amount: Payment amount received
            unit: Payment unit (sat or msat)
            max_cost_for_model: Maximum cost for the model
            mint: Mint URL for refund tokens

        Returns:
            StreamingResponse or Response depending on response type
        """
        _refund = _refund or _XCashuRefund(self)
        logger.debug(
            "Handling Responses API completion response",
            extra={"amount": amount, "unit": unit, "status_code": response.status_code},
        )

        content: bytes | None = None
        try:
            content = await response.aread()
            content_str = (
                content.decode("utf-8") if isinstance(content, bytes) else content
            )
            is_streaming = _is_sse_body(
                response.headers.get("content-type"), content_str
            )

            logger.debug(
                "Responses API completion response analysis",
                extra={
                    "is_streaming": is_streaming,
                    "content_length": len(content_str),
                    "amount": amount,
                    "unit": unit,
                },
            )

            if is_streaming:
                return await self.handle_x_cashu_streaming_responses_response(
                    content_str,
                    response,
                    amount,
                    unit,
                    max_cost_for_model,
                    mint,
                    request_id=request_id,
                    model_obj=model_obj,
                    request_body=request_body,
                    _refund=_refund,
                )
            else:
                return await self.handle_x_cashu_non_streaming_responses_response(
                    content_str,
                    response,
                    amount,
                    unit,
                    max_cost_for_model,
                    mint,
                    request_id=request_id,
                    model_obj=model_obj,
                    request_body=request_body,
                    _refund=_refund,
                )

        except Exception as e:
            logger.error(
                "Error processing Responses API completion response",
                extra={
                    "error": str(e),
                    "error_type": type(e).__name__,
                    "amount": amount,
                    "unit": unit,
                },
            )
            return await _refund.fallback(
                response, content, e, amount, unit, max_cost_for_model, mint, request_id
            )

    async def handle_x_cashu_streaming_responses_response(
        self,
        content_str: str,
        response: httpx.Response,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        mint: str | None = None,
        request_id: str | None = None,
        model_obj: Model | None = None,
        request_body: bytes | None = None,
        _refund: _XCashuRefund | None = None,
    ) -> StreamingResponse:
        """Handle streaming Responses API response for X-Cashu payment.

        Similar to regular streaming but handles Responses API specific tokens like reasoning_tokens.
        """
        _refund = _refund or _XCashuRefund(self)
        events = _parse_sse_events(content_str)

        logger.debug(
            "Processing streaming Responses API response",
            extra={
                "amount": amount,
                "unit": unit,
                "event_count": len(events),
            },
        )

        response_headers = _decoded_response_headers(response.headers)
        if "transfer-encoding" in response_headers:
            del response_headers["transfer-encoding"]
        if "content-encoding" in response_headers:
            del response_headers["content-encoding"]

        usage_data: dict | None = None
        model: str | None = None
        reasoning_tokens = 0
        cost_data: CostData | MaxCostData | None = None
        usage_estimator = MissingUsageEstimator(request_body, model_obj)
        refund_amount_sent = 0
        # A refund whose send raised may still have reached the client.
        refund_attempted = 0
        settlement_failed = False
        terminal_outcome = terminal_outcome_context(request_id, model_obj)

        for _fields, data in events:
            if data.strip() == "[DONE]":
                continue
            try:
                data_json = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(data_json, dict):
                continue
            usage_estimator.observe(data_json)
            # Canonical Responses API events carry model and usage nested under
            # "response" (response.completed/incomplete); older shapes put them
            # at the top level.
            payload = _responses_usage_payload(data_json)
            if isinstance(payload.get("usage"), dict):
                usage_data = payload["usage"]
                model = payload.get("model") or model
                details = usage_data.get("output_tokens_details")
                if isinstance(details, dict):
                    reasoning_tokens = details.get("reasoning_tokens", 0)
                elif "reasoning_tokens" in usage_data:
                    reasoning_tokens = usage_data["reasoning_tokens"]
            elif not model and payload.get("model"):
                model = payload["model"]

        if not usage_data:
            usage_data = usage_estimator.estimated_usage(model)
            if usage_data:
                logger.warning(
                    "No usage in streaming Responses API response, billing from local token estimate",
                    extra={
                        "model": model,
                        "amount": amount,
                        "unit": unit,
                        "estimated_usage": usage_data,
                    },
                )
        else:
            logger.debug(
                "Found usage data in streaming Responses API response",
                extra={
                    "model": model,
                    "usage_data": usage_data,
                    "reasoning_tokens": reasoning_tokens,
                    "amount": amount,
                    "unit": unit,
                },
            )

        response_data = _billing_response_with_service_tier(
            {
                "usage": usage_data,
                "model": model or "unknown",
                **usage_estimator.envelope_cost,
            },
            upstream=self,
            response=response,
            request_body=request_body,
            model_obj=model_obj,
            observed_dimensions=usage_estimator.observed_dimensions,
        )
        try:
            cost_data = await self.get_x_cashu_cost(
                response_data, max_cost_for_model, model_obj
            )
            if cost_data is not None and cost_data.total_msats == 0:
                self._log_full_refund(
                    route="responses.streaming",
                    model=model,
                    content_str=content_str,
                    amount=amount,
                    unit=unit,
                )
            if cost_data:
                if unit == "msat":
                    refund_amount = amount - cost_data.total_msats
                elif unit == "sat":
                    refund_amount = amount - (cost_data.total_msats + 999) // 1000
                else:
                    raise ValueError(f"Invalid unit: {unit}")

                if refund_amount > 0:
                    logger.debug(
                        "Processing refund for streaming Responses API response",
                        extra={
                            "original_amount": amount,
                            "cost_msats": cost_data.total_msats,
                            "refund_amount": refund_amount,
                            "unit": unit,
                            "model": model,
                            "reasoning_tokens": reasoning_tokens,
                        },
                    )

                    refund_attempted = refund_amount
                    refund_token = await _refund.send(
                        refund_amount,
                        unit,
                        mint,
                        request_id=request_id,
                    )
                    response_headers["X-Cashu"] = refund_token
                    refund_amount_sent = refund_amount

                    logger.info(
                        "Refund processed for streaming Responses API response",
                        extra={
                            "refund_amount": refund_amount,
                            "unit": unit,
                            "refund_token_preview": refund_token[:20] + "..."
                            if len(refund_token) > 20
                            else refund_token,
                        },
                    )
                else:
                    logger.debug(
                        "No refund needed for streaming Responses API response",
                        extra={
                            "amount": amount,
                            "cost_msats": cost_data.total_msats,
                            "model": model,
                        },
                    )

                # Inject cost breakdown headers so the SDK's
                # extractUsageFromResponseHeaders can populate
                # inputMsats/outputMsats/totalMsats for x-cashu requests.
                _inject_cost_response_headers(response_headers, cost_data)
        except asyncio.CancelledError:
            mark_terminal_outcome_unknown(
                terminal_outcome,
                "X-Cashu Responses stream settlement cancelled",
                revenue_msats=cashu_retained_msats(amount, unit, refund_attempted),
            )
            raise
        except Exception as e:
            settlement_failed = True
            mark_terminal_outcome_unknown(
                terminal_outcome,
                "X-Cashu Responses stream settlement failed",
                revenue_msats=_retained_after_failed_settlement(
                    amount, unit, max_cost_for_model, refund_attempted
                ),
            )
            logger.error(
                "Error calculating cost for streaming Responses API response",
                extra={
                    "error": str(e),
                    "error_type": type(e).__name__,
                    "model": model,
                    "amount": amount,
                    "unit": unit,
                },
            )
            raise

        if not settlement_failed:
            record_x_cashu_terminal_outcome(
                terminal_outcome,
                cost_data,
                amount=amount,
                unit=unit,
                refund_amount=refund_amount_sent,
                usage=usage_data,
            )

        provider_seen: str | None = None
        for i, (fields, data) in enumerate(events):
            if data.strip() == "[DONE]":
                continue
            try:
                data_json = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(data_json, dict):
                continue
            provider_before = data_json.get("provider")
            provider_seen = self._stamp_streamed_provider(data_json, provider_seen)
            changed = data_json.get("provider") != provider_before
            payload = _responses_usage_payload(data_json)
            if cost_data and isinstance(payload.get("usage"), dict):
                _inject_cost_into_usage(payload, cost_data)
                changed = True
            if changed:
                events[i] = (fields, json.dumps(data_json))

        async def generate() -> AsyncGenerator[bytes, None]:
            for fields, data in events:
                yield _render_sse_event(fields, data).encode("utf-8")

        return ClosingStreamingResponse(
            generate(),
            status_code=response.status_code,
            headers=response_headers,
            media_type="text/plain",
        )

    async def handle_x_cashu_non_streaming_responses_response(
        self,
        content_str: str,
        response: httpx.Response,
        amount: int,
        unit: str,
        max_cost_for_model: int,
        mint: str | None = None,
        request_id: str | None = None,
        model_obj: Model | None = None,
        request_body: bytes | None = None,
        _refund: _XCashuRefund | None = None,
    ) -> Response:
        """Handle non-streaming Responses API response for X-Cashu payment."""
        _refund = _refund or _XCashuRefund(self)
        logger.debug(
            "Processing non-streaming Responses API response",
            extra={"amount": amount, "unit": unit, "content_length": len(content_str)},
        )

        terminal_outcome = terminal_outcome_context(request_id, model_obj)
        refund_attempted = 0
        try:
            response_json = json.loads(content_str)
            self._apply_provider_field(response_json)
            _apply_estimated_usage(
                response_json, request_body, model_obj, amount, unit, "responses"
            )
            cost_data = await self.get_x_cashu_cost(
                _billing_response_with_service_tier(
                    response_json,
                    upstream=self,
                    response=response,
                    request_body=request_body,
                    model_obj=model_obj,
                ),
                max_cost_for_model,
                model_obj,
            )
            if cost_data is not None and cost_data.total_msats == 0:
                self._log_full_refund(
                    route="responses",
                    model=response_json.get("model"),
                    content_str=content_str,
                    amount=amount,
                    unit=unit,
                )

            if cost_data and "usage" in response_json:
                _inject_cost_into_usage(response_json, cost_data)

            if not cost_data:
                logger.error(
                    "Failed to calculate cost for Responses API response",
                    extra={
                        "amount": amount,
                        "unit": unit,
                        "response_model": response_json.get("model", "unknown"),
                    },
                )
                # Nothing billable was measured, so the payment is refunded.
                return await _refund.error_response(
                    ValueError("cost calculation failed"),
                    amount,
                    unit,
                    mint,
                    request_id,
                )

            response_headers = _decoded_response_headers(response.headers)
            _inject_cost_response_headers(response_headers, cost_data)

            if unit == "msat":
                refund_amount = amount - cost_data.total_msats
            elif unit == "sat":
                refund_amount = amount - (cost_data.total_msats + 999) // 1000
            else:
                raise ValueError(f"Invalid unit: {unit}")

            logger.debug(
                "Processing non-streaming Responses API cost calculation",
                extra={
                    "original_amount": amount,
                    "cost_msats": cost_data.total_msats,
                    "refund_amount": refund_amount,
                    "unit": unit,
                    "model": response_json.get("model", "unknown"),
                },
            )

            if refund_amount > 0:
                try:
                    refund_attempted = refund_amount
                    refund_token = await _refund.send(
                        refund_amount,
                        unit,
                        mint,
                        request_id=request_id,
                    )
                except BaseException:
                    mark_terminal_outcome_unknown(
                        terminal_outcome,
                        "X-Cashu Responses refund commit ambiguous",
                        revenue_msats=cashu_retained_msats(amount, unit, refund_amount),
                    )
                    raise
                response_headers["X-Cashu"] = refund_token

                logger.info(
                    "Refund processed for non-streaming Responses API response",
                    extra={
                        "refund_amount": refund_amount,
                        "unit": unit,
                        "refund_token_preview": refund_token[:20] + "..."
                        if len(refund_token) > 20
                        else refund_token,
                    },
                )

            record_x_cashu_terminal_outcome(
                terminal_outcome,
                cost_data,
                amount=amount,
                unit=unit,
                refund_amount=max(0, refund_amount),
                usage=response_json.get("usage"),
            )

            return Response(
                content=json.dumps(response_json),
                status_code=response.status_code,
                headers=response_headers,
                media_type="application/json",
            )
        except json.JSONDecodeError as e:
            logger.error(
                "Failed to parse JSON from upstream Responses API response",
                extra={
                    "error": str(e),
                    "content_preview": content_str[:200] + "..."
                    if len(content_str) > 200
                    else content_str,
                    "amount": amount,
                    "unit": unit,
                },
            )

            emergency_refund = amount
            refund_token = await _refund.send(
                emergency_refund, unit, mint, request_id=request_id
            )
            response.headers["X-Cashu"] = refund_token

            logger.warning(
                "Emergency refund issued for Responses API due to JSON parse error",
                extra={
                    "original_amount": amount,
                    "refund_amount": emergency_refund,
                },
            )

            return Response(
                content=content_str,
                status_code=response.status_code,
                headers=_decoded_response_headers(response.headers),
                media_type="application/json",
            )
        except Exception:
            mark_terminal_outcome_unknown(
                terminal_outcome,
                "X-Cashu Responses settlement failed",
                revenue_msats=_retained_after_failed_settlement(
                    amount, unit, max_cost_for_model, refund_attempted
                ),
            )
            raise

    async def handle_x_cashu(
        self,
        request: Request,
        x_cashu_token: str,
        path: str,
        max_cost_for_model: int,
        model_obj: Model,
        *,
        request_body: bytes | None = None,
    ) -> Response | StreamingResponse:
        """Handle request with X-Cashu token payment, redeeming token and forwarding request.

        Args:
            request: Original FastAPI request
            x_cashu_token: X-Cashu token from request header
            path: Request path
            max_cost_for_model: Maximum cost for the model
            model_obj: Model object for the request

        Returns:
            Response or StreamingResponse from upstream with refund if applicable
        """
        logger.debug(
            "Processing X-Cashu payment request",
            extra={
                "path": path,
                "method": request.method,
                "token_preview": x_cashu_token[:20] + "..."
                if len(x_cashu_token) > 20
                else x_cashu_token,
            },
        )

        # Reject before redemption so the client keeps its token.
        if not _x_cashu_path_has_settlement_handler(path):
            logger.warning(
                "Rejecting X-Cashu request for unsupported endpoint",
                extra={"path": path, "method": request.method},
            )
            return create_error_response(
                "invalid_request_error",
                "X-Cashu payment is not supported on this endpoint; use bearer "
                "(deposit) authentication instead. The token was not redeemed.",
                400,
                request=request,
                code="x_cashu_unsupported_endpoint",
            )

        _refund = _XCashuRefund(self)
        redeemed = False
        x_cashu_settlement.payment_started()
        try:
            headers = dict(request.headers)
            request_id = getattr(request.state, "request_id", None)
            deposit = (
                Deposit(x_cashu_token, request_id=request_id) if request_id else None
            )
            amount, unit, mint = await recieve_token(x_cashu_token, deposit=deposit)
            # Reject a zero/negative redemption (empty/dust token, or a value
            # fully consumed by fees) before marking the token redeemed, so it
            # classifies as cashu_token_zero_value like the bearer/top-up paths
            # rather than being forwarded as a free request.
            if amount <= 0:
                raise ValueError(
                    f"Redeemed token amount must be positive, got {amount} {unit}"
                )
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
            headers = self.prepare_headers(dict(request.headers))

            logger.info(
                "X-Cashu token redeemed successfully",
                extra={"amount": amount, "unit": unit, "path": path, "mint": mint},
            )

            result = await self.forward_x_cashu_request(
                request,
                path,
                headers,
                amount,
                unit,
                max_cost_for_model,
                model_obj,
                mint,
                request_body=request_body,
                _refund=_refund,
            )
            if not await _refund.settle(request_id):
                return _x_cashu_unsettled_response(request)
            return result
        except asyncio.CancelledError:
            if redeemed:
                await _refund.settle_cancelled(
                    amount, unit, mint, getattr(request.state, "request_id", None)
                )
            raise
        except Exception as e:
            error_message = str(e)
            logger.error(
                "X-Cashu payment request failed",
                extra={
                    "error": error_message,
                    "error_type": type(e).__name__,
                    "path": path,
                    "method": request.method,
                },
            )

            # Once redeemed the token is spent, so a later forwarding failure
            # must not surface as a retryable mint_unreachable (spent-token retry
            # bait). Redemption classification only applies while not redeemed.
            if redeemed:
                return await _refund.error_response(
                    e, amount, unit, mint, getattr(request.state, "request_id", None)
                )

            classified = classify_redemption_error(e)
            if classified is None:
                return create_error_response(
                    "api_error",
                    "Internal error during token redemption",
                    500,
                    request=request,
                    code="internal_error",
                )
            error_type, status_code, message, error_code = classified
            # Echo the token back only when it is still spendable, so clients
            # can recover it; a spent/consumed token is never re-offered.
            echo_token = None if error_code in SPENT_TOKEN_CODES else x_cashu_token
            return create_error_response(
                error_type,
                message,
                status_code,
                request=request,
                token=echo_token,
                code=error_code,
            )
        finally:
            x_cashu_settlement.payment_finished()

    def _apply_provider_fee_to_model(self, model: Model) -> Model:
        """Apply provider fee to model's USD pricing and calculate max costs.

        Providers with native price catalogs can disable generic cache-rate
        backfill to avoid treating another provider's rates as their own.

        Args:
            model: Model object to update

        Returns:
            Model with provider fee applied to pricing and max costs calculated
        """
        if produces_images(model):
            return self._apply_provider_fee_to_image_model(model)

        base_pricing = (
            backfill_cache_pricing(model.id, model.pricing)
            if allows_cache_pricing_backfill(self.provider_type)
            else model.pricing
        )
        pricing_model_id = model.forwarded_model_id or model.id
        base_tiers = (
            model.pricing_tiers
            if model.pricing_tiers
            else (
                backfill_pricing_tiers(
                    pricing_model_id,
                    base_pricing,
                    provider_type=self.provider_type,
                )
                if allows_pricing_tiers_backfill(self.provider_type)
                else None
            )
        )
        adjusted_pricing = Pricing.parse_obj(
            {k: v * self.provider_fee for k, v in base_pricing.dict().items()}
        )
        adjusted_tiers = scale_pricing_tiers(base_tiers, multiplier=self.provider_fee)

        temp_model = model.copy(
            update={
                "pricing": adjusted_pricing,
                "pricing_tiers": adjusted_tiers,
                "sats_pricing": None,
                "sats_pricing_tiers": None,
            }
        )

        (
            adjusted_pricing.max_prompt_cost,
            adjusted_pricing.max_completion_cost,
            adjusted_pricing.max_cost,
        ) = _calculate_usd_max_costs(temp_model)

        return model.copy(
            update={
                "pricing": adjusted_pricing,
                "pricing_tiers": adjusted_tiers,
                "sats_pricing_tiers": None,
            }
        )

    def _apply_provider_fee_to_image_model(self, model: Model) -> Model:
        """Reserve a small batch of images instead of a token window.

        The token max-cost formula reads a per-image rate as a per-input-image
        surcharge, reserving a hundred generations for one image.
        """
        adjusted = Pricing.parse_obj(
            {k: v * self.provider_fee for k, v in model.pricing.dict().items()}
        )
        adjusted.max_prompt_cost = adjusted.image
        adjusted.max_completion_cost = adjusted.image_output * IMAGES_PER_RESERVATION
        adjusted.max_cost = adjusted.max_prompt_cost + adjusted.max_completion_cost
        return model.copy(update={"pricing": adjusted})

    async def fetch_models(self) -> list[Model]:
        """Fetch available models from upstream API and update cache.

        Returns:
            List of Model objects with pricing
        """

        try:
            or_models, provider_models_response = await asyncio.gather(
                self._fetch_openrouter_models(),
                self._fetch_provider_models(),
            )

            provider_model_ids = self._parse_model_ids(provider_models_response)

            found_models = []
            not_found_models = []

            for model_id in provider_model_ids:
                or_model = self._match_model(model_id, or_models)
                if or_model:
                    try:
                        model = Model(**or_model)  # type: ignore
                        found_models.append(model)
                    except Exception as e:
                        logger.warning(
                            f"Failed to parse model {model_id}",
                            extra={"error": str(e), "error_type": type(e).__name__},
                        )
                else:
                    not_found_models.append(model_id)

            if not_found_models:
                logger.debug(
                    f"({len(not_found_models)}/{len(provider_model_ids)}) unmatched models for {self.provider_type or self.base_url}",
                    extra={"not_found_models": not_found_models},
                )

            return found_models

        except Exception as e:
            logger.error(
                f"Error fetching models for {self.provider_type or self.base_url}",
                extra={"error": str(e), "error_type": type(e).__name__},
            )
            return []

    async def _fetch_openrouter_models(self) -> list[dict]:
        """Fetch models from OpenRouter API."""
        url = "https://openrouter.ai/api/v1/models"
        embeddings_url = "https://openrouter.ai/api/v1/embeddings/models"

        async with httpx.AsyncClient(timeout=30.0) as client:
            models_response, embeddings_response = await asyncio.gather(
                client.get(url), client.get(embeddings_url), return_exceptions=True
            )

            all_models = []

            def process_models_response(
                response: httpx.Response | BaseException,
            ) -> list[dict]:
                if not isinstance(response, BaseException):
                    response.raise_for_status()
                    data = response.json()
                    return [
                        model
                        for model in data.get("data", [])
                        if ":free" not in model.get("id", "").lower()
                    ]
                return []

            all_models.extend(process_models_response(models_response))
            all_models.extend(process_models_response(embeddings_response))

            return all_models

    async def _fetch_provider_models(self) -> dict:
        """Fetch models from provider's API."""
        url = f"{self.base_url.rstrip('/')}/models"
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()

    def _parse_model_ids(self, response: dict) -> list[str]:
        """Parse model IDs from provider response."""
        return [model.get("id") for model in response.get("data", []) if "id" in model]

    def _match_model(self, model_id: str, or_models: list[dict]) -> dict | None:
        """Match provider model ID with OpenRouter model."""
        return next(
            (
                model
                for model in or_models
                if (model.get("id") == model_id)
                or (model.get("id", "").split("/")[-1] == model_id)
                or (model.get("canonical_slug") == model_id)
                or (model.get("canonical_slug", "").split("/")[-1] == model_id)
            ),
            None,
        )

    async def refresh_models_cache(self) -> None:
        """Refresh the in-memory models cache from upstream API."""
        try:
            async with create_session() as session:
                provider = (
                    await session.get(UpstreamProviderRow, self.db_id)
                    if self.db_id is not None
                    else None
                )
                if not provider or not provider.id:
                    raise HTTPException(status_code=404, detail="Provider not found")
                if not provider.enabled:
                    self._models_cache = []
                    self._models_by_id = {}
                    return

                db_models = await list_models(
                    session=session,
                    upstream_id=provider.id,
                    include_disabled=False,
                    apply_fees=False,
                )

            # Closed before the catalog fetch: snapshot I/O opens its own sessions
            # and the fetch awaits the network.
            db_model_ids: set[str] = {model.id for model in db_models}
            models = list(await self._shared_upstream_models(provider.id))
            model_ids = [model.id for model in models]
            diff = set(db_model_ids) - set(model_ids)

            for db_model_id in diff:
                found_db_model = next(
                    (
                        model_obj
                        for model_obj in db_models
                        if model_obj.id == db_model_id
                    )
                )
                models.append(found_db_model)

            models_with_fees = [self._apply_provider_fee_to_model(m) for m in models]

            try:
                sats_to_usd = sats_usd_price()
                self._models_cache = [
                    _update_model_sats_pricing(m, sats_to_usd) for m in models_with_fees
                ]
            except Exception:
                self._models_cache = models_with_fees

            self._models_by_id = {
                m.forwarded_model_id or m.id: m for m in self._models_cache
            }

        except Exception as e:
            logger.error(
                f"Failed to refresh models cache for {self.provider_type or self.base_url}",
                extra={"error": repr(e), "error_type": type(e).__name__},
            )

    def _catalog_settings(self) -> dict[str, object]:
        """Provider configuration used to discover or price the raw catalog."""
        return {}

    def _restore_catalog_state(self, models: list[Model]) -> None:
        """Restore adapter state normally derived during ``fetch_models``."""

    async def _shared_upstream_models(self, provider_id: int) -> list[Model]:
        """This provider's upstream catalog, shared with the other workers.

        ``fetch_models`` generally reports failure as an empty list. Taken at face
        value, one rate-limited refresh wiped a worker's catalog until the next
        one, and behind a load balancer the node answered most requests with
        "model not found". A recent catalog stored by any worker is used without
        fetching again, and a failed fetch falls back to the last good one.
        """
        from .model_snapshots import (
            load_snapshot,
            provider_config_hash,
            save_snapshot,
        )

        config_hash = provider_config_hash(
            self.provider_type, self.base_url, self.api_key, self._catalog_settings()
        )
        from ..core.settings import settings

        if self._upstream_catalog_config_hash != config_hash:
            self._upstream_catalog = []
            self._upstream_catalog_fetched_at = None
            self._restore_catalog_state([])
            self._upstream_catalog_config_hash = config_hash

        snapshot = await load_snapshot(provider_id, config_hash)
        interval = settings.models_refresh_interval_seconds
        if (
            snapshot is not None
            and interval > 0
            and time.time() - snapshot[1] < interval * SNAPSHOT_REUSE_FRACTION
        ):
            self._restore_catalog_state(snapshot[0])
            self._upstream_catalog = snapshot[0]
            self._upstream_catalog_fetched_at = snapshot[1]
            return snapshot[0]

        try:
            fetched = await self.fetch_models()
        except Exception as e:
            # Native discovery can raise instead of returning an empty catalog.
            logger.warning(
                "Model fetch failed, trying last good catalog",
                extra={"provider_id": provider_id, "error_type": type(e).__name__},
            )
            fetched = []
        if fetched:
            fetched_at = int(time.time())
            await save_snapshot(provider_id, config_hash, fetched)
            self._upstream_catalog = fetched
            self._upstream_catalog_fetched_at = fetched_at
            return fetched

        use_shared = snapshot is not None and (
            not self._upstream_catalog
            or (
                self._upstream_catalog_fetched_at is not None
                # Whole seconds: on a tie the shared copy is not known to be newer.
                and snapshot[1] > self._upstream_catalog_fetched_at
            )
        )
        fallback_fetched_at: int | None
        if use_shared:
            assert snapshot is not None
            fallback, fallback_fetched_at = snapshot
        else:
            fallback = self._upstream_catalog
            fallback_fetched_at = self._upstream_catalog_fetched_at
        if fallback:
            logger.warning(
                "Model fetch returned nothing, keeping last good catalog",
                extra={
                    "provider": self.provider_type or self.base_url,
                    "models": len(fallback),
                    "source": "shared" if use_shared else "local",
                },
            )
            self._restore_catalog_state(fallback)
            self._upstream_catalog = fallback
            self._upstream_catalog_fetched_at = fallback_fetched_at
        return fallback

    def get_cached_models(self) -> list[Model]:
        """Get cached models for this provider.

        Returns:
            List of cached Model objects
        """
        return self._models_cache

    def get_cached_model_by_id(self, model_id: str) -> Model | None:
        """Get a specific cached model by ID.

        Args:
            model_id: Model identifier

        Returns:
            Model object or None if not found
        """
        return self._models_by_id.get(model_id)

    @classmethod
    async def create_account_static(cls) -> dict[str, object]:
        """Create a new account with the provider (class method, no instance needed).

        Returns:
            Dict with account creation details including api_key

        Raises:
            NotImplementedError: If provider does not support account creation
        """
        raise NotImplementedError(
            f"Provider {cls.provider_type} does not support account creation"
        )

    async def create_account(self) -> dict[str, object]:
        """Create a new account with the provider.

        Returns:
            Dict with account creation details including api_key

        Raises:
            NotImplementedError: If provider does not support account creation
        """
        raise NotImplementedError(
            f"Provider {self.provider_type} does not support account creation"
        )

    async def initiate_topup(self, amount: int) -> TopupData:
        """Initiate a Lightning Network top-up for the provider account.

        Args:
            amount: Amount in currency units to top up

        Returns:
            TopupData with standardized invoice information

        Raises:
            NotImplementedError: If provider does not support top-up
        """
        raise NotImplementedError(
            f"Provider {self.provider_type} does not support top-up"
        )

    async def get_balance(self) -> float | None:
        """Get the current account balance from the provider.

        Returns:
            Float representing the balance amount, or None if not supported/available.
            Typically in USD or the provider's credit unit.

        Raises:
            NotImplementedError: If provider does not support balance checking (default behavior)
        """
        raise NotImplementedError(
            f"Provider {self.provider_type} does not support balance checking"
        )
