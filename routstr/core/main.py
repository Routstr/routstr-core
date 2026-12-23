import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.exceptions import HTTPException
from starlette.responses import Response as StarletteResponse
from starlette.types import Scope

from ..auth import (
    periodic_dead_key_prune,
    periodic_stale_reservation_sweep,
)
from ..balance import balance_router, deprecated_wallet_router
from ..cashu_compat import install_cashu_httpx_shim, install_cashu_mint_compat
from ..confidential import confidential_router
from ..confidential_ws import confidential_ws_router, end_connections
from ..foreign_mint_swap import periodic_swap_reconcile
from ..lightning import (
    lightning_router,
    periodic_invoice_watcher,
    v2_lightning_router,
)
from ..nostr import (
    announce_provider,
    providers_cache_refresher,
)
from ..nostr.analytics_runtime import (
    prepare_analytics,
    run_analytics,
    shutdown_analytics,
)
from ..nostr.discovery import providers_router, stop_providers_cache_refresh
from ..payment.models import models_router, update_sats_pricing
from ..payment.price import update_prices_periodically
from ..payment.x_cashu_settlement import (
    drain_settlements,
    periodic_x_cashu_recovery,
)
from ..proxy import (
    initialize_upstreams,
    proxy_router,
    refresh_model_maps_periodically,
    sync_upstreams_periodically,
)
from ..refund import periodic_refund_reconcile
from ..upstream.auto_topup import periodic_auto_topup
from ..upstream.http_client import close_upstream_http_client
from ..upstream.litellm_routing import configure_litellm
from ..wallet import periodic_payout, periodic_refund_sweep, periodic_routstr_fee_payout
from .admin import admin_router
from .db import (
    create_session,
    init_db,
    release_stale_reservations,
    run_migrations,
)
from .exceptions import (
    general_exception_handler,
    http_exception_handler,
    validation_exception_handler,
)
from .lifecycle import RequestLifecycleMiddleware
from .logging import get_logger, setup_logging
from .login_limiter import login_source_mode
from .middleware import LoggingMiddleware, NoStoreMiddleware
from .not_found import _NOT_FOUND_HTML, not_found_catch_all  # noqa: F401
from .settings import Settings, SettingsService, bootstrap_secrets
from .settings import settings as global_settings
from .shutdown import watch_stop_signals
from .sqlite_import import import_sqlite_on_startup
from .version import __version__

# Initialize logging first
setup_logging()
logger = get_logger(__name__)


