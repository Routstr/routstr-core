import asyncio
import hashlib
import inspect
import json
import random
import re
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from sqlmodel import col, select

from .algorithm import create_model_mappings
from .auth import (
    ReservationSnapshot,
    pay_for_request,
    revert_pay_for_request,
    validate_bearer_key,
)
from .core import get_logger
from .core.db import (
    ApiKey,
    AsyncSession,
    ModelPathRow,
    ModelRow,
    UpstreamProviderRow,
    create_session,
)
from .core.error_scope import (
    ERROR_SCOPE_HEADER,
    ERROR_SCOPE_UPSTREAM,
    UPSTREAM_ERROR_STATUS,
    UPSTREAM_UNAVAILABLE,
)
from .core.exceptions import EhbpEncryptedUpstreamError, UpstreamError
from .core.middleware import mark
from .core.not_found import build_not_found_response
from .core.settings import settings
from .payment.helpers import (
    RequestBodyEstimateCache,
    calculate_discounted_max_cost,
    check_token_balance,
    create_error_response,
    create_upstream_error_response,
    get_max_cost_for_model,
    use_request_body_estimates,
)
from .payment.image_pricing import (
    ImageRequestRefused,
    image_reservation_msats,
    quote_image_endpoint,
    requested_image_count,
)
from .payment.models import Model, is_decision_model
from .payment.price import sats_usd_price
from .payment.pricing_trail import build_pricing_trail
from .upstream import BaseUpstreamProvider
from .upstream.cooldown import (
    candidate_model_identity,
    is_cooling_down,
    provider_identity,
    record_failure,
)
from .upstream.ehbp import forward_ehbp_request, forward_ehbp_x_cashu_request
from .upstream.helpers import init_upstreams
from .upstream.image_generation import is_image_generation_path
from .upstream.model_paths import (
    ModelPathSelector,
    apply_model_path_pricing,
    decode_model_path,
    is_openrouter_base_url,
    public_model_id,
    public_provider_url,
)
from .upstream.request_correction import (
    MAX_TOKENS_RENAME_LABEL,
    Correction,
    asks_for_max_completion_tokens,
    correct_request,
    error_message_from_body,
    extract_error_message,
)

logger = get_logger(__name__)

MODEL_PATH_HEADER = "x-routstr-model-path"
proxy_router = APIRouter()

_upstreams: list[BaseUpstreamProvider] = []
# Fingerprint of the provider rows `_upstreams` was built from. Each worker keeps
# its own provider objects, so an admin change made through one worker reaches
# the others when their sync loop sees the fingerprint move.
_upstreams_config_version: str | None = None
_upstreams_lock = asyncio.Lock()
PROVIDER_SYNC_INTERVAL_SECONDS = 5
_provider_map: dict[
    str, list[tuple[Model, BaseUpstreamProvider]]
] = {}  # All aliases -> sorted [(candidate Model, its Provider)]
_unique_models: dict[str, Model] = {}  # Unique model.id -> Model (no duplicates)


async def _finish_read_transaction(session: AsyncSession) -> None:
    """Release a read transaction without assuming a particular session mock."""
    commit_result = session.commit()
    if inspect.isawaitable(commit_result):
        await commit_result


async def _provider_config_version() -> str:
    async with create_session() as session:
        result = await session.exec(
            select(UpstreamProviderRow).order_by(col(UpstreamProviderRow.id))
        )
        rows = [row.model_dump() for row in result.all()]
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, default=str).encode()
    ).hexdigest()


async def _load_upstreams() -> None:
    global _upstreams, _upstreams_config_version
    # Read before loading: a change landing during the load then shows up as a
    # newer fingerprint on the next sync instead of being recorded as applied.
    version = await _provider_config_version()
    _upstreams = await init_upstreams()
    _upstreams_config_version = version


async def initialize_upstreams() -> None:
    """Initialize upstream providers from database during application startup."""
    async with _upstreams_lock:
        await _load_upstreams()
    logger.info(f"Initialized {len(_upstreams)} upstream providers")
    await refresh_model_maps()


async def reinitialize_upstreams() -> None:
    """Re-initialize upstream providers from database (called after admin changes)."""
    async with _upstreams_lock:
        await _load_upstreams()
    logger.info(
        "Re-initialized upstream providers from admin action",
        extra={"provider_count": len(_upstreams)},
    )
    await refresh_model_maps()


async def sync_upstreams_with_database() -> bool:
    """Rebuild the providers if their rows changed since this worker loaded them."""
    async with _upstreams_lock:
        if await _provider_config_version() == _upstreams_config_version:
            return False
        await _load_upstreams()
    logger.info(
        "Re-initialized upstream providers after a configuration change",
        extra={"provider_count": len(_upstreams)},
    )
    await refresh_model_maps()
    return True


async def sync_upstreams_periodically() -> None:
    while True:
        try:
            await asyncio.sleep(PROVIDER_SYNC_INTERVAL_SECONDS)
            await sync_upstreams_with_database()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(
                "Error syncing upstream providers",
                extra={"error": str(e), "error_type": type(e).__name__},
            )


def get_upstreams() -> list[BaseUpstreamProvider]:
    """Get the initialized upstream providers.

    Returns:
        List of upstream provider instances
    """
    return _upstreams


def get_candidates(
    model_id: str,
) -> list[tuple[Model, BaseUpstreamProvider]] | None:
    """Get the sorted (model, provider) candidate list for a model ID.

    Each provider is paired with its own model for the alias, so routing can
    forward and bill the candidate that actually serves. Version suffixes
    (e.g. ``-20251222``) are stripped as a retry when the exact ID is
    unknown, since upstreams may return a specific version of a base model
    we track.
    """
    if not model_id:
        return None

    model_id_lower = model_id.lower()
    if candidates := _provider_map.get(model_id_lower):
        return candidates

    base_model_id = re.sub(r"-\d{8}$", "", model_id_lower)
    if base_model_id != model_id_lower:
        if candidates := _provider_map.get(base_model_id):
            return candidates

    return None


def _first_affordable_candidate_index(
    candidates: list[tuple[Model, BaseUpstreamProvider, int, dict[str, Any]]],
    available_msats: int,
) -> int:
    """Preserve routing order while skipping candidates the caller cannot fund."""
    return next(
        (
            index
            for index, (_, _, reservation_msats, _) in enumerate(candidates)
            if reservation_msats <= available_msats
        ),
        0,
    )


def _model_ids_match(requested: str, selected: str) -> bool:
    if requested.lower() == selected.lower():
        return True
    return public_model_id(requested).lower() == public_model_id(selected).lower()


def _candidate_for_selector(
    selector: ModelPathSelector,
    candidates: list[tuple[Model, BaseUpstreamProvider]],
) -> tuple[Model, BaseUpstreamProvider] | None:
    """Resolve a route selector to one candidate.

    ``candidates`` is ranked by cost, so the first URL match is the cheapest
    provider configured against that URL. A selector still carrying a legacy
    ``provider-id`` keeps pinning that exact provider instead.
    """
    for model_obj, upstream in candidates:
        if public_provider_url(upstream.base_url) != selector.base_url:
            continue
        if selector.provider_id is not None and upstream.db_id != selector.provider_id:
            continue
        return model_obj, upstream
    return None


_TEXT_GENERATION_PATHS = frozenset(
    {"chat/completions", "completions", "responses", "messages"}
)


def _image_only(model: Model) -> bool:
    outputs = model.architecture.output_modalities
    return "image" in outputs and "text" not in outputs


