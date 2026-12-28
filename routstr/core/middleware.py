import time
import uuid
from contextvars import ContextVar
from urllib.parse import urlsplit

from fastapi import Request
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .lifecycle import AnswerCut, DownstreamTerminated
from .logging import get_logger
from .settings import settings

logger = get_logger(__name__)

# Context variable to store request ID across async context
request_id_context: ContextVar[str | None] = ContextVar("request_id")

client_app_context: ContextVar[str | None] = ContextVar("client_app")

UNKNOWN_CLIENT_APP = "unknown"

# Prefer OpenRouter app headers, then browser and SDK fallbacks.
_CLIENT_APP_HEADERS: tuple[str, ...] = (
    "x-title",
    "http-referer",
    "referer",
    "user-agent",
)

# Limit untrusted header data repeated in every log record.
_CLIENT_APP_MAX_LENGTH = 120

# Balance responses carry API keys and Cashu tokens, and GET /create takes a
# token in the URL, so keep them out of caches and the next page's Referer.
_NO_STORE_PREFIXES: tuple[str, ...] = ("/v1/balance", "/v1/wallet")


def no_store_headers(path: str) -> dict[str, str]:
    if any(path == p or path.startswith(p + "/") for p in _NO_STORE_PREFIXES):
        return {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    return {}


class NoStoreMiddleware:
    """Adds ``no_store_headers`` at response start, so error and validation
    responses built by exception handlers are covered too."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        extra = no_store_headers(scope["path"]) if scope["type"] == "http" else {}
        if not extra:
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in extra.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


# Upstream responses are relayed with their headers, and these identify the
# operator's provider account. Stripped here so every relay path is covered.
_UPSTREAM_ACCOUNT_HEADERS: tuple[str, ...] = (
    "anthropic-workspace-id",
    "anthropic-organization-id",
)
# Venice reports the operator's remaining account balance on every response
# (x-venice-balance-usd, -diem, -vcu), so the whole family is matched by prefix.
_UPSTREAM_ACCOUNT_HEADER_PREFIXES: tuple[str, ...] = ("x-venice-balance-",)


def _strip_upstream_account_headers(headers: MutableHeaders) -> None:
    for header in _UPSTREAM_ACCOUNT_HEADERS:
        del headers[header]
    for name in {key.lower() for key in headers.keys()}:
        if name.startswith(_UPSTREAM_ACCOUNT_HEADER_PREFIXES):
            del headers[name]


def client_app_from_headers(headers: Headers) -> str:
    for header in _CLIENT_APP_HEADERS:
        raw = headers.get(header)
        if raw is None:
            continue
        cleaned = "".join(ch for ch in raw if ch.isprintable()).strip()
        if header in ("http-referer", "referer"):
            try:
                url = urlsplit(cleaned)
                if url.scheme not in ("http", "https") or not url.hostname:
                    continue
            except ValueError:
                continue
            # Attribution needs the origin, not credentials or private page URLs.
            cleaned = f"{url.scheme}://{url.netloc.rsplit('@', 1)[-1]}"
        if cleaned:
            return cleaned[:_CLIENT_APP_MAX_LENGTH]
    return UNKNOWN_CLIENT_APP


# Methods that are never logged: HEAD requests are health probes from
# monitoring/load balancers, OPTIONS are CORS preflights — both are framework
# chatter, not user-meaningful events.
_SKIP_LOG_METHODS: frozenset[str] = frozenset({"HEAD", "OPTIONS"})

# Path prefixes to skip. Includes Next.js static chunks and the admin
# dashboard's internal polling API (/admin/api/*) which the UI hits on a timer
# to refresh balances, logs, providers, etc. — high volume, low diagnostic
# value. Mutating admin actions are recorded separately in the audit log.
_SKIP_LOG_PREFIXES: tuple[str, ...] = (
    "/_next/",
    "/admin/api/",
)

# Exact paths to skip. RSC payload prefetches (`*/index.txt`) fire automatically
# as the user hovers near `<Link>`s, and `/v1/wallet/info` is polled by the UI.
_SKIP_LOG_EXACT: frozenset[str] = frozenset(
    {
        "/favicon.ico",
        "/icon.ico",
        "/v1/wallet/info",
        "/index.txt",
        "/login/index.txt",
        "/model/index.txt",
        "/providers/index.txt",
        "/settings/index.txt",
        "/transactions/index.txt",
        "/balances/index.txt",
        "/logs/index.txt",
        "/usage/index.txt",
        "/unauthorized/index.txt",
    }
)


def _should_log(method: str, path: str, status_code: int | None = None) -> bool:
    if method in _SKIP_LOG_METHODS:
        return False
    # Our own faults are never noise, whatever the path.
    if status_code is not None and status_code >= 500:
        return True
    if path in _SKIP_LOG_EXACT:
        # A 4xx storm on a UI-polled path is exactly what we need to see.
        return status_code is not None and status_code >= 400
    # Client errors on the skipped prefixes stay hidden: 404s under /_next/ are
    # driven by whoever scans the node, and the admin UI's timer-driven polling
    # turns one expired session into a 401 per poll.
    return not any(path.startswith(prefix) for prefix in _SKIP_LOG_PREFIXES)


def _attribution(request: Request) -> dict[str, object]:
    """Model/provider fields, omitted rather than null on routes that resolve none."""
    return {
        field: value
        for field in ("model", "provider")
        if (value := getattr(request.state, field, None))
    }


def mark(request: Request, name: str) -> None:
    """Record that stage ``name`` finished, for the completion log's timings."""
    marks = getattr(request.state, "stage_marks", None)
    if marks is not None:
        marks[name] = time.monotonic()


def _request_content_length(headers: Headers) -> int | None:
    """Client-supplied length, dropped unless it is a plausible byte count."""
    raw = headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


class LoggingMiddleware:
    """Middleware to log proxy interactions and page navigation.

    Skips logging for static assets and Next.js chunks to avoid noise.

    Plain ASGI on purpose: ``BaseHTTPMiddleware`` ends the response properly
    before it re-raises a failure from the body, so the client would take an
    answer that was cut for a complete one.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    def _log_completion(
        self,
        *,
        request: Request,
        request_id: str,
        path: str,
        status_code: int,
        duration: float,
        headers_duration: float | None,
        stage_start: float,
        stage_marks: dict[str, float],
        incoming_logged: bool,
    ) -> None:
        if not _should_log(request.method, path, status_code):
            return

        extra: dict[str, object] = {
            "request_id": request_id,
            "method": request.method,
            "path": path,
            "status_code": status_code,
            "duration_ms": round(duration * 1000, 2),
            "content_length": _request_content_length(request.headers),
            **_attribution(request),
        }
        if headers_duration is not None:
            extra["time_to_headers_ms"] = round(headers_duration * 1000, 2)
        if not incoming_logged:
            # Tells log consumers that join on request_id why the matching
            # "Incoming request" record is missing.
            extra["incoming_suppressed"] = True
        for name, marked_at in stage_marks.items():
            extra[f"{name}_ms"] = round((marked_at - stage_start) * 1000, 2)
        if status_code >= 400:
            error_detail = getattr(request.state, "error_detail", None)
            if isinstance(error_detail, dict):
                extra["error_type"] = error_detail.get("error_type")
                extra["error_code"] = error_detail.get("error_code")
                extra["error_message"] = error_detail.get("error_message")
        log = (
            logger.warning
            if duration > settings.slow_request_warn_seconds
            else logger.info
        )
        log("Request completed", extra=extra)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        token = request_id_context.set(request_id)
        client_app_token = client_app_context.set(
            client_app_from_headers(request.headers)
        )

        path = request.url.path
        should_log = _should_log(request.method, path)

        # Start timing. Monotonic throughout: a wall-clock step would otherwise
        # produce negative durations and bogus slow-request warnings.
        stage_start = time.monotonic()
        stage_marks: dict[str, float] = {}
        request.state.stage_marks = stage_marks
        status_code: int | None = None
        headers_duration: float | None = None

        if should_log:
            logger.info(
                "Incoming request",
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "path": path,
                    # Names only: query values carry API keys and refund
                    # tokens on the wallet routes.
                    "query_param_names": sorted(request.query_params.keys()),
                },
            )

        async def send_with_headers(message: Message) -> None:
            nonlocal status_code, headers_duration
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers_duration = time.monotonic() - stage_start
                headers = MutableHeaders(scope=message)
                _strip_upstream_account_headers(headers)
                headers["x-routstr-request-id"] = request_id
                # Headers are already on the wire before a streamed body ends,
                # so this can only ever be time-to-headers.
                headers["x-routstr-duration-ms"] = str(
                    round(headers_duration * 1000, 2)
                )
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except (DownstreamTerminated, ClientDisconnect):
            raise
        except AnswerCut as cut:
            error = cut.__cause__ or cut
            logger.warning(
                "An answer broke off",
                extra={
                    "request_id": request_id,
                    "path": path,
                    "error": str(error),
                    "error_type": type(error).__name__,
                    **_attribution(request),
                },
                exc_info=cut.node_fault,
            )
            raise
        except Exception as e:
            # Always log failures, even for skipped paths, so we don't lose errors.
            logger.error(
                "Request failed",
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "path": path,
                    "duration_ms": round((time.monotonic() - stage_start) * 1000, 2),
                    "error": str(e),
                    "error_type": type(e).__name__,
                    **_attribution(request),
                },
                exc_info=True,
            )
            raise
        finally:
            if status_code is not None:
                self._log_completion(
                    request=request,
                    request_id=request_id,
                    path=path,
                    status_code=status_code,
                    duration=time.monotonic() - stage_start,
                    headers_duration=headers_duration,
                    stage_start=stage_start,
                    stage_marks=stage_marks,
                    incoming_logged=should_log,
                )
            request_id_context.reset(token)
            client_app_context.reset(client_app_token)


__all__ = [
    "LoggingMiddleware",
    "UNKNOWN_CLIENT_APP",
    "client_app_context",
    "mark",
    "request_id_context",
]