async def release_leaked_reservations_on_startup(
    session: AsyncSession, s: Settings
) -> None:
    """Release reservations a previous process left behind, before serving.

    Only reservations whose lease has expired are released, the same guard the
    background sweeper uses. Another process sharing this database (a replica,
    or the old process during a rolling deploy) keeps renewing the leases of
    its in-flight reservations, so they survive this process starting.
    """
    if not s.reset_reserved_balance_on_startup:
        return
    await release_stale_reservations(session, s.stale_reservation_timeout_seconds)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    logger.info("Application startup initiated", extra={"version": __version__})
    if login_source_mode() is None:
        logger.warning(
            "Admin login limits concurrency only. For per-IP cooldowns, set "
            "FORWARDED_ALLOW_IPS to an empty string for direct connections "
            "or to the trusted proxy addresses."
        )

    btc_price_task = None
    pricing_task = None
    payout_task = None
    nip91_task = None
    analytics_task = None
    providers_task = None
    models_refresh_task = None
    model_maps_refresh_task = None
    upstreams_sync_task = None
    model_paths_refresh_task = None
    stale_reservation_task = None
    dead_key_prune_task = None
    auto_topup_task = None
    refund_sweep_task = None
    refund_reconcile_task = None
    swap_reconcile_task = None
    routstr_fee_task = None
    invoice_watcher_task = None
    x_cashu_recovery_task = None
    stop_watching = None

    try:
        # cashu 0.21.x passes the `proxies` kwarg httpx removed in 0.28.
        # routstr.wallet and routstr.payment.lnurl also install this at import;
        # repeating it here keeps startup correct for any future module that
        # reaches cashu's mint client without going through those two.
        install_cashu_httpx_shim()
        install_cashu_mint_compat()

        # Apply litellm-wide settings (drop_params, chat-completions URL,
        # debug logging) before any upstream provider dispatches a request.
        configure_litellm()

        # Confidential mode keeps its offers and sessions in this process:
        # refuse to start as one of several workers.
        if global_settings.confidential_sidecar_url:
            from ..confidential import warn_unprotected_sidecar
            from ..confidential_ws import claim_single_worker
            from .db import DATABASE_URL

            claim_single_worker(DATABASE_URL)
            warn_unprotected_sidecar()
        # One-time copy of SQLITE_IMPORT_PATH into an empty PostgreSQL database.
        # Raises when it cannot complete: the node must not start without it.
        await import_sqlite_on_startup()

        # Run database migrations on startup
        run_migrations()

        # Initialize database connection pools
        # This creates any tables that might not be tracked by migrations yet
        await init_db()

        # Initialize application settings (env -> computed -> DB precedence)
        async with create_session() as session:
            # Move secrets into the encrypted/hashed store and decrypt the nsec
            # into the in-memory settings BEFORE initializing settings: the
            # initialize step strips secrets from the persisted blob, so legacy
            # plaintext (env or old blob) must be migrated into the Secret store
            # first or the only copy of a blob-only secret would be lost.
            # Generates and logs an admin password on a fresh node; fails fast if
            # a stored secret can't be decrypted.
            await bootstrap_secrets(session)
            s = await SettingsService.initialize(session)
            await release_leaked_reservations_on_startup(session, s)

        try:
            await prepare_analytics()
        except Exception:
            logger.exception(
                "Stats collection could not start; requests remain available"
            )

        # Apply app metadata from settings
        try:
            app.title = s.name
            app.description = s.description
        except Exception:
            pass

        # await ensure_models_bootstrapped()

        from ..payment.price import _update_prices
        from ..proxy import get_upstreams
        from ..upstream.helpers import refresh_upstreams_models_periodically

        _update_prices_task = asyncio.create_task(_update_prices())
        _initialize_upstreams_task = asyncio.create_task(initialize_upstreams())

        # ensure both setup tasks complete
        startup_results = await asyncio.gather(
            _update_prices_task, _initialize_upstreams_task, return_exceptions=True
        )
        for step, outcome in zip(
            ("price update", "upstream initialization"), startup_results
        ):
            if isinstance(outcome, BaseException):
                # A worker that fails here keeps serving, so the cause has to be
                # visible: an unexpected exception otherwise leaves it with no
                # upstreams and every model request answered 400.
                logger.error(
                    "Startup task failed",
                    extra={
                        "step": step,
                        "error": str(outcome),
                        "error_type": type(outcome).__name__,
                    },
                )

        btc_price_task = asyncio.create_task(update_prices_periodically())
        pricing_task = asyncio.create_task(update_sats_pricing())
        if (
            global_settings.models_refresh_interval_seconds > 0
            and global_settings.enable_models_refresh
        ):
            # Pass the accessor (not its current value) so the loop sees providers
            # added/changed via reinitialize_upstreams() instead of staying pinned
            # to the startup snapshot.
            models_refresh_task = asyncio.create_task(
                refresh_upstreams_models_periodically(get_upstreams)
            )
        # Always started: it self-gates on ``enable_model_maps_refresh`` /
        # ``model_maps_refresh_interval_seconds`` and re-reads them every
        # iteration, so pausing or retuning it never needs a restart.
        model_maps_refresh_task = asyncio.create_task(refresh_model_maps_periodically())
        upstreams_sync_task = asyncio.create_task(sync_upstreams_periodically())
        # Always started: the loop re-reads the enable flag and interval every
        # iteration, so 0 -> N (or re-enabling) takes effect without a restart.
        from ..upstream.model_paths import refresh_model_paths_periodically

        model_paths_refresh_task = asyncio.create_task(
            refresh_model_paths_periodically(get_upstreams)
        )
        payout_task = asyncio.create_task(periodic_payout())
        # Always started: the loop idles until an NSEC is configured and re-reads
        # it every iteration, so a key saved (or cleared) through the admin UI
        # takes effect without a restart.
        nip91_task = asyncio.create_task(announce_provider())
        analytics_task = asyncio.create_task(run_analytics())
        if global_settings.providers_refresh_interval_seconds > 0:
            providers_task = asyncio.create_task(providers_cache_refresher())
        stale_reservation_task = asyncio.create_task(periodic_stale_reservation_sweep())
        dead_key_prune_task = asyncio.create_task(periodic_dead_key_prune())
        auto_topup_task = asyncio.create_task(periodic_auto_topup())
        refund_sweep_task = asyncio.create_task(periodic_refund_sweep())
        refund_reconcile_task = asyncio.create_task(periodic_refund_reconcile())
        swap_reconcile_task = asyncio.create_task(periodic_swap_reconcile())
        routstr_fee_task = asyncio.create_task(periodic_routstr_fee_payout())
        invoice_watcher_task = asyncio.create_task(periodic_invoice_watcher())
        x_cashu_recovery_task = asyncio.create_task(periodic_x_cashu_recovery())
        stop_watching = watch_stop_signals(end_connections)

        yield

    except asyncio.CancelledError:
        # Expected during shutdown
        pass
    except Exception as e:
        logger.error(
            "Application startup failed",
            extra={"error": str(e), "error_type": type(e).__name__},
        )
        raise
    finally:
        logger.info("Application shutdown initiated")

        if stop_watching is not None:
            stop_watching()
        if btc_price_task is not None:
            btc_price_task.cancel()
        if pricing_task is not None:
            pricing_task.cancel()
        if payout_task is not None:
            payout_task.cancel()
        if nip91_task is not None:
            nip91_task.cancel()
        if analytics_task is not None:
            analytics_task.cancel()
        if providers_task is not None:
            providers_task.cancel()
        if models_refresh_task is not None:
            models_refresh_task.cancel()
        if model_maps_refresh_task is not None:
            model_maps_refresh_task.cancel()
        if upstreams_sync_task is not None:
            upstreams_sync_task.cancel()
        if model_paths_refresh_task is not None:
            model_paths_refresh_task.cancel()
        if stale_reservation_task is not None:
            stale_reservation_task.cancel()
        if dead_key_prune_task is not None:
            dead_key_prune_task.cancel()
        if auto_topup_task is not None:
            auto_topup_task.cancel()
        if refund_sweep_task is not None:
            refund_sweep_task.cancel()
        if refund_reconcile_task is not None:
            refund_reconcile_task.cancel()
        if swap_reconcile_task is not None:
            swap_reconcile_task.cancel()
        if routstr_fee_task is not None:
            routstr_fee_task.cancel()
        if invoice_watcher_task is not None:
            invoice_watcher_task.cancel()
        if x_cashu_recovery_task is not None:
            x_cashu_recovery_task.cancel()

        try:
            tasks_to_wait = []
            if btc_price_task is not None:
                tasks_to_wait.append(btc_price_task)
            if pricing_task is not None:
                tasks_to_wait.append(pricing_task)
            if payout_task is not None:
                tasks_to_wait.append(payout_task)
            if nip91_task is not None:
                tasks_to_wait.append(nip91_task)
            if analytics_task is not None:
                tasks_to_wait.append(analytics_task)
            if providers_task is not None:
                tasks_to_wait.append(providers_task)
            if models_refresh_task is not None:
                tasks_to_wait.append(models_refresh_task)
            if model_maps_refresh_task is not None:
                tasks_to_wait.append(model_maps_refresh_task)
            if upstreams_sync_task is not None:
                tasks_to_wait.append(upstreams_sync_task)
            if model_paths_refresh_task is not None:
                tasks_to_wait.append(model_paths_refresh_task)
            if stale_reservation_task is not None:
                tasks_to_wait.append(stale_reservation_task)
            if dead_key_prune_task is not None:
                tasks_to_wait.append(dead_key_prune_task)
            if auto_topup_task is not None:
                tasks_to_wait.append(auto_topup_task)
            if refund_sweep_task is not None:
                tasks_to_wait.append(refund_sweep_task)
            if refund_reconcile_task is not None:
                tasks_to_wait.append(refund_reconcile_task)
            if swap_reconcile_task is not None:
                tasks_to_wait.append(swap_reconcile_task)
            if routstr_fee_task is not None:
                tasks_to_wait.append(routstr_fee_task)
            if invoice_watcher_task is not None:
                tasks_to_wait.append(invoice_watcher_task)
            if x_cashu_recovery_task is not None:
                tasks_to_wait.append(x_cashu_recovery_task)

            await asyncio.gather(
                stop_providers_cache_refresh(), *tasks_to_wait, return_exceptions=True
            )
            logger.info("Background tasks stopped successfully")
        except Exception as e:
            logger.error(
                "Error stopping background tasks",
                extra={"error": str(e), "error_type": type(e).__name__},
            )
        finally:
            try:
                # Refunds started by cancelled requests outlive their request
                # task; let them finish while the wallet and database are up.
                await drain_settlements(global_settings.request_cleanup_timeout_seconds)
            except Exception as e:
                logger.error(
                    "Error draining X-Cashu settlements",
                    extra={"error": str(e), "error_type": type(e).__name__},
                )
            try:
                await close_upstream_http_client()
            except Exception as e:
                logger.error(
                    "Error closing upstream HTTP connection pools",
                    extra={"error": str(e), "error_type": type(e).__name__},
                )
        # ASGI lifespan shutdown follows request draining. Background tasks
        # have also stopped; only now may collection close its clean run.
        await shutdown_analytics(serving_stopped=True)