def _price_image_candidate(
    body: dict,
    model: Model,
    upstream: BaseUpstreamProvider,
    path: str,
) -> tuple[Model, BaseUpstreamProvider] | str:
    """The candidate priced for an image request, or why it cannot be.

    OpenRouter serves a model from several endpoints at different prices, so
    the request is quoted on one endpoint and pinned there. A quote above the
    node's per-request budget is refused like one that cannot be bounded.
    """
    try:
        body = upstream.normalize_image_request_body(path, body)
        requested_image_count(body)
        upstream.check_image_request(body, model)
        if is_openrouter_base_url(upstream.base_url):
            model = quote_image_endpoint(body, model, path)
    except ImageRequestRefused as refused:
        return str(refused)
    reserved = image_reservation_msats(body, model, path)
    if reserved is None:
        return f"Model '{model.id}' cannot be priced for this request on this node"
    budget = settings.image_max_request_usd
    if budget > 0:
        try:
            reserved_usd = reserved / 1000 * sats_usd_price()
        except ValueError:
            return "Image requests cannot be priced until the exchange rate is known"
        if reserved_usd > budget:
            return "Image quote exceeds the node's per-request budget"
    return model, upstream


async def _price_pinned_endpoint(
    session: AsyncSession,
    selector: ModelPathSelector,
    model_obj: Model,
    upstream: BaseUpstreamProvider,
) -> Model:
    """Reprice ``model_obj`` with the pinned endpoint's own rates.

    An OpenRouter endpoint can cost more than the model's default listing, and
    ``/v1/models/paths`` quotes that endpoint's price, so the reservation and
    token billing must use it too. Without a stored path row or a sats price
    the request keeps the model's default pricing.
    """
    from .payment import price as price_module

    sats_to_usd = price_module.SATS_USD_PRICE
    if upstream.db_id is None or not sats_to_usd:
        return model_obj
    rows = (
        await session.exec(
            select(ModelPathRow).where(
                ModelPathRow.upstream_provider_id == upstream.db_id,
                ModelPathRow.endpoint_tag == selector.endpoint_tag,
            )
        )
    ).all()
    row = next(
        (r for r in rows if _model_ids_match(r.model_id, selector.model_id)), None
    )
    if row is None:
        logger.warning(
            "No stored path for pinned endpoint; billing the model's default pricing",
            extra={"model": selector.model_id, "endpoint": selector.endpoint_tag},
        )
        return model_obj
    return apply_model_path_pricing(model_obj, row, upstream.provider_fee, sats_to_usd)


def get_model_instance(model_id: str) -> Model | None:
    """Get the best-ranked Model instance for a model ID."""
    candidates = get_candidates(model_id)
    return candidates[0][0] if candidates else None


def get_provider_for_model(model_id: str) -> list[BaseUpstreamProvider] | None:
    """Get the sorted UpstreamProvider list for a model ID."""
    candidates = get_candidates(model_id)
    return [provider for _, provider in candidates] if candidates else None


def get_unique_models() -> list[Model]:
    """Get list of unique models (no duplicates from aliases)."""
    return list(_unique_models.values())


def _is_tinfoil_attestation_path(path: str) -> bool:
    """Return True for exact Tinfoil attestation routes, with optional slash."""
    return path in {
        "attestation",
        "attestation/",
        "tee/attestation",
        "tee/attestation/",
    }


def _select_unauthenticated_get_upstreams(
    path: str, upstreams: list[BaseUpstreamProvider]
) -> list[BaseUpstreamProvider]:
    """Select upstream candidates for unauthenticated GET bypass paths.

    Tinfoil attestation endpoints are provider-specific. Trying every enabled
    upstream can return an unrelated provider's 404 before Tinfoil is reached,
    so route those paths only to Tinfoil providers.
    """
    if _is_tinfoil_attestation_path(path):
        return [
            upstream
            for upstream in upstreams
            if getattr(upstream, "provider_type", None) == "tinfoil"
        ]
    return upstreams


