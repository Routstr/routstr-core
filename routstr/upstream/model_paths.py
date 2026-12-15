"""Model-path discovery service.

Exposes every selectable upstream route a Routstr model is reachable through.
A path is a standard percent-encoded query string containing the configured
upstream URL, client-visible model ID and, for an exact OpenRouter endpoint,
its machine-readable tag::

    url=https%3A%2F%2Fapi.anthropic.com%2Fv1&model-id=claude-sonnet-4
    url=https%3A%2F%2Fopenrouter.ai%2Fapi%2Fv1&model-id=claude-sonnet-4&endpoint=google-vertex%2Fus

A path names no provider, so several providers sharing an upstream URL collapse
onto one selector that routes to the cheapest of them. ``provider-id`` is still
accepted when decoding so paths issued before that change keep pinning the exact
provider they named.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import json
import random
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import selectinload
from sqlmodel import col, delete, select

from ..core.db import ModelPathRow, ModelRow, UpstreamProviderRow, create_session
from ..core.logging import get_logger

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from ..payment.models import Model
    from .base import BaseUpstreamProvider

logger = get_logger(__name__)

# Bound the per-model OpenRouter /endpoints fan-out so a provider with hundreds
# of models does not open hundreds of concurrent requests every refresh.
_OPENROUTER_CONCURRENCY = 5
_OPENROUTER_TIMEOUT_SECONDS = 10.0

# Rows inserted per statement during persist. Keeps each INSERT bounded while
# avoiding per-row round-trips that hold SQLite's write lock for ~1s per cycle.
_PERSIST_CHUNK_SIZE = 500

# Admin mutations enqueue provider IDs here instead of running OpenRouter's
# per-model endpoint fan-out inside the request. One worker serializes refreshes
# and coalesces repeated mutations for the same provider.
_scheduled_provider_refresh_ids: set[int] = set()
_scheduled_provider_refresh_task: asyncio.Task[None] | None = None

# Visibility key used across this module: routing carries the provider
# dimension everywhere (ModelRow's primary key is (id, upstream_provider_id)),
# so all model-id keyed maps here do too, lowercased like proxy.refresh_model_maps.
ModelKey = tuple[str, int]


@dataclass(frozen=True)
class EndpointIdentity:
    """Exact OpenRouter endpoint and its provider-specific model metadata."""

    tag: str
    provider_name: str | None
    model_metadata: dict[str, Any]


@dataclass(frozen=True)
class ConfiguredProviderIdentity:
    """Public identity of one configured upstream provider."""

    id: int
    slug: str
    provider_type: str
    base_url: str


@dataclass(frozen=True)
class DiscoveredPath:
    """One model route ready for persistence and API serialization."""

    model_id: str
    path: str
    provider: ConfiguredProviderIdentity
    model_metadata: dict[str, Any]
    endpoint_tag: str | None = None
    endpoint_name: str | None = None


@dataclass(frozen=True)
class ProviderPathSnapshot:
    """Refresh result plus model IDs whose prior rows must survive degradation."""

    paths: tuple[DiscoveredPath, ...]
    preserve_model_ids: frozenset[str] = frozenset()


# Streaming paths stamp this onto every chunk; the configured base URL set is small.
@functools.lru_cache(maxsize=256)
def public_provider_url(base_url: str) -> str:
    """Mask private IP addresses and URLs with explicit ports."""
    parsed = urlsplit(base_url)
    try:
        if parsed.port is not None:
            return "http://localhost"
    except ValueError:
        # An invalid explicit port must not accidentally leak through.
        return "http://localhost"

    hostname = parsed.hostname
    if hostname is None:
        return base_url
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return base_url
    return "http://localhost" if address.is_private else base_url


def build_model_path_identity(
    model: Any | None,
    upstream: Any | None,
    *,
    endpoint_tag: str | None = None,
) -> dict[str, Any] | None:
    """Identify the priced upstream route for a payment-required response.

    Returns ``None`` when no priced route is known. The base URL is passed
    through :func:`public_provider_url` so private addresses and explicit
    ports are not exposed to the client. Known identifiers are always present
    as keys; unknown ones are ``None``.
    """
    if upstream is None:
        return None
    provider_id: int | None = None
    upstream_db_id = getattr(upstream, "db_id", None)
    if isinstance(upstream_db_id, int) and not isinstance(upstream_db_id, bool):
        provider_id = upstream_db_id
    else:
        model_provider_id = getattr(model, "upstream_provider_id", None)
        if isinstance(model_provider_id, int) and not isinstance(
            model_provider_id, bool
        ):
            provider_id = model_provider_id
    raw_base_url = getattr(upstream, "base_url", None)
    base_url = (
        public_provider_url(raw_base_url)
        if isinstance(raw_base_url, str) and raw_base_url
        else None
    )
    return {
        "provider_id": provider_id,
        "base_url": base_url,
        "endpoint_tag": endpoint_tag or None,
    }


def encode_model_path(
    base_url: str,
    model_id: str,
    endpoint_tag: str | None = None,
) -> str:
    """Encode the upstream route selector advertised to clients."""
    components = [("url", base_url), ("model-id", model_id)]
    if endpoint_tag:
        components.append(("endpoint", endpoint_tag))
    return urlencode(components)


@dataclass(frozen=True)
class ModelPathSelector:
    """Decoded client-supplied route selector."""

    base_url: str
    model_id: str
    endpoint_tag: str | None = None
    provider_id: int | None = None


def decode_model_path(path: str) -> ModelPathSelector | None:
    """Inverse of ``encode_model_path``; ``None`` when the selector is malformed."""
    try:
        pairs = parse_qsl(
            path,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=4,
            errors="strict",
        )
    except ValueError:
        return None
    params = dict(pairs)
    if len(params) != len(pairs) or params.keys() - {
        "url",
        "provider-id",
        "model-id",
        "endpoint",
    }:
        return None
    if any(not value.strip() for value in params.values()):
        return None
    base_url = params.get("url", "")
    model_id = params.get("model-id", "")
    if not base_url or not model_id:
        return None
    provider_id: int | None = None
    if (raw_provider_id := params.get("provider-id")) is not None:
        try:
            provider_id = int(raw_provider_id)
        except ValueError:
            return None
        if provider_id <= 0:
            return None
    return ModelPathSelector(
        base_url=base_url,
        model_id=model_id,
        endpoint_tag=params.get("endpoint") or None,
        provider_id=provider_id,
    )


def _make_http_client() -> httpx.AsyncClient:
    """Client factory, separated so tests can substitute a mock transport."""
    return httpx.AsyncClient()


def is_openrouter_base_url(base_url: str | None) -> bool:
    """Match OpenRouter itself, not compatible providers or lookalike hosts."""
    try:
        return urlsplit(base_url or "").hostname == "openrouter.ai"
    except ValueError:
        return False


def exposed_model_id(model: object) -> str:
    """Return exactly the ID advertised by ``/v1/models``.

    A forwarded ID is already a public routable alias and must remain intact,
    including any slash. Without one, ``/v1/models`` exposes the base ID.
    """
    forwarded = getattr(model, "forwarded_model_id", None)
    if forwarded:
        return forwarded
    return public_model_id(getattr(model, "id"))


def public_model_id(model_id: str) -> str:
    """Model id exposed by model-path API responses.

    Uses the same rule as ``create_model_mappings.get_base_model_id`` and
    ``resolve_model_alias`` — strip everything before the *first* slash — so
    the id shown here can be sent back to ``/v1/chat/completions`` verbatim.
    """
    return model_id.split("/", 1)[1] if "/" in model_id else model_id


def openrouter_author_slug(model: object) -> str | None:
    """Return a canonical ``author/slug`` for the OpenRouter endpoints API.

    Prefer ``canonical_slug``, then a slash-containing ``id``, then a
    slash-containing ``forwarded_model_id``. That field is the client-facing
    alias: JSON request bodies sent upstream carry
    ``transform_model_name(model.id)``, not it (``base.py``). It is used here
    only as a last-resort guess at an ``author/slug`` when neither
    ``canonical_slug`` nor ``id`` carries one.
    """
    canonical = getattr(model, "canonical_slug", None)
    if canonical and "/" in canonical:
        return canonical
    model_id = getattr(model, "id", None)
    if model_id and "/" in model_id:
        return model_id
    forwarded = getattr(model, "forwarded_model_id", None)
    if forwarded and "/" in forwarded:
        return forwarded
    return None


class _RefreshCycleState:
    """Per-refresh shared state: fetch dedupe cache and rate-limit latch.

    ``endpoint_cache`` dedupes byte-identical ``/endpoints`` fetches when two
    providers point at the same OpenRouter base URL. ``rate_limited`` latches
    on the first 429 so the rest of the cycle stops hammering a throttled API;
    the whole provider result then degrades to "unknown" instead of an empty
    list, which preserves previously persisted rows.
    """

    def __init__(self) -> None:
        self.endpoint_cache: dict[tuple[str, str], list[EndpointIdentity] | None] = {}
        self.rate_limited = False


async def _fetch_openrouter_endpoint_subproviders(
    client: httpx.AsyncClient,
    base_url: str,
    api_key: str,
    author_slug: str,
    semaphore: asyncio.Semaphore,
    cycle: _RefreshCycleState,
) -> list[EndpointIdentity] | None:
    """Return exact endpoint identities for one model, or ``None`` when unknown.

    ``None`` (not ``[]``) signals a degraded fetch — network failure, rate
    limit, non-200, or an unparseable payload — so callers can distinguish
    "this model has no endpoints" from "we could not find out". Failures are
    logged and swallowed so one model never breaks the whole refresh.
    """
    cache_key = (base_url, author_slug)
    if cache_key in cycle.endpoint_cache:
        return cycle.endpoint_cache[cache_key]
    if cycle.rate_limited:
        return None

    url = f"{base_url.rstrip('/')}/models/{author_slug}/endpoints"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    result: list[EndpointIdentity] | None
    async with semaphore:
        try:
            resp = await client.get(
                url, headers=headers, timeout=_OPENROUTER_TIMEOUT_SECONDS
            )
        except Exception as e:  # noqa: BLE001 - isolate per-model failures
            logger.warning(
                "OpenRouter endpoint discovery request failed",
                extra={"author_slug": author_slug, "error": str(e)},
            )
            cycle.endpoint_cache[cache_key] = None
            return None

    if resp.status_code == 429:
        logger.warning(
            "OpenRouter endpoint discovery rate-limited; aborting cycle",
            extra={"author_slug": author_slug},
        )
        cycle.rate_limited = True
        cycle.endpoint_cache[cache_key] = None
        return None
    if resp.status_code != 200:
        logger.warning(
            "OpenRouter endpoint discovery non-200",
            extra={"author_slug": author_slug, "status_code": resp.status_code},
        )
        cycle.endpoint_cache[cache_key] = None
        return None

    try:
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise ValueError("data must be an object")
        endpoints = data.get("endpoints")
        if not isinstance(endpoints, list):
            raise ValueError("endpoints must be a list")
        common_metadata = {
            key: value for key, value in data.items() if key != "endpoints"
        }
        identities: dict[str, EndpointIdentity] = {}
        for endpoint in endpoints:
            if not isinstance(endpoint, dict):
                continue
            tag = endpoint.get("tag")
            if not isinstance(tag, str) or not tag.strip():
                continue
            provider_name = endpoint.get("provider_name")
            identities.setdefault(
                tag,
                EndpointIdentity(
                    tag=tag,
                    provider_name=provider_name
                    if isinstance(provider_name, str) and provider_name
                    else None,
                    model_metadata={**common_metadata, **endpoint},
                ),
            )
        if endpoints and not identities:
            raise ValueError("endpoints contain no usable tags")
        result = list(identities.values())
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "OpenRouter endpoint discovery bad payload",
            extra={"author_slug": author_slug, "error": str(e)},
        )
        result = None

    cycle.endpoint_cache[cache_key] = result
    return result


async def _load_model_visibility() -> tuple[
    dict[ModelKey, ModelRow],
    set[ModelKey],
    dict[int, ConfiguredProviderIdentity],
]:
    """Load the same DB model visibility inputs used by routing.

    ``refresh_model_maps`` builds routing from enabled providers, enabled DB
    override rows, and disabled model keys — all keyed on
    ``(model_id.lower(), upstream_provider_id)`` because ``ModelRow``'s primary
    key is composite and the same id legitimately exists on several providers.
    Model-path discovery uses the same keying so disabling a model on one
    provider never hides it on another, and one provider's
    ``forwarded_model_id`` alias is never applied to a different provider.
    """
    async with create_session() as session:
        query = select(UpstreamProviderRow).options(
            selectinload(UpstreamProviderRow.models)  # type: ignore[arg-type]
        )
        provider_rows = (await session.exec(query)).all()

    overrides_by_key: dict[ModelKey, ModelRow] = {}
    disabled_model_keys: set[ModelKey] = set()
    provider_identities: dict[int, ConfiguredProviderIdentity] = {}

    for provider in provider_rows:
        if not provider.enabled or provider.id is None:
            continue
        provider_identities[provider.id] = ConfiguredProviderIdentity(
            id=provider.id,
            slug=provider.slug or f"provider-{provider.id}",
            provider_type=provider.provider_type,
            base_url=public_provider_url(provider.base_url),
        )
        for model in provider.models:
            key = (model.id.lower(), provider.id)
            if model.enabled:
                overrides_by_key[key] = model
            else:
                disabled_model_keys.add(key)

    return overrides_by_key, disabled_model_keys, provider_identities


def _serialize_model_metadata(model: object, model_id: str) -> dict[str, Any]:
    """Serialize provider-specific model details into the public API shape."""
    model_dict = getattr(model, "dict", None)
    if callable(model_dict):
        metadata = dict(model_dict())
    else:
        metadata = {
            key: value for key, value in vars(model).items() if not key.startswith("_")
        }

    for field in (
        "architecture",
        "pricing",
        "sats_pricing",
        "per_request_limits",
        "top_provider",
        "alias_ids",
    ):
        value = metadata.get(field)
        if isinstance(value, str):
            try:
                metadata[field] = json.loads(value)
            except (TypeError, ValueError):
                pass
    metadata["id"] = model_id
    return metadata


def _apply_model_visibility(
    upstream: BaseUpstreamProvider,
    overrides_by_key: dict[ModelKey, ModelRow] | None,
    disabled_model_keys: set[ModelKey] | None,
) -> list[object]:
    """Return provider models after DB disabled/override state is applied.

    DB override rows are used directly rather than rebuilt into priced
    ``Model`` objects. Their JSON metadata fields are decoded when each path is
    collected, preserving the provider-specific stored values without running
    the routing price-selection pipeline.
    """
    overrides_by_key = overrides_by_key or {}
    disabled_model_keys = disabled_model_keys or set()
    upstream_provider_id = getattr(upstream, "db_id", None)
    if not isinstance(upstream_provider_id, int):
        return [
            model
            for model in upstream.get_cached_models()
            if getattr(model, "enabled", True)
        ]

    visible_models: list[object] = []
    seen_model_ids: set[str] = set()

    for model in upstream.get_cached_models():
        model_id = getattr(model, "id", "")
        key = (model_id.lower(), upstream_provider_id)
        if not getattr(model, "enabled", True) or key in disabled_model_keys:
            continue
        # Apply overrides only for this provider's own model row.
        override_row = overrides_by_key.get(key)
        visible: object = model if override_row is None else override_row
        visible_models.append(visible)
        seen_model_ids.add(model_id.lower())

    # DB-only override rows for this provider with no cached counterpart.
    for (model_id_lower, provider_id), override_row in overrides_by_key.items():
        if provider_id != upstream_provider_id:
            continue
        if model_id_lower in seen_model_ids:
            continue
        visible_models.append(override_row)
        seen_model_ids.add(model_id_lower)

    return visible_models


async def _collect_provider_paths(
    upstream: BaseUpstreamProvider,
    provider_identity: ConfiguredProviderIdentity,
    overrides_by_key: dict[ModelKey, ModelRow] | None = None,
    disabled_model_keys: set[ModelKey] | None = None,
    cycle: _RefreshCycleState | None = None,
) -> ProviderPathSnapshot:
    """Collect selectable routes while marking model-level degraded fetches.

    A failed OpenRouter lookup preserves only that model's prior rows. Other
    models in the same provider still refresh, so a partial outage cannot erase
    valid discovery data or freeze the entire provider snapshot.
    """
    cycle = cycle or _RefreshCycleState()
    models = _apply_model_visibility(upstream, overrides_by_key, disabled_model_keys)

    def _base_path(model: object) -> DiscoveredPath:
        model_id = exposed_model_id(model)
        return DiscoveredPath(
            model_id=model_id,
            path=encode_model_path(provider_identity.base_url, model_id),
            provider=provider_identity,
            model_metadata=_serialize_model_metadata(model, model_id),
        )

    if not is_openrouter_base_url(upstream.base_url):
        return ProviderPathSnapshot(paths=tuple(_base_path(model) for model in models))

    if not (upstream.provider_type or "").strip():
        return ProviderPathSnapshot(paths=())

    semaphore = asyncio.Semaphore(_OPENROUTER_CONCURRENCY)
    async with _make_http_client() as client:

        async def _for_model(
            model: object,
        ) -> tuple[list[DiscoveredPath], str | None]:
            model_id = exposed_model_id(model)
            author_slug = openrouter_author_slug(model)
            if not author_slug:
                return [_base_path(model)], None
            endpoints = await _fetch_openrouter_endpoint_subproviders(
                client,
                upstream.base_url,
                upstream.api_key,
                author_slug,
                semaphore,
                cycle,
            )
            if endpoints is None:
                return [], model_id
            paths = [_base_path(model)]
            paths.extend(
                DiscoveredPath(
                    model_id=model_id,
                    path=encode_model_path(
                        provider_identity.base_url,
                        model_id,
                        endpoint.tag,
                    ),
                    provider=provider_identity,
                    model_metadata={**endpoint.model_metadata, "id": model_id},
                    endpoint_tag=endpoint.tag,
                    endpoint_name=endpoint.provider_name,
                )
                for endpoint in endpoints
            )
            return paths, None

        results = await asyncio.gather(
            *(_for_model(model) for model in models), return_exceptions=True
        )

    paths: list[DiscoveredPath] = []
    preserve_model_ids: set[str] = set()
    for model, result in zip(models, results):
        if isinstance(result, BaseException):
            model_id = exposed_model_id(model)
            preserve_model_ids.add(model_id)
            logger.warning(
                "OpenRouter endpoint discovery task errored",
                extra={"provider": upstream.provider_type, "error": str(result)},
            )
            continue
        model_paths, preserved_model_id = result
        paths.extend(model_paths)
        if preserved_model_id:
            preserve_model_ids.add(preserved_model_id)

    return ProviderPathSnapshot(
        paths=tuple(paths), preserve_model_ids=frozenset(preserve_model_ids)
    )


def _upsert(session: "AsyncSession") -> Any:
    """``INSERT .. ON CONFLICT DO UPDATE`` built for the session's own dialect.

    ``ON CONFLICT`` is spelled per-dialect in SQLAlchemy, and the SQLite
    construct does not compile against PostgreSQL — it fails at statement
    compilation with ``'OnConflictDoUpdate' object has no attribute
    'constraint_target'``, which would silently kill every model-path refresh
    (each provider's failure is caught and logged per-provider upstream).
    """
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql_insert(ModelPathRow)
    return sqlite_insert(ModelPathRow)


async def _persist_provider_paths(
    upstream_provider_id: int, snapshot: ProviderPathSnapshot
) -> None:
    """Replace refreshed rows while retaining model-level degraded snapshots."""
    unique_paths = list(
        {(path.model_id, path.path): path for path in snapshot.paths}.values()
    )
    now = int(time.time())
    async with create_session() as session:
        delete_stmt = delete(ModelPathRow).where(
            col(ModelPathRow.upstream_provider_id) == upstream_provider_id
        )
        if snapshot.preserve_model_ids:
            delete_stmt = delete_stmt.where(
                col(ModelPathRow.model_id).not_in(sorted(snapshot.preserve_model_ids))
            )
        await session.exec(delete_stmt)  # type: ignore[call-overload]
        for start in range(0, len(unique_paths), _PERSIST_CHUNK_SIZE):
            chunk = unique_paths[start : start + _PERSIST_CHUNK_SIZE]
            values = [
                {
                    "model_id": discovered.model_id,
                    "path": discovered.path,
                    "provider_slug": discovered.provider.slug,
                    "provider_type": discovered.provider.provider_type,
                    "endpoint_tag": discovered.endpoint_tag,
                    "endpoint_name": discovered.endpoint_name,
                    "model_metadata": json.dumps(discovered.model_metadata),
                    "upstream_provider_id": upstream_provider_id,
                    "updated_at": now,
                }
                for discovered in chunk
            ]
            insert_stmt = _upsert(session).values(values)
            await session.execute(
                insert_stmt.on_conflict_do_update(
                    index_elements=["model_id", "path", "upstream_provider_id"],
                    set_={
                        "provider_slug": insert_stmt.excluded.provider_slug,
                        "provider_type": insert_stmt.excluded.provider_type,
                        "endpoint_tag": insert_stmt.excluded.endpoint_tag,
                        "endpoint_name": insert_stmt.excluded.endpoint_name,
                        "model_metadata": insert_stmt.excluded.model_metadata,
                        "updated_at": insert_stmt.excluded.updated_at,
                    },
                )
            )
        await session.commit()


async def prune_model_paths_for_inactive_providers() -> None:
    """Delete paths whose provider is no longer enabled in the database.

    Called from ``refresh_model_maps`` so admin mutations (disable/delete
    provider) stop advertising a provider's paths immediately instead of
    waiting for the next timed refresh. Uses the DB as the source of truth, so
    it is safe at boot even before upstreams initialize.
    """
    async with create_session() as session:
        enabled_ids = (
            await session.exec(
                select(UpstreamProviderRow.id).where(
                    col(UpstreamProviderRow.enabled).is_(True)
                )
            )
        ).all()
        stmt = delete(ModelPathRow)
        if enabled_ids:
            stmt = stmt.where(
                col(ModelPathRow.upstream_provider_id).not_in(
                    [pid for pid in enabled_ids if pid is not None]
                )
            )
        await session.exec(stmt)  # type: ignore[call-overload]
        await session.commit()


async def refresh_model_paths(
    upstreams: list[BaseUpstreamProvider],
) -> None:
    """Recompute and persist model paths for every enabled provider.

    One provider's failure is logged and isolated; it must not break the rest.
    A provider whose paths could not be determined this cycle keeps its
    previously persisted rows. An empty ``upstreams`` list (e.g. a failed
    ``initialize_upstreams`` at boot) is treated as "unknown" and touches
    nothing.
    """
    if not upstreams:
        logger.warning("Skipping model paths refresh: no live upstreams")
        return

    (
        overrides_by_key,
        disabled_model_keys,
        provider_identities,
    ) = await _load_model_visibility()
    await prune_model_paths_for_inactive_providers()

    cycle = _RefreshCycleState()
    for upstream in upstreams:
        if upstream.db_id is None or upstream.db_id not in provider_identities:
            continue
        try:
            snapshot = await _collect_provider_paths(
                upstream,
                provider_identity=provider_identities[upstream.db_id],
                overrides_by_key=overrides_by_key,
                disabled_model_keys=disabled_model_keys,
                cycle=cycle,
            )
            if snapshot.preserve_model_ids:
                logger.warning(
                    "Some model paths are unknown; keeping their previous rows",
                    extra={
                        "provider": upstream.provider_type or upstream.base_url,
                        "db_id": upstream.db_id,
                        "preserved_models": len(snapshot.preserve_model_ids),
                    },
                )
            await _persist_provider_paths(upstream.db_id, snapshot)
        except Exception as e:  # noqa: BLE001 - isolate per-provider failures
            logger.error(
                "Failed to refresh model paths for provider",
                extra={
                    "provider": upstream.provider_type or upstream.base_url,
                    "db_id": upstream.db_id,
                    "error": str(e),
                    "error_type": type(e).__name__,
                },
            )


async def refresh_model_paths_for_provider(upstream_provider_id: int) -> None:
    """Synchronize one provider when model-path discovery is enabled."""
    if _refresh_interval_seconds() <= 0:
        return

    from ..proxy import get_upstreams

    matching = [
        upstream
        for upstream in get_upstreams()
        if upstream.db_id == upstream_provider_id
    ]
    if matching:
        await refresh_model_paths(matching)
    else:
        await prune_model_paths_for_inactive_providers()


async def _drain_scheduled_provider_refreshes() -> None:
    """Serialize and coalesce model-path refreshes scheduled by admin writes."""
    global _scheduled_provider_refresh_task

    try:
        # Let mutations in the same event-loop turn collapse into one refresh.
        await asyncio.sleep(0)
        while _scheduled_provider_refresh_ids:
            if _refresh_interval_seconds() <= 0:
                _scheduled_provider_refresh_ids.clear()
                return
            provider_id = min(_scheduled_provider_refresh_ids)
            _scheduled_provider_refresh_ids.remove(provider_id)
            try:
                await refresh_model_paths_for_provider(provider_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - background best effort
                logger.warning(
                    "Failed to refresh model paths after admin mutation",
                    extra={
                        "upstream_provider_id": provider_id,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    },
                )
    finally:
        _scheduled_provider_refresh_task = None


async def schedule_model_paths_refresh_for_provider(
    upstream_provider_id: int,
) -> None:
    """Queue a non-blocking, coalesced refresh after an admin mutation."""
    global _scheduled_provider_refresh_task

    if _refresh_interval_seconds() <= 0:
        return
    _scheduled_provider_refresh_ids.add(upstream_provider_id)
    if (
        _scheduled_provider_refresh_task is None
        or _scheduled_provider_refresh_task.done()
    ):
        _scheduled_provider_refresh_task = asyncio.create_task(
            _drain_scheduled_provider_refreshes(),
            name="model-path-admin-refresh",
        )


def _refresh_interval_seconds() -> int:
    """Current interval, re-read every loop so runtime setting changes apply."""
    from ..core.settings import settings

    if not getattr(settings, "enable_model_paths_refresh", True):
        return 0
    return int(getattr(settings, "model_paths_refresh_interval_seconds", 0) or 0)


async def refresh_model_paths_periodically(
    upstreams_provider: (
        Callable[[], list[BaseUpstreamProvider]] | list[BaseUpstreamProvider]
    ),
) -> None:
    """Background task mirroring ``refresh_upstreams_models_periodically``.

    The interval and enable flag are re-read every iteration, so the refresh
    can be turned off (or on) and retuned without a restart. While disabled the
    task idles instead of exiting, so re-enabling takes effect.
    """
    _DISABLED_POLL_SECONDS = 60.0

    def _resolve_upstreams() -> list[BaseUpstreamProvider]:
        if callable(upstreams_provider):
            return upstreams_provider()
        return upstreams_provider

    while True:
        interval = _refresh_interval_seconds()
        if interval <= 0:
            try:
                await asyncio.sleep(_DISABLED_POLL_SECONDS)
            except asyncio.CancelledError:
                break
            continue

        try:
            await refresh_model_paths(_resolve_upstreams())
        except asyncio.CancelledError:
            break
        except Exception as e:  # noqa: BLE001
            logger.error(
                "Error in model paths refresh loop",
                extra={"error": str(e), "error_type": type(e).__name__},
            )

        try:
            jitter = max(0.0, float(interval) * 0.1)
            await asyncio.sleep(interval + random.uniform(0, jitter))
        except asyncio.CancelledError:
            break


def _price_in_sats(
    model: dict[str, Any], provider_fee: float, provider_type: str | None = None
) -> None:
    """Run a path's USD rates through the ``/v1/models`` pricing pipeline.

    Metadata copied from the provider model cache is already priced. OpenRouter
    endpoint metadata is not: it carries that endpoint's own USD rates, which
    still need the cache backfill, the provider fee and the sats conversion.
    """
    pricing = model.get("pricing")
    if model.get("sats_pricing") or not isinstance(pricing, dict):
        return

    from ..payment.models import (
        Architecture,
        Model,
        Pricing,
        TopProvider,
        _calculate_usd_max_costs,
        _update_model_sats_pricing,
        allows_cache_pricing_backfill,
        backfill_cache_pricing,
    )
    from ..payment.price import sats_usd_price

    try:
        model_id = model.get("forwarded_model_id") or model["id"]
        usd = Pricing.parse_obj(pricing)
        if allows_cache_pricing_backfill(provider_type):
            usd = backfill_cache_pricing(model_id, usd)
        usd = Pricing.parse_obj({k: v * provider_fee for k, v in usd.dict().items()})
        priced = Model(
            id=model_id,
            name=model.get("name") or model_id,
            created=0,
            description="",
            context_length=model.get("context_length") or 0,
            architecture=Architecture(
                modality="text",
                input_modalities=[],
                output_modalities=[],
                tokenizer="",
                instruct_type=None,
            ),
            pricing=usd,
            top_provider=TopProvider(
                context_length=model.get("context_length"),
                max_completion_tokens=model.get("max_completion_tokens"),
            ),
        )
        (
            usd.max_prompt_cost,
            usd.max_completion_cost,
            usd.max_cost,
        ) = _calculate_usd_max_costs(priced)
        priced = _update_model_sats_pricing(priced, sats_usd_price())
    except Exception as exc:
        # An endpoint with rates we cannot price is still a usable route, so it
        # is served with its raw upstream pricing rather than dropped.
        logger.warning(
            "Could not calculate sats pricing for model path",
            extra={"model_id": model.get("id"), "error": str(exc)},
        )
        return

    if priced.sats_pricing:
        model["pricing"] = usd.dict()
        model["sats_pricing"] = priced.sats_pricing.dict()


def apply_model_path_pricing(
    model: "Model",
    row: ModelPathRow,
    provider_fee: float,
    sats_to_usd: float,
) -> "Model":
    """Return ``model`` priced from an exact endpoint path's own rates.

    Direct paths already use the provider model cache and therefore carry the
    same pricing as ``model``. OpenRouter endpoint rows instead contain raw,
    endpoint-specific USD rates and limits, which can differ from the model's
    default listing; OpenRouter charges the endpoint that serves the request,
    so the proxy reserves and token-bills a pinned endpoint with them, using
    the same limits ``/v1/models/paths`` quotes its max cost from.
    """
    if row.endpoint_tag is None:
        return model

    from ..payment.models import (
        Pricing,
        TopProvider,
        _calculate_usd_max_costs,
        _update_model_sats_pricing,
        backfill_cache_pricing,
    )

    try:
        metadata = json.loads(row.model_metadata)
        if not isinstance(metadata, dict) or not isinstance(
            metadata.get("pricing"), dict
        ):
            return model
        from ..payment.models import allows_cache_pricing_backfill

        pricing = Pricing.parse_obj(metadata["pricing"])
        if allows_cache_pricing_backfill(row.provider_type):
            pricing = backfill_cache_pricing(
                model.forwarded_model_id or row.model_id, pricing
            )
        pricing = Pricing.parse_obj(
            {key: float(value) * provider_fee for key, value in pricing.dict().items()}
        )
        update: dict[str, Any] = {"pricing": pricing, "sats_pricing": None}
        context_length = metadata.get("context_length")
        max_completion_tokens = metadata.get("max_completion_tokens")
        if context_length or max_completion_tokens:
            update["context_length"] = context_length or model.context_length
            update["top_provider"] = TopProvider(
                context_length=context_length,
                max_completion_tokens=max_completion_tokens,
            )
        priced = model.copy(update=update)
        (
            pricing.max_prompt_cost,
            pricing.max_completion_cost,
            pricing.max_cost,
        ) = _calculate_usd_max_costs(priced)
        return _update_model_sats_pricing(priced, sats_to_usd)
    except Exception as exc:
        logger.warning(
            "Could not apply model-path pricing",
            extra={"model_id": model.id, "path": row.path, "error": str(exc)},
        )
        return model


def _serialize_path(row: ModelPathRow, provider_fee: float) -> dict[str, Any]:
    endpoint = None
    if row.endpoint_tag or row.endpoint_name:
        endpoint = {"tag": row.endpoint_tag, "name": row.endpoint_name}
    try:
        model = json.loads(row.model_metadata)
    except (TypeError, ValueError):
        model = {}
    if not isinstance(model, dict):
        model = {}
    model.setdefault("id", row.model_id)
    _price_in_sats(model, provider_fee, row.provider_type)
    return {
        "path": row.path,
        "provider": {
            "slug": row.provider_slug,
            "type": row.provider_type,
        },
        "endpoint": endpoint,
        "model": model,
    }


async def _provider_fees(session: "AsyncSession") -> dict[int, float]:
    rows = (await session.exec(select(UpstreamProviderRow))).all()
    return {row.id: row.provider_fee for row in rows if row.id is not None}


def _cheapest_rows_by_path(
    rows: Iterable[ModelPathRow], fees: dict[int, float]
) -> list[tuple[ModelPathRow, float]]:
    """Collapse rows sharing a path onto the cheapest provider, with its fee.

    Routing sends a provider-less path to the cheapest provider on that URL, so
    the advertised slug and pricing must come from that same provider or clients
    are quoted a price they will never be charged.
    """
    best: dict[tuple[str, str], tuple[ModelPathRow, float]] = {}
    for row in rows:
        key = (row.model_id, row.path)
        fee = fees.get(row.upstream_provider_id, 1.01)
        incumbent = best.get(key)
        if incumbent is None or fee < incumbent[1]:
            best[key] = (row, fee)
    return list(best.values())


async def get_all_model_paths() -> dict:
    """All models with exact routes and provider-specific model metadata."""
    async with create_session() as session:
        rows = (
            await session.exec(
                select(ModelPathRow).order_by(
                    col(ModelPathRow.model_id),
                    col(ModelPathRow.path),
                    col(ModelPathRow.upstream_provider_id),
                )
            )
        ).all()
        fees = await _provider_fees(session)

    grouped: dict[str, list[dict[str, Any]]] = {}
    updated_at = max((row.updated_at for row in rows), default=0)
    for row, fee in _cheapest_rows_by_path(rows, fees):
        grouped.setdefault(row.model_id, []).append(_serialize_path(row, fee))
    data = [
        {
            "id": grouped_model_id,
            "paths": grouped[grouped_model_id],
        }
        for grouped_model_id in sorted(grouped)
    ]
    return {"data": data, "updated_at": updated_at or None}


async def get_paths_for_model(model_id: str) -> dict:
    """Return paths for an advertised ID or its provider-prefixed alias."""

    async def load_rows(session: AsyncSession, lookup_id: str) -> list[ModelPathRow]:
        return list(
            (
                await session.exec(
                    select(ModelPathRow)
                    .where(col(ModelPathRow.model_id) == lookup_id)
                    .order_by(
                        col(ModelPathRow.path),
                        col(ModelPathRow.upstream_provider_id),
                    )
                )
            ).all()
        )

    async with create_session() as session:
        rows = await load_rows(session, model_id)
        if not rows:
            unprefixed_id = public_model_id(model_id)
            if unprefixed_id != model_id:
                rows = await load_rows(session, unprefixed_id)
        fees = await _provider_fees(session)

    updated_at = max((row.updated_at for row in rows), default=0)
    paths = [
        _serialize_path(row, fee) for row, fee in _cheapest_rows_by_path(rows, fees)
    ]
    return {"data": paths, "updated_at": updated_at or None}