class _ImmutableStaticFiles(StaticFiles):
    """Static files with long Cache-Control for content-hashed Next.js assets.

    Files under `/_next/static/` are emitted with content hashes in their
    filenames and never mutate, so we serve them with a one-year immutable
    cache header so browsers and CDNs stop revalidating on every reload.
    """

    async def get_response(self, path: str, scope: Scope) -> StarletteResponse:
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


app = FastAPI(version=__version__, lifespan=lifespan)


app.add_middleware(
    CORSMiddleware,
    allow_origins=global_settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "Retry-After",
        "x-routstr-request-id",
        "x-cashu",
        "x-routstr-error-scope",
        "x-routstr-cost-msats",
        "x-routstr-cost-usd",
        "x-routstr-input-cost-msats",
        "x-routstr-output-cost-msats",
        "x-routstr-refund-error",
        # Image responses relay raw bytes, so attribution travels as headers.
        "x-routstr-provider",
        "x-routstr-provider-url",
        "x-routstr-image-count",
        # EHBP (Tinfoil) protocol headers must be exposed so browser clients
        # can detect and decrypt encrypted responses. Without these, the
        # browser hides them via CORS and the SDK treats the response as a
        # plaintext proxy error, returning raw ciphertext.
        "Ehbp-Response-Nonce",
        "Ehbp-Encapsulated-Key",
    ],
)