def _model_maps_refresh_interval_seconds() -> float:
    """Current model-maps interval, re-read every loop so changes apply live.

    A non-positive interval, or a false ``enable_model_maps_refresh``, disables
    the loop by returning 0.
    """
    if not getattr(settings, "enable_model_maps_refresh", True):
        return 0.0
    try:
        return float(getattr(settings, "model_maps_refresh_interval_seconds", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


async def refresh_model_maps() -> None:
    """Refresh global model and provider maps using the cost-based algorithm."""
    from sqlalchemy.orm import selectinload

    global _provider_map, _unique_models

    async with create_session() as session:
        # Fetch all providers with their models in a single logical operation
        query = select(UpstreamProviderRow).options(
            selectinload(UpstreamProviderRow.models)  # type: ignore
        )
        result = await session.exec(query)
        provider_rows = result.all()

    overrides_by_key: dict[tuple[str, int], tuple[ModelRow, float]] = {}
    disabled_model_keys: set[tuple[str, int]] = set()

    for provider in provider_rows:
        if not provider.enabled:
            continue
        for model in provider.models:
            model_key = (model.id.lower(), model.upstream_provider_id)
            if model.enabled:
                overrides_by_key[model_key] = (model, provider.provider_fee)
            else:
                disabled_model_keys.add(model_key)

    _, _provider_map, _unique_models = create_model_mappings(
        upstreams=_upstreams,
        overrides_by_key=overrides_by_key,
        disabled_model_keys=disabled_model_keys,
    )

    # Keep model-path discovery in sync with admin mutations: disabling or
    # deleting a provider must stop advertising its paths immediately rather
    # than after the next timed refresh.
    from .upstream.model_paths import prune_model_paths_for_inactive_providers

    try:
        await prune_model_paths_for_inactive_providers()
    except Exception as e:  # noqa: BLE001 - discovery sync must not break routing
        logger.warning(
            "Failed to prune model paths for inactive providers",
            extra={"error": str(e), "error_type": type(e).__name__},
        )


async def refresh_model_maps_periodically() -> None:
    """Background task keeping the routing maps in sync with their sources.

    Interval and kill switch are re-read every iteration. Admin edits refresh
    only the serving worker and the 5s upstream sync ignores ``ModelRow``
    edits, so this loop (or a pricing or catalog refresh that re-prices models)
    carries them to sibling workers. Up to 10% jitter keeps workers from rebuilding in lockstep.
    """
    _DISABLED_POLL_SECONDS = 60.0

    while True:
        interval = _model_maps_refresh_interval_seconds()
        if interval <= 0:
            try:
                await asyncio.sleep(_DISABLED_POLL_SECONDS)
            except asyncio.CancelledError:
                break
            continue

        try:
            await asyncio.sleep(interval + random.uniform(0, max(0.0, interval * 0.1)))
            await refresh_model_maps()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(
                "Error refreshing model maps",
                extra={"error": str(e), "error_type": type(e).__name__},
            )


# Canonical endpoints this proxy will forward, keyed by the path with any
# leading "v1/" and trailing slash removed, mapped to the methods allowed on
# each. The provider credential is attached during forwarding, so endpoint
# permission has to come from this table rather than from the client-supplied
# path: an upstream's key-management, organization, or billing routes live
# under the same origin and must never be reachable through the proxy.
#
# Keep this table mirrored in the routstrd-remote auth proxy, which
# re-implements it as ``AuthProxy.INFERENCE_ENDPOINTS`` in ``src/proxy.ts`` to
# decide which routes a client API key may reach. That copy is method-aware and
# carries every entry here except ``attestation`` and ``tee/attestation``, which
# are forwarded unauthenticated (see ``_select_unauthenticated_get_upstreams``)
# and are therefore out of scope for a client-key capability list. ``models`` is
# listed there for parity even though it is also a public path. Adding,
# removing or changing a method here without updating it silently widens or
# narrows what client keys can call.
_ALLOWED_ENDPOINTS: dict[str, frozenset[str]] = {
    "chat/completions": frozenset({"POST"}),
    "completions": frozenset({"POST"}),
    "responses": frozenset({"POST"}),
    "messages": frozenset({"POST"}),
    # Anthropic token-counting subroute; the proxy's allowlist is exact, so the
    # "messages" entry above does not carry it. Clients (Claude Code, the
    # Anthropic SDKs) call it before every request.
    "messages/count_tokens": frozenset({"POST"}),
    "embeddings": frozenset({"POST"}),
    # TypeSafe System One decision endpoint: POST {state, model, questions}
    # -> {answers, usage}. Non-streaming, JSON in/out; billed from the
    # response's usage exactly like embeddings.
    "systemone": frozenset({"POST"}),
    "decisions": frozenset({"POST"}),
    # Image generation: the OpenAI images API plus Venice's native routes,
    # billed per image by ``handle_image_generation``. Bodies must be JSON;
    # multipart uploads to edits/variations are refused before routing.
    "images/generations": frozenset({"POST"}),
    "images/edits": frozenset({"POST"}),
    "images/variations": frozenset({"POST"}),
    "image/generate": frozenset({"POST"}),
    "image/edit": frozenset({"POST"}),
    "image/inpaint": frozenset({"POST"}),
    "image/upscale": frozenset({"POST"}),
    "models": frozenset({"GET"}),
    "attestation": frozenset({"GET"}),
    "tee/attestation": frozenset({"GET"}),
    "tee/signature": frozenset({"GET"}),
}

_ALLOWED_METHODS = frozenset({"GET", "POST"})


def _canonical_api_path(path: str) -> str:
    """Reduce a request path to its allowlist key.

    OpenAI-style clients reach the same endpoint with or without the ``v1/``
    prefix and with or without a trailing slash, so both spellings collapse to
    one key. Callers must screen the path with
    :func:`_is_ambiguously_spelled_path` first — this function assumes the path
    has no dot segments, empty segments, or encoded separators left to resolve.
    """
    core = path[:-1] if path.endswith("/") else path
    if core.startswith("v1/"):
        core = core[len("v1/") :]
    return core


_DECISION_ROUTE = "systemone"


def _route_accepts_model(path: str, model: Model) -> bool:
    """Confine decision models to ``systemone``.

    Unmarked models pass everywhere: OpenRouter and mixed upstreams list Jev as
    ``text``.
    """
    if not is_decision_model(model):
        return True
    return _canonical_api_path(path) == _DECISION_ROUTE


def _parse_extra_allowed_endpoints(raw: str) -> dict[str, frozenset[str]]:
    """Parse operator-configured additions to the endpoint allowlist.

    Deployments whose provider exposes an endpoint outside the canonical set
    opt in explicitly with ``PROXY_EXTRA_ALLOWED_PATHS``, a comma-separated
    list of ``METHOD:path`` pairs (e.g. ``POST:v1/rerank,GET:batches``). Every
    entry must name one concrete method and one unambiguous path; wildcards
    and bare prefixes are deliberately unsupported, so widening the proxy's
    reach is always a per-endpoint decision. Malformed entries are dropped
    with a warning rather than silently widening or narrowing the surface.
    """
    extra: dict[str, frozenset[str]] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        method, separator, endpoint = entry.partition(":")
        method = method.strip().upper()
        endpoint = endpoint.strip()
        if not separator or method not in _ALLOWED_METHODS or not endpoint:
            logger.warning(
                "Ignoring malformed PROXY_EXTRA_ALLOWED_PATHS entry",
                extra={"entry": entry},
            )
            continue
        if _is_ambiguously_spelled_path(endpoint):
            logger.warning(
                "Ignoring ambiguously spelled PROXY_EXTRA_ALLOWED_PATHS entry",
                extra={"entry": entry},
            )
            continue
        if any(character in endpoint for character in "*?["):
            # Refuse glob syntax outright. Kept as a literal endpoint name it
            # would never match a real request, so the operator would think
            # they had widened the proxy when they had not.
            logger.warning(
                "Ignoring wildcard PROXY_EXTRA_ALLOWED_PATHS entry; "
                "list each endpoint explicitly",
                extra={"entry": entry},
            )
            continue
        key = _canonical_api_path(endpoint)
        extra[key] = extra.get(key, frozenset()) | {method}
    return extra


def _is_ambiguously_spelled_path(path: str) -> bool:
    """Reject paths whose spelling could resolve somewhere the allowlist did not.

    ``{path:path}`` arrives percent-decoded, so a client that sent ``%2e%2e`` or
    ``%2f`` shows up here as ``..`` / ``/``. Dot segments, backslashes, duplicate
    or leading separators, NUL bytes, and any residual encoded separator are
    treated as unsafe: they let a caller walk off the canonical API surface (and
    onto a sensitive upstream endpoint) even though the literal prefix check
    would pass. Reject rather than trying to rewrite the path.
    """
    if not path or path != path.strip() or path.startswith("/"):
        return True
    if "\x00" in path or "\\" in path:
        return True
    # A single trailing slash is canonical (e.g. "attestation/"); ignore it,
    # then no remaining segment may be empty (covers "//") or a dot segment.
    core = path[:-1] if path.endswith("/") else path
    if any(segment in ("", ".", "..") for segment in core.split("/")):
        return True
    lowered = path.lower()
    return "%2e" in lowered or "%2f" in lowered or "%5c" in lowered


_EXTRA_ALLOWED_ENDPOINTS = _parse_extra_allowed_endpoints(
    settings.proxy_extra_allowed_paths
)


def _allowed_methods_for(endpoint: str) -> frozenset[str]:
    """Return the methods allowed on a canonical endpoint, empty if unknown."""
    methods = _ALLOWED_ENDPOINTS.get(endpoint, frozenset())
    methods |= _EXTRA_ALLOWED_ENDPOINTS.get(endpoint, frozenset())
    return methods


def _forwarding_allowed(path: str, method: str) -> bool:
    """Gate which method/path pairs may reach an upstream at all.

    The provider credential is attached during forwarding, so an unknown
    endpoint must never be forwarded on the caller's say-so. The path is
    reduced to its canonical form and looked up in the endpoint table; there is
    no prefix match, so a known prefix no longer carries an unknown endpoint
    (``v1/organization/api_keys`` is rejected even though ``v1/`` is familiar).

    EHBP requests are gated by the same table. Their body is opaque to the
    proxy, which is a reason to constrain the destination more tightly, not to
    trust the caller's path: the encrypted contract covers the body, never the
    endpoint the credential is spent against.
    """
    if method not in _ALLOWED_METHODS:
        return False
    return method in _allowed_methods_for(_canonical_api_path(path))


# Gateway conditions a retry usually clears. 500 is excluded: as likely to be a
# deterministic rejection that fails identically on the next attempt.
_RETRYABLE_UPSTREAM_5XX = frozenset({502, 503, 504})
_UPSTREAM_5XX_RETRY_BACKOFF_SECONDS = 0.5


def _correct_rejected_request(
    request_body: bytes,
    error_message: str,
    already_stripped: set[str],
    request_body_dict: dict[str, Any],
    pinned_route: bool,
    upstream: BaseUpstreamProvider,
    model_id: str,
    path: str,
    model_obj: Model,
) -> Correction | None:
    """Fix a param the upstream rejected so the same upstream can be retried."""
    asks_for_modern_cap = asks_for_max_completion_tokens(
        error_message, request_body_dict
    )
    if asks_for_modern_cap:
        # Also when the client sent ``max_tokens``: the renamed body must not be
        # translated back on the retry.
        upstream.remember_max_tokens_rejection(model_obj)
    correction = correct_request(request_body, error_message, already_stripped)
    if (
        correction is None
        and asks_for_modern_cap
        and MAX_TOKENS_RENAME_LABEL not in already_stripped
        and upstream.translates_completion_cap(request_body_dict, model_obj)
    ):
        # The rejected ``max_tokens`` was this proxy's translation, so the
        # client's own body is the fix.
        correction = Correction(request_body, MAX_TOKENS_RENAME_LABEL)
    if correction is None:
        return None
    # Same-provider recovery must not relax an explicit route.
    if pinned_route:
        corrected_body = json.loads(correction.body)
        if any(
            corrected_body.get(field) != request_body_dict.get(field)
            for field in ("model", "provider")
        ):
            return None
    logger.warning(
        "Upstream %s rejected param '%s' for model=%s; "
        "correcting and retrying same upstream",
        upstream.provider_type,
        correction.label,
        model_id,
        extra={
            "provider": upstream.provider_type,
            "model": model_id,
            "stripped_param": correction.label,
            "path": path,
        },
    )
    return correction


def _counts_toward_cooldown(status_code: int) -> bool:
    """Provider faults and timeouts only — not client errors or rate limits."""
    return status_code >= 500 or status_code == UPSTREAM_ERROR_STATUS


def _upstream_response_failure(response: Response) -> bool:
    return (
        _counts_toward_cooldown(response.status_code)
        and response.headers.get(ERROR_SCOPE_HEADER) == ERROR_SCOPE_UPSTREAM
    )


def _attribute_request(
    request: Request, model_obj: Model, upstream: BaseUpstreamProvider
) -> None:
    """Attribute the completion log line to the candidate being tried.

    Uses the provider's model id rather than the requested alias, so aliases
    and cross-provider spellings resolve to the model that was forwarded.
    """
    if model_obj.id:
        request.state.model = model_obj.id
    request.state.provider = upstream.provider_type


class _BodyLimitExceeded(Exception):
    """The client body is larger than ``max_request_body_bytes``."""


async def _read_bounded_body(request: Request) -> bytes | Response:
    """Read the request body under a size and time bound.

    Returns the body, or the error response to send instead. Both bounds run
    before any authentication or DB work, so an oversized or slowly uploaded
    body cannot occupy the request for longer than the timeout.
    """
    max_bytes = settings.max_request_body_bytes
    timeout = settings.request_body_timeout_seconds

    async def read() -> bytes:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            raise _BodyLimitExceeded
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            # Chunked uploads declare no length, so the cap is enforced here.
            if len(body) > max_bytes:
                raise _BodyLimitExceeded
        return bytes(body)

    try:
        body = await asyncio.wait_for(read(), timeout)
    except _BodyLimitExceeded:
        error_type, message, status = (
            "invalid_request",
            f"Request body exceeds the {max_bytes} byte limit",
            413,
        )
    except asyncio.TimeoutError:
        error_type, message, status = (
            "timeout",
            f"Request body not received within {timeout} seconds",
            408,
        )
    else:
        # Draining the stream leaves Starlette unable to serve a second read.
        # Cache the body so later readers (EHBP forwarding, upstream stream
        # passthrough) get it instead of "Stream consumed".
        request._body = body
        return body
    return create_error_response(error_type, message, status, request=request)


@proxy_router.api_route("/{path:path}", methods=["GET", "POST"], response_model=None)
async def proxy(request: Request, path: str) -> Response | StreamingResponse:
    """Run proxy setup in a short request session, never across response streaming."""
    # Read the body before opening a session: a slow uploader must not hold a
    # DB connection while its request trickles in.
    request_body = await _read_bounded_body(request)
    if isinstance(request_body, Response):
        return request_body
    mark(request, "body_read")

    async with create_session() as session:
        try:
            return await _proxy(request, path, session, request_body)
        finally:
            # Close explicitly so a long stream cannot retain DB resources
            # while its response body is being sent.
            close_result = session.close()
            if inspect.isawaitable(close_result):
                await close_result


async def _proxy(
    request: Request, path: str, session: AsyncSession, request_body: bytes
) -> Response | StreamingResponse:
    # Screen the path before any routing decision: reject ambiguous spellings,
    # then require a known API prefix so nothing unknown is forwarded with the
    # provider credential attached.
    if _is_ambiguously_spelled_path(path):
        return build_not_found_response(request, path)

    headers = dict(request.headers)
    is_ehbp = "ehbp-encapsulated-key" in headers

    if not _forwarding_allowed(path, request.method):
        return build_not_found_response(request, path)

    metadata_path = _canonical_api_path(path)
    if (
        request.method == "GET"
        and metadata_path in {"tee/attestation", "tee/signature"}
        and ("model" in request.query_params or metadata_path == "tee/signature")
    ):
        if MODEL_PATH_HEADER in headers:
            return create_error_response(
                "unsupported_request",
                "Model paths do not apply to attestation",
                400,
                request=request,
            )
        model_id = request.query_params.get("model", "")
        venice_candidates = (
            [
                (model, upstream)
                for model, upstream in (get_candidates(model_id) or [])
                if upstream.provider_type == "venice" and upstream in _upstreams
            ]
            if model_id
            else []
        )
        if not venice_candidates:
            return create_error_response(
                "invalid_request",
                "No Venice upstream for the requested model",
                404,
                request=request,
            )
        model, upstream = venice_candidates[0]
        params = [(k, v) for k, v in request.query_params.multi_items() if k != "model"]
        params.append(("model", upstream.transform_model_name(model.id)))

        async def receive_metadata_body() -> dict[str, Any]:
            # Reusing request.receive would wait for an already-consumed body.
            return {"type": "http.request", "body": request_body, "more_body": False}

        forwarded = Request(
            {**request.scope, "query_string": urlencode(params).encode()},
            receive=receive_metadata_body,
        )
        request.state.model = model_id
        request.state.provider = upstream.provider_type
        try:
            return await upstream.forward_get_request(
                forwarded, metadata_path, upstream.prepare_headers(headers)
            )
        except UpstreamError as exc:
            return create_upstream_error_response(exc, request)

    is_responses_api = path.startswith("v1/responses") or path.startswith("responses")

    # EHBP (Encrypted HTTP Body Protocol) requests carry an Ehbp-Encapsulated-Key
    # header and a binary HPKE-sealed body. The proxy cannot parse the body to
    # extract the model id, so the SDK sends it in X-Routstr-Model. Forward the
    # raw encrypted body to the upstream's /private/ endpoint and stream the
    # encrypted response back untouched — the SDK's SecureClient decrypts it.
    if is_ehbp:
        request_body_dict = {}
        model_id = headers.get("x-routstr-model", "")
        if not model_id:
            return create_error_response(
                "invalid_request",
                "EHBP request missing X-Routstr-Model header",
                400,
                request=request,
            )
    else:
        request_body_dict = parse_request_body_json(
            request_body, path, headers.get("content-type", "")
        )
        if is_responses_api:
            model_id = extract_model_from_responses_request(request_body_dict)
        else:
            model_id = request_body_dict.get("model", "unknown")

    # Set before routing so the completion log is attributed even when the
    # request fails before an upstream is chosen (400/401/402). "unknown" is
    # the no-model sentinel, not a model.
    if isinstance(model_id, str) and model_id and model_id != "unknown":
        request.state.model = model_id

    # Exact Tinfoil attestation GET routes don't map to models — forward
    # without model/cost/auth lookups. Do not prefix-match here: paths such as
    # /attestationjunk must continue through normal authentication.
    if request.method == "GET" and _is_tinfoil_attestation_path(path):
        if MODEL_PATH_HEADER in headers:
            return create_error_response(
                "unsupported_request",
                "Model paths do not apply to attestation",
                400,
                request=request,
            )
        selected_upstreams = _select_unauthenticated_get_upstreams(path, _upstreams)
        if not selected_upstreams:
            return create_error_response(
                "upstream_error",
                "No upstream available for unauthenticated GET path",
                502,
                request=request,
            )

        last_error_response = None
        for i, upstream in enumerate(selected_upstreams):
            request.state.provider = upstream.provider_type
            try:
                headers = upstream.prepare_headers(dict(request.headers))
                response = await upstream.forward_get_request(request, path, headers)
                if (
                    response.status_code in [424, 502, 503, 429]
                    and i < len(selected_upstreams) - 1
                ):
                    logger.warning(
                        "Upstream %s returned %s for unauthenticated GET %s, trying next",
                        upstream.provider_type,
                        response.status_code,
                        path,
                    )
                    continue
                return response
            except UpstreamError as e:
                logger.warning(
                    "Upstream %s failed for unauthenticated GET %s: %s",
                    upstream.provider_type,
                    path,
                    e,
                )
                if i == len(selected_upstreams) - 1:
                    last_error_response = create_upstream_error_response(e, request)
                continue
        return last_error_response or create_error_response(
            "upstream_error",
            "All upstreams failed",
            UPSTREAM_ERROR_STATUS,
            request=request,
            code=UPSTREAM_UNAVAILABLE,
            error_scope=ERROR_SCOPE_UPSTREAM,
        )

    selector: ModelPathSelector | None = None
    if MODEL_PATH_HEADER in headers:
        selector = decode_model_path(headers[MODEL_PATH_HEADER])
        if (
            selector is None
            or sum(
                name.lower() == MODEL_PATH_HEADER for name, _ in request.headers.items()
            )
            != 1
        ):
            return create_error_response(
                "invalid_request",
                f"Malformed {MODEL_PATH_HEADER} header",
                400,
                request=request,
            )
        if not isinstance(model_id, str) or not _model_ids_match(
            model_id, selector.model_id
        ):
            return create_error_response(
                "invalid_request",
                f"{MODEL_PATH_HEADER} selects model '{selector.model_id}' but the "
                f"request asks for '{model_id}'",
                400,
                request=request,
            )
        if "models" in request_body_dict:
            return create_error_response(
                "invalid_request",
                "Model paths cannot be combined with model fallbacks",
                400,
                request=request,
            )
        model_id = selector.model_id

    candidates = get_candidates(model_id)

    if not candidates:
        return create_error_response(
            "invalid_model", f"Model '{model_id}' not found", 400, request=request
        )

    if selector is not None:
        pinned = _candidate_for_selector(selector, candidates)
        if pinned is None:
            target = (
                f"provider {selector.provider_id}"
                if selector.provider_id is not None
                else f"'{selector.base_url}'"
            )
            return create_error_response(
                "invalid_model_path",
                f"Model '{selector.model_id}' is not routable through {target}",
                404,
                request=request,
            )
        # Explicit routes must never enter cross-provider failover.
        candidates = [pinned]

        if selector.endpoint_tag:
            if (
                is_ehbp
                or not request_body_dict
                or not is_openrouter_base_url(pinned[1].base_url)
                or _canonical_api_path(path)
                not in {"chat/completions", "completions", "responses", "messages"}
                # Messages translated through LiteLLM lose the ``provider``
                # field, so only a native Messages upstream can honour the pin.
                or (
                    _canonical_api_path(path) == "messages"
                    and not pinned[1].supports_anthropic_messages
                )
            ):
                return create_error_response(
                    "unsupported_request",
                    "Endpoint pinning requires an OpenRouter completion, Responses, or Messages JSON request",
                    400,
                    request=request,
                )
            provider_options = request_body_dict.get("provider", {})
            if not isinstance(provider_options, dict):
                return create_error_response(
                    "invalid_request",
                    "provider must be an object",
                    400,
                    request=request,
                )
            request_body_dict = {
                **request_body_dict,
                "provider": {
                    **provider_options,
                    "order": [selector.endpoint_tag],
                    "allow_fallbacks": False,
                },
            }
            request_body = json.dumps(request_body_dict).encode()
            candidates = [
                (
                    await _price_pinned_endpoint(session, selector, *pinned),
                    pinned[1],
                )
            ]

    if is_ehbp:
        candidates = [
            (model, upstream)
            for model, upstream in candidates
            if upstream.supports_ehbp
        ]
        if not candidates:
            return create_error_response(
                "unsupported_request",
                f"No EHBP-capable provider found for model '{model_id}'",
                400,
                request=request,
            )

    routable = [
        (model, upstream)
        for model, upstream in candidates
        if _route_accepts_model(path, model)
    ]
    if not routable:
        return create_error_response(
            "unsupported_request",
            f"Model '{model_id}' is a decision model; call it on /v1/{_DECISION_ROUTE}",
            400,
            request=request,
        )
    candidates = routable

    if _canonical_api_path(path) == "decisions":
        candidates = [
            (model, upstream)
            for model, upstream in candidates
            if upstream.supports_decisions
        ]
        if not candidates:
            return create_error_response(
                "unsupported_request",
                f"No Decisions-capable provider found for model '{model_id}'",
                400,
                request=request,
            )

    single_dispatch = is_image_generation_path(path)
    if _canonical_api_path(path) in _TEXT_GENERATION_PATHS:
        # An image-only model has no token price, so a text route would serve
        # its generations free. It is refused whatever its capabilities say.
        candidates = [
            (model, upstream)
            for model, upstream in candidates
            if not _image_only(model)
        ]
        if not candidates:
            return create_error_response(
                "unsupported_request",
                f"Model '{model_id}' requires the images API",
                400,
                request=request,
            )
    if single_dispatch:
        # Settlement buffers the whole response and bills the images it counts,
        # so a stream would be billed as one image whatever it carried.
        if request_body_dict.get("stream"):
            return create_error_response(
                "unsupported_request",
                "Streaming is not supported for image generation",
                400,
                request=request,
            )
        priced_candidates: list[tuple[Model, BaseUpstreamProvider]] = []
        refusals: list[str] = []
        for model, upstream in candidates:
            priced = _price_image_candidate(request_body_dict, model, upstream, path)
            if isinstance(priced, str):
                refusals.append(priced)
            else:
                priced_candidates.append(priced)
        candidates = priced_candidates
        if not candidates:
            return create_error_response(
                "unsupported_request",
                refusals[0]
                if refusals
                else f"Model '{model_id}' cannot be priced for this request on this node",
                400,
                request=request,
            )

    # A provider that just failed this model repeatedly is skipped while some
    # other candidate can serve it. An explicit route is never rerouted.
    if selector is None:
        healthy = [
            candidate
            for candidate in candidates
            if not is_cooling_down(
                provider_identity(candidate[1]),
                candidate_model_identity(candidate[0], model_id),
            )
        ]
        if healthy:
            candidates = healthy

    if single_dispatch:
        # A generation is a purchase. Once dispatched, an ambiguous failure
        # (lost response, timeout, gateway error) is no proof the upstream did
        # not charge for it, so no second provider is tried and no 5xx is
        # re-sent: one candidate, one POST, settle or refund.
        candidates = candidates[:1]
        normalized_body = candidates[0][1].normalize_image_request_body(
            path, request_body_dict
        )
        if normalized_body is not request_body_dict:
            request_body_dict = normalized_body
            request_body = json.dumps(normalized_body).encode()

    # Price every candidate for this request, but preserve the catalog's routing
    # order whenever the caller can fund its preferred candidate. A lower-ranked
    # candidate only moves to the front to avoid a false insufficient-balance
    # rejection.
    request_priced_candidates: list[
        tuple[Model, BaseUpstreamProvider, int, dict[str, Any]]
    ] = []
    request_estimates = RequestBodyEstimateCache(request_body_dict)
    for candidate_model, candidate_upstream in candidates:
        candidate_envelope = await get_max_cost_for_model(
            model=model_id, session=session, model_obj=candidate_model
        )
        candidate_pricing = build_pricing_trail(candidate_model, candidate_envelope)
        with use_request_body_estimates(request_estimates):
            candidate_reservation = await calculate_discounted_max_cost(
                candidate_envelope,
                request_body_dict,
                model_obj=candidate_model,
                path=path,
                pricing_trail=candidate_pricing,
                upstream=candidate_upstream,
            )
        request_priced_candidates.append(
            (
                candidate_model,
                candidate_upstream,
                candidate_reservation,
                candidate_pricing,
            )
        )

    minimum_candidate = min(
        request_priced_candidates, key=lambda candidate: candidate[2]
    )
    _, _, minimum_reservation, minimum_pricing = minimum_candidate
    x_cashu = headers.get("x-cashu", None)
    auth = headers.get("authorization", None)
    key: ApiKey | None = None

    if x_cashu:
        token_balance_msats = check_token_balance(
            headers,
            request_body_dict,
            minimum_reservation,
            pricing=minimum_pricing,
        )
        if isinstance(token_balance_msats, int):
            affordable_index = _first_affordable_candidate_index(
                request_priced_candidates, token_balance_msats
            )
            request_priced_candidates = request_priced_candidates[affordable_index:]
    elif auth:
        key = await get_bearer_token_key(
            headers,
            path,
            session,
            auth,
            minimum_reservation,
            model_id,
            pricing=minimum_pricing,
        )
        mark(request, "auth")
        if isinstance(key.total_balance, int):
            affordable_index = _first_affordable_candidate_index(
                request_priced_candidates, key.total_balance
            )
            request_priced_candidates = request_priced_candidates[affordable_index:]
    else:
        check_token_balance(
            headers,
            request_body_dict,
            minimum_reservation,
            pricing=minimum_pricing,
        )

    candidates = [
        (model, upstream) for model, upstream, _, _ in request_priced_candidates
    ]
    model_obj, _, max_cost_for_model, pricing_trail = request_priced_candidates[0]

    if x_cashu:
        last_error = None
        cheapest_unaffordable: tuple[int, dict[str, Any]] | None = None
        for i, (model_obj, upstream) in enumerate(candidates):
            _, _, candidate_max, candidate_pricing = request_priced_candidates[i]
            # Handlers redeem the token only once a candidate is tried, so a
            # fallback skipped here leaves the caller's token unspent.
            if (
                isinstance(token_balance_msats, int)
                and candidate_max > token_balance_msats
            ):
                if (
                    cheapest_unaffordable is None
                    or candidate_max < cheapest_unaffordable[0]
                ):
                    cheapest_unaffordable = (candidate_max, candidate_pricing)
                continue
            _attribute_request(request, model_obj, upstream)
            try:
                if is_ehbp:
                    if not upstream.supports_ehbp:
                        logger.warning(
                            "Upstream %s does not support EHBP for model=%s",
                            upstream.provider_type,
                            model_id,
                        )
                        continue
                    response = await forward_ehbp_x_cashu_request(
                        request=request,
                        x_cashu_token=x_cashu,
                        path=path,
                        max_cost_for_model=candidate_max,
                        model_obj=model_obj,
                        upstream=upstream,
                    )
                elif is_responses_api:
                    response = await upstream.handle_x_cashu_responses(
                        request,
                        x_cashu,
                        path,
                        candidate_max,
                        model_obj,
                        request_body=request_body,
                    )
                else:
                    response = await upstream.handle_x_cashu(
                        request,
                        x_cashu,
                        path,
                        candidate_max,
                        model_obj,
                        request_body=request_body,
                    )
                if _upstream_response_failure(response):
                    record_failure(
                        provider_identity(upstream),
                        candidate_model_identity(model_obj, model_id),
                    )
                return response
            except UpstreamError as e:
                logger.warning(
                    "Upstream %s failed (x-cashu) for model=%s: %s",
                    upstream.provider_type,
                    model_id,
                    e,
                    extra={
                        "provider": upstream.provider_type,
                        "model": model_id,
                        "status_code": e.status_code,
                    },
                )
                if e.scope == ERROR_SCOPE_UPSTREAM and _counts_toward_cooldown(
                    e.status_code
                ):
                    record_failure(
                        provider_identity(upstream),
                        candidate_model_identity(model_obj, model_id),
                    )
                if i == len(candidates) - 1:
                    last_error = e
                continue

        if last_error is not None:
            return create_upstream_error_response(last_error, request)
        if cheapest_unaffordable is not None:
            unaffordable_max, unaffordable_pricing = cheapest_unaffordable
            check_token_balance(
                headers,
                request_body_dict,
                unaffordable_max,
                pricing=unaffordable_pricing,
            )
        return create_error_response(
            "upstream_error",
            "All upstreams failed",
            UPSTREAM_ERROR_STATUS,
            request=request,
            code=UPSTREAM_UNAVAILABLE,
            error_scope=ERROR_SCOPE_UPSTREAM,
        )

    elif auth:
        assert key is not None

    else:
        if request.method not in ["GET"]:
            raise HTTPException(
                status_code=401,
                detail={
                    "error": {"type": "invalid_request_error", "code": "unauthorized"}
                },
            )

        logger.debug("Processing unauthenticated GET request", extra={"path": path})

        last_error_response = None
        for i, (model_obj, upstream) in enumerate(candidates):
            _attribute_request(request, model_obj, upstream)
            try:
                headers = upstream.prepare_headers(dict(request.headers))
                response = await upstream.forward_get_request(request, path, headers)

                if (
                    response.status_code in [424, 502, 503, 429]
                    and i < len(candidates) - 1
                ):
                    error_message = ""
                    try:
                        if hasattr(response, "body"):
                            body_bytes = response.body
                            data = json.loads(body_bytes)
                            if "error" in data:
                                error_data = data["error"]
                                if isinstance(error_data, dict):
                                    error_message = error_data.get("message", "")
                                elif isinstance(error_data, str):
                                    error_message = error_data
                    except Exception:
                        pass

                    await upstream.on_upstream_error_redirect(
                        response.status_code, error_message
                    )

                    logger.warning(
                        f"Upstream {upstream.provider_type} returned {response.status_code} (GET), trying next provider",
                        extra={
                            "status_code": response.status_code,
                            "upstream": upstream.provider_type,
                        },
                    )
                    continue
                return response
            except UpstreamError as e:
                logger.warning(f"Upstream {upstream.provider_type} failed (GET): {e}")
                if i == len(candidates) - 1:
                    last_error_response = create_upstream_error_response(e, request)
                continue
        return last_error_response or create_error_response(
            "upstream_error",
            "All upstreams failed",
            UPSTREAM_ERROR_STATUS,
            request=request,
            code=UPSTREAM_UNAVAILABLE,
            error_scope=ERROR_SCOPE_UPSTREAM,
        )

    reservation_snapshot: ReservationSnapshot | None = None
    if is_ehbp or request_body_dict:
        reservation_snapshot = await pay_for_request(
            key, max_cost_for_model, session, model=model_id, pricing=pricing_trail
        )
        # pay_for_request refreshes the key after committing the reservation.
        # End that read transaction before waiting on upstream response headers.
        await _finish_read_transaction(session)

    # A correction is local to the upstream that rejected the param: each
    # candidate starts from the client's body, so a fallback that supports the
    # param still receives it. ``already_stripped`` bounds the retries per
    # candidate.
    original_request_body = request_body

    for i, (model_obj, upstream) in enumerate(candidates):
        request_body = original_request_body
        already_stripped: set[str] = set()
        if i > 0 and request_body_dict:
            # The reservation was sized to the previous candidate's envelope;
            # settlement bills the serving candidate, so a pricier fallback
            # must be re-reserved at its own max cost before it is tried. A
            # candidate whose envelope the key cannot cover is rejected, just
            # as it would be had it been ranked first.
            candidate_max = request_priced_candidates[i][2]
            candidate_pricing = request_priced_candidates[i][3]
            if candidate_max > max_cost_for_model:
                await revert_pay_for_request(
                    key, session, max_cost_for_model, reservation_snapshot
                )
                try:
                    reservation_snapshot = await pay_for_request(
                        key,
                        candidate_max,
                        session,
                        model=model_id,
                        pricing=candidate_pricing,
                    )
                except HTTPException:
                    if i == len(candidates) - 1:
                        raise
                    reservation_snapshot = await pay_for_request(
                        key,
                        max_cost_for_model,
                        session,
                        model=model_id,
                        pricing=pricing_trail,
                    )
                    await _finish_read_transaction(session)
                    continue
                await _finish_read_transaction(session)
                max_cost_for_model = candidate_max
                pricing_trail = candidate_pricing

        # Only once the candidate is actually tried: a fallback skipped for its
        # reservation must not take over the last attempted upstream's line.
        _attribute_request(request, model_obj, upstream)
        retries_left = 0 if single_dispatch else settings.upstream_5xx_retry_attempts
        retry_index = 0
        headers = upstream.prepare_headers(dict(request.headers))

        try:
            while True:
                try:
                    if is_ehbp:
                        if not upstream.supports_ehbp:
                            logger.warning(
                                "Upstream %s does not support EHBP for model=%s",
                                upstream.provider_type,
                                model_id,
                            )
                            raise UpstreamError(
                                f"Provider {upstream.provider_type} does not support EHBP",
                                status_code=400,
                            )
                        response = await forward_ehbp_request(
                            request=request,
                            path=path,
                            headers=headers,
                            request_body=request_body,
                            upstream=upstream,
                            key=key,
                            max_cost_for_model=max_cost_for_model,
                            session=session,
                            model_obj=model_obj,
                            reservation_snapshot=reservation_snapshot,
                        )
                    elif is_responses_api:
                        response = await upstream.forward_responses_request(
                            request,
                            path,
                            headers,
                            request_body,
                            key,
                            max_cost_for_model,
                            session,
                            model_obj,
                            reservation_snapshot,
                        )
                    else:
                        response = await upstream.forward_request(
                            request,
                            path,
                            headers,
                            request_body,
                            key,
                            max_cost_for_model,
                            session,
                            model_obj,
                            reservation_snapshot,
                        )
                except UpstreamError as e:
                    # Some upstreams report a rejected param as a 5xx. Fix the
                    # body before retrying, or the retry fails the same way.
                    if e.from_upstream_response and e.upstream_body and not is_ehbp:
                        correction = _correct_rejected_request(
                            request_body,
                            error_message_from_body(e.upstream_body),
                            already_stripped,
                            request_body_dict,
                            selector is not None,
                            upstream,
                            model_id,
                            path,
                            model_obj,
                        )
                        if correction is not None:
                            request_body = correction.body
                            already_stripped.add(correction.label)
                            continue
                    # Only a gateway status the upstream itself answered with:
                    # re-sending the buffered body cannot double-bill. A 502 this
                    # proxy invented for a transport error or timeout is not
                    # retried — that request may already be running upstream.
                    if (
                        e.from_upstream_response
                        and e.status_code in _RETRYABLE_UPSTREAM_5XX
                        and retries_left > 0
                    ):
                        retries_left -= 1
                        retry_index += 1
                        logger.warning(
                            "Upstream %s returned %s for model=%s; retrying same "
                            "upstream (attempt %s, %s retries left)",
                            upstream.provider_type,
                            e.status_code,
                            model_id,
                            retry_index + 1,
                            retries_left,
                            extra={
                                "provider": upstream.provider_type,
                                "model": model_id,
                                "status_code": e.status_code,
                                "path": path,
                                "retries_left": retries_left,
                            },
                        )
                        await asyncio.sleep(
                            _UPSTREAM_5XX_RETRY_BACKOFF_SECONDS * retry_index
                        )
                        continue
                    # Let the outer UpstreamError handler manage failover/revert
                    raise
                except Exception as e:
                    # Unexpected error (not an upstream failure) — revert and propagate
                    logger.error(
                        "Unexpected error in upstream request, reverting payment",
                        extra={
                            "error": str(e),
                            "error_type": type(e).__name__,
                            "path": path,
                            "key_hash": key.hashed_key[:8] + "...",
                            "max_cost_for_model": max_cost_for_model,
                        },
                    )
                    await revert_pay_for_request(
                        key, session, max_cost_for_model, reservation_snapshot
                    )
                    raise

                # Same-provider recovery must not relax an explicit route, and
                # must not re-send an image request the reservation priced as
                # sent.
                if response.status_code == 400 and not is_ehbp and not single_dispatch:
                    correction = _correct_rejected_request(
                        request_body,
                        extract_error_message(response),
                        already_stripped,
                        request_body_dict,
                        selector is not None,
                        upstream,
                        model_id,
                        path,
                        model_obj,
                    )
                    if correction is not None:
                        request_body = correction.body
                        already_stripped.add(correction.label)
                        continue
                break

            if response.status_code != 200:
                if _upstream_response_failure(response):
                    record_failure(
                        provider_identity(upstream),
                        candidate_model_identity(model_obj, model_id),
                    )
                # 424 is an upstream failure re-reported by error_scope.
                # 502/503 are upstream errors, 429 rate limits.
                should_retry = response.status_code in [
                    424,
                    502,
                    503,
                    429,
                    400,
                    401,
                    403,
                    404,
                ] or (
                    response.status_code == 402
                    and response.headers.get(ERROR_SCOPE_HEADER) == ERROR_SCOPE_UPSTREAM
                )
                if should_retry and i < len(candidates) - 1:
                    error_message = ""
                    try:
                        if hasattr(response, "body"):
                            body_bytes = response.body
                            data = json.loads(body_bytes)
                            if "error" in data:
                                error_data = data["error"]
                                if isinstance(error_data, dict):
                                    error_message = error_data.get("message", "")
                                elif isinstance(error_data, str):
                                    error_message = error_data
                    except Exception:
                        pass

                    await upstream.on_upstream_error_redirect(
                        response.status_code, error_message
                    )

                    logger.warning(
                        "Upstream %s returned %s for model=%s, trying next provider",
                        upstream.provider_type,
                        response.status_code,
                        model_id,
                        extra={
                            "status_code": response.status_code,
                            "provider": upstream.provider_type,
                            "model": model_id,
                        },
                    )
                    continue

                # 4xx error (user error), or other non-retryable error, or last provider failed
                await revert_pay_for_request(
                    key, session, max_cost_for_model, reservation_snapshot
                )
                logger.warning(
                    "Upstream request failed, revert payment "
                    "(provider=%s model=%s status=%s path=%s)",
                    upstream.provider_type,
                    model_id,
                    response.status_code,
                    path,
                    extra={
                        "status_code": response.status_code,
                        "path": path,
                        "provider": upstream.provider_type,
                        "model": model_id,
                        "key_hash": key.hashed_key[:8] + "...",
                        "key_balance": key.balance,
                        "max_cost_for_model": max_cost_for_model,
                    },
                )
                return response

            return response

        except asyncio.CancelledError:
            logger.warning(
                "Client disconnected mid-request, reverting reservation",
                extra={
                    "path": path,
                    "model": model_id,
                    "key_hash": key.hashed_key[:8] + "...",
                    "max_cost_for_model": max_cost_for_model,
                },
            )
            # The cancellation has been caught, so complete exact cleanup in
            # this task before the request-scoped session can be torn down.
            await revert_pay_for_request(
                key, session, max_cost_for_model, reservation_snapshot
            )
            raise

        except UpstreamError as e:
            if e.scope == ERROR_SCOPE_UPSTREAM and _counts_toward_cooldown(
                e.status_code
            ):
                record_failure(
                    provider_identity(upstream),
                    candidate_model_identity(model_obj, model_id),
                )
            logger.warning(
                "Upstream %s failed for model=%s: %s",
                upstream.provider_type,
                model_id,
                e,
                extra={
                    "provider": upstream.provider_type,
                    "model": model_id,
                    "status_code": e.status_code,
                    "retry": i < len(candidates) - 1,
                },
            )

            # If this was the last provider
            if i == len(candidates) - 1:
                await revert_pay_for_request(
                    key, session, max_cost_for_model, reservation_snapshot
                )
                if isinstance(e, EhbpEncryptedUpstreamError):
                    # The enclave encrypted its error body end-to-end. Only the
                    # EHBP client can decrypt it, so relay the enclave reply
                    # verbatim; a proxy envelope would hand the caller
                    # ciphertext instead of the provider's actual error.
                    return e.response
                return create_upstream_error_response(e, request)

            # Otherwise loop continues to next provider
            continue

    # Should not be reached given logic above
    return create_error_response(
        "upstream_error",
        "All upstreams failed",
        UPSTREAM_ERROR_STATUS,
        request=request,
        code=UPSTREAM_UNAVAILABLE,
        error_scope=ERROR_SCOPE_UPSTREAM,
    )


async def get_bearer_token_key(
    headers: dict,
    path: str,
    session: AsyncSession,
    auth: str,
    min_cost: int = 0,
    model_id: str = "unknown",
    *,
    pricing: dict | None = None,
) -> ApiKey:
    """Handle bearer token authentication proxy requests."""
    parts = auth.split()
    bearer_key = parts[1] if len(parts) > 1 and parts[0].lower() == "bearer" else ""
    refund_address = headers.get("Refund-LNURL", None)
    key_expiry_time = headers.get("Key-Expiry-Time", None)

    logger.debug(
        "Processing bearer token",
        extra={
            "path": path,
            "has_refund_address": bool(refund_address),
            "has_expiry_time": bool(key_expiry_time),
            "bearer_key_preview": bearer_key[:20] + "..."
            if len(bearer_key) > 20
            else bearer_key,
            "min_cost": min_cost,
        },
    )

    # Validate key_expiry_time header
    if key_expiry_time:
        try:
            key_expiry_time = int(key_expiry_time)  # type: ignore
            logger.debug(
                "Key expiry time validated",
                extra={"expiry_time": key_expiry_time, "path": path},
            )
        except ValueError:
            logger.error(
                "Invalid Key-Expiry-Time header",
                extra={"key_expiry_time": key_expiry_time, "path": path},
            )
            raise HTTPException(
                status_code=400,
                detail="Invalid Key-Expiry-Time: must be a valid Unix timestamp",
            )
        if not refund_address:
            logger.error(
                "Missing Refund-LNURL header with Key-Expiry-Time",
                extra={"path": path, "expiry_time": key_expiry_time},
            )
            raise HTTPException(
                status_code=400,
                detail="Error: Refund-LNURL header required when using Key-Expiry-Time",
            )
    else:
        key_expiry_time = None

    try:
        key = await validate_bearer_key(
            bearer_key,
            session,
            refund_address,
            key_expiry_time,  # type: ignore
            min_cost=min_cost,
        )
        logger.info(
            "Bearer token validated successfully",
            extra={
                "path": path,
                "key_hash": key.hashed_key[:8] + "...",
                "key_balance": key.balance,
            },
        )
        return key
    except HTTPException as error:
        detail: dict[str, Any] = error.detail if isinstance(error.detail, dict) else {}
        raw_error = detail.get("error")
        error_info = raw_error if isinstance(raw_error, dict) else {}
        # This early check knows only min_cost, but the proxy already computed
        # the request's reservation. Enrich only our local balance error.
        if (
            error.status_code == 402
            and error_info.get("code") == "insufficient_balance"
            and isinstance(error_info.get("details"), dict)
        ):
            error_info["details"]["model"] = model_id
            if pricing is not None:
                error_info["details"]["pricing"] = pricing
        logger.warning(
            "Bearer token rejected",
            extra={
                "status_code": error.status_code,
                "error_code": error_info.get("code"),
                "path": path,
                "model_id": model_id,
                "required_msat": min_cost,
            },
        )
        raise
    except Exception as error:
        logger.exception(
            "Bearer token validation failed",
            extra={
                "error_type": type(error).__name__,
                "path": path,
                "model_id": model_id,
                "required_msat": min_cost,
            },
        )
        raise


def extract_model_from_responses_request(request_body_dict: dict[str, Any]) -> str:
    if model := request_body_dict.get("model"):
        return model

    if input_data := request_body_dict.get("input"):
        if isinstance(input_data, dict) and (model := input_data.get("model")):
            return model

    if request_body_dict.get("messages"):
        return "unknown"

    logger.warning(
        "No model found in Responses API request",
        extra={"body_keys": list(request_body_dict.keys())},
    )
    return "unknown"


def parse_request_body_json(
    request_body: bytes, path: str, content_type: str = ""
) -> dict[str, Any]:
    # Multipart uploads (OpenAI images.edit) are not JSON; refuse them by name
    # rather than letting json.loads fail as a 500.
    if request_body and content_type.lower().startswith("multipart/"):
        raise HTTPException(
            status_code=415,
            detail={
                "error": {
                    "type": "invalid_request_error",
                    "code": "unsupported_media_type",
                    "message": "Multipart request bodies are not supported; "
                    "send a JSON body with images as base64 or URLs.",
                }
            },
        )
    request_body_dict = {}
    if request_body:
        try:
            request_body_dict = json.loads(request_body)
            if not isinstance(request_body_dict, dict):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": {
                            "type": "invalid_request_error",
                            "code": "invalid_json",
                            "message": "Request body must be a JSON object",
                        }
                    },
                )

            if "max_tokens" in request_body_dict:
                max_tokens_value = request_body_dict["max_tokens"]

                if isinstance(max_tokens_value, int):
                    pass
                else:
                    raise HTTPException(
                        status_code=400,
                        detail={"error": "max_tokens must be an integer"},
                    )

            logger.debug(
                "Request body parsed",
                extra={
                    "path": path,
                    "body_keys": list(request_body_dict.keys()),
                    "model": request_body_dict.get("model", "not_specified"),
                },
            )
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            logger.error(
                "Invalid JSON in request body",
                extra={
                    "error": str(e),
                    "path": path,
                    "body_preview": request_body[:200].decode(errors="ignore")
                    if request_body
                    else "empty",
                },
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "error": {"type": "invalid_request_error", "code": "invalid_json"}
                },
            )

    return request_body_dict