app.add_middleware(NoStoreMiddleware)

# Add logging middleware
app.add_middleware(LoggingMiddleware)

# Outermost: observe the actual downstream connection, not middleware streams.

app.add_middleware(RequestLifecycleMiddleware)

# Add exception handlers
app.add_exception_handler(HTTPException, http_exception_handler)  # type: ignore
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_exception_handler(Exception, general_exception_handler)


@app.get("/v1/info")
async def info() -> dict:
    return {
        "name": global_settings.name,
        "description": global_settings.description,
        "version": __version__,
        "npub": global_settings.npub,
        "mints": global_settings.cashu_mints,
        "http_url": global_settings.http_url,
        "onion_url": global_settings.onion_url,
    }


@app.get("/v1/providers")
async def providers() -> RedirectResponse:
    return RedirectResponse("/v1/providers/")


UI_DIST_PATH = Path(__file__).parent.parent.parent / "ui_out"

# Every `ui/app/**/page.tsx` route needs an entry, or a direct load 404s.
UI_PAGES = (
    "dashboard",
    "login",
    "model",
    "providers",
    "providers/certification",
    "settings",
    "transactions",
    "balances",
    "logs",
    "usage",
    "unauthorized",
)

if UI_DIST_PATH.exists() and UI_DIST_PATH.is_dir():
    logger.info(f"Serving static UI from {UI_DIST_PATH}")

    app.mount(
        "/_next",
        _ImmutableStaticFiles(directory=UI_DIST_PATH / "_next", check_dir=True),
        name="next-static",
    )

    @app.get("/", include_in_schema=False)
    async def serve_root_ui() -> FileResponse:
        return FileResponse(UI_DIST_PATH / "index.html")

    # Serve the App Router RSC payload for the home page.
    @app.get("/index.txt", include_in_schema=False)
    async def serve_root_rsc() -> FileResponse:
        return FileResponse(UI_DIST_PATH / "index.txt", media_type="text/x-component")

    # Next.js is built with `trailingSlash: true`, so all UI page URLs end
    # with a slash (e.g. `/login/`). The proxy router catches `/{path:path}`
    # before FastAPI's `redirect_slashes` logic can normalize the URL, so we
    # must register both the with-slash and without-slash variants here.

    def _register_ui_page(name: str) -> None:
        page_dir = UI_DIST_PATH / name
        index_html = page_dir / "index.html"
        index_txt = page_dir / "index.txt"

        async def serve_page() -> FileResponse:
            return FileResponse(index_html)

        async def serve_page_rsc() -> FileResponse:
            return FileResponse(index_txt, media_type="text/x-component")

        app.add_api_route(
            f"/{name}",
            serve_page,
            methods=["GET"],
            include_in_schema=False,
            name=f"serve_{name}_ui",
        )
        app.add_api_route(
            f"/{name}/",
            serve_page,
            methods=["GET"],
            include_in_schema=False,
            name=f"serve_{name}_ui_slash",
        )
        app.add_api_route(
            f"/{name}/index.txt",
            serve_page_rsc,
            methods=["GET"],
            include_in_schema=False,
            name=f"serve_{name}_rsc",
        )

    for _page in UI_PAGES:
        _register_ui_page(_page)

    @app.get("/admin")
    async def admin_redirect() -> FileResponse:
        return FileResponse(UI_DIST_PATH / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    async def serve_favicon() -> FileResponse:
        icon_path = UI_DIST_PATH / "icon.ico"
        if icon_path.exists():
            return FileResponse(icon_path)
        return FileResponse(UI_DIST_PATH / "favicon.ico")

    @app.get("/icon.ico", include_in_schema=False)
    async def serve_icon() -> FileResponse:
        return FileResponse(UI_DIST_PATH / "icon.ico")

else:
    logger.warning(
        "UI dist directory not found at %s; serving API only. Run `make ui-build` "
        "to build the static UI served from here, or `make ui-dev` for the Next.js "
        "dev server with hot reload on :3000 (it targets this backend on :8000).",
        UI_DIST_PATH,
    )

    @app.get("/", include_in_schema=False)
    async def root_fallback() -> dict:
        return {
            "name": global_settings.name,
            "description": global_settings.description,
            "version": __version__,
            "status": "running",
            "ui": "not available",
        }


app.include_router(models_router)
# Confidential-upstream HTTP routes are registered *before* the proxy catch-all
# (like models_router): `/{path:path}` would otherwise claim /v1/confidential/*.
# Registered only when a sidecar is configured.
if global_settings.confidential_sidecar_url:
    app.include_router(confidential_router)
app.include_router(admin_router)
app.include_router(balance_router)
app.include_router(lightning_router)
app.include_router(v2_lightning_router)
app.include_router(deprecated_wallet_router)
app.include_router(providers_router)
if global_settings.confidential_sidecar_url:
    app.include_router(confidential_ws_router)
app.include_router(proxy_router)
