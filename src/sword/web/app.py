import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from sword import config as cfg
from sword.adb import Adb, ensure_pubkey
from sword.auth import AuthStore, new_setup_code, setup_code_path
from sword.config import Config, ConfigError, PlaystoreSource
from sword.db import init_db
from sword.devtools import files
from sword.notify import notifier_from_config
from sword.runs import RunManager
from sword.scheduler import Scheduler
from sword.settings import Settings
from sword.sources import Sources
from sword.web import (
    routes_apps,
    routes_auth,
    routes_backups,
    routes_config,
    routes_debloat,
    routes_devices,
    routes_devtools,
    routes_logs,
    routes_nav,
    routes_profiles,
    routes_pwa,
    routes_runs,
    routes_settings,
)
from sword.web.auth import AuthGate
from sword.web.deps import WEB_DIR, AppState, ConfigInvalid, redirect, render
from sword.web.guard import Guard, parse_hosts
from sword.web.limiter import LoginLimiter

log = logging.getLogger(__name__)

V1_MIGRATED = ".v1-migrated"  # marker in cache/apk: the one-time v1 cache migration is done


def create_app(
    settings: Settings | None = None,
    *,
    adb: Any = None,
    sources: Any = None,
    notifier_factory: Any = None,
) -> FastAPI:
    settings = settings or Settings()
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    settings.cache_dir.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # file browser temp files a crash left behind
        files.sweep_tmp(settings.tmp_dir)
        real_adb = adb
        if real_adb is None:
            real_adb = Adb(settings.adb_key_file)
            try:
                ensure_pubkey(settings.adb_key_file, settings.cache_dir)
            except Exception as e:  # noqa: BLE001 - a missing adb binary must not stop the app
                log.warning("cannot prepare the adb public key: %s", e)
        real_sources = sources or Sources(settings.cache_dir, settings.github_token)

        if not settings.config_path.exists():
            cfg.save(settings.config_path, Config())
        config: Config | None = None
        config_error: list[str] = []
        try:
            config = cfg.load(settings.config_path)
        except ConfigError as e:
            config_error = e.errors
            log.error("config.yaml is invalid: %s", e)
            # the banner and the log are easy to miss, and no scheduled run happens until the config is fixed
            threading.Thread(
                target=_notify_config_invalid,
                args=(notifier_factory or notifier_from_config, settings.config_path, e.errors),
                daemon=True,
            ).start()

        if config is not None:
            _migrate_v1_cache(real_sources, settings.cache_dir, config)

        sessions = init_db(settings.db_path)
        auth = AuthStore(sessions)
        if not auth.claimed():
            code = new_setup_code(settings.data_dir)
            log.warning(
                "sword is not set up yet: open /setup and enter the setup code %s (also in %s)",
                code,
                setup_code_path(settings.data_dir),
            )
        holder: dict[str, AppState] = {}
        manager = RunManager(
            lambda: holder["state"].config,  # type: ignore[arg-type,return-value]
            real_adb,
            real_sources,
            sessions,
            settings,
            notifier_factory or notifier_from_config,
        )
        scheduler = Scheduler(manager, lambda: holder["state"].config)  # type: ignore[arg-type,return-value]
        state = AppState(
            settings, config, config_error, manager, scheduler, sessions, real_sources, auth, LoginLimiter()
        )
        holder["state"] = state
        app.state.sword = state

        manager.startup()
        if config is not None:
            scheduler.start()
        try:
            yield
        finally:
            scheduler.shutdown()
            # wait: the engine is disposed on the next line, and a notification waiter still
            # reading the DB would die with it (see RunManager._waiters)
            manager.shutdown(wait=True)
            sessions.kw["bind"].dispose()

    app = FastAPI(title="S.W.O.R.D.", lifespan=lifespan)
    allowed_hosts = parse_hosts(settings.allowed_hosts)
    if "*" in allowed_hosts:
        log.warning("SWORD_ALLOWED_HOSTS is not set: any host name is accepted, which allows DNS rebinding")
    # the last middleware added is the outermost: Guard must run before the login gate
    app.add_middleware(AuthGate)
    app.add_middleware(Guard, allowed_hosts=allowed_hosts)
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    app.include_router(routes_devices.router)
    app.include_router(routes_runs.router)
    app.include_router(routes_apps.router)
    app.include_router(routes_devtools.router)
    for module in (
        routes_debloat,
        routes_settings,
        routes_profiles,
        routes_backups,
        routes_logs,
        routes_config,
        routes_pwa,
        routes_auth,
        routes_nav,
    ):
        app.include_router(module.router)

    @app.exception_handler(ConfigInvalid)
    def config_invalid(request: Request, exc: ConfigInvalid) -> Response:
        return render(request, "config_invalid.html")

    @app.exception_handler(StarletteHTTPException)
    async def form_error(request: Request, exc: StarletteHTTPException) -> Response:
        # a plain browser form POST would otherwise land on a bare JSON error page
        if browser_form_post(request):
            return redirect(back_url(request), str(exc.detail))
        return await http_exception_handler(request, exc)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


def browser_form_post(request: Request) -> bool:
    """A POST a browser sent as a page navigation (a plain form submit), not htmx, fetch or an API client."""
    if request.method != "POST" or request.headers.get("HX-Request"):
        return False
    return "text/html" in request.headers.get("accept", "")


def back_url(request: Request) -> str:
    """Path (and query) of the page the form was on, from the Referer; the overview otherwise.

    Only the Referer's path and query are used, never its host: behind a proxy that rewrites Host the two hosts
    never match, and a redirect to a local path cannot leave the app anyway. A path that is not local (`//host`)
    or not under the root path sword is mounted at is ignored; the overview then gets the root path too.
    """
    root = request.scope.get("root_path", "").rstrip("/")
    ref = urlsplit(request.headers.get("referer", ""))
    if ref.scheme in ("http", "https"):
        local = ref.path + (f"?{ref.query}" if ref.query else "")
        if routes_auth.safe_next(local) == local and (not root or ref.path == root or ref.path.startswith(root + "/")):
            return local
    return root + "/"


def _notify_config_invalid(notifier_factory: Any, path: Path, errors: list[str]) -> None:
    """Send the config errors found at startup to the ntfy topic of the (invalid) config; never raises."""
    try:
        ntfy = cfg.load_ntfy(path)
        if ntfy is None:
            return
        notifier = notifier_factory(Config(ntfy=ntfy))
        if notifier is None:
            return
        with closing(notifier):
            lines = errors[:10] + ([f"... and {len(errors) - 10} more"] if len(errors) > 10 else [])
            notifier.send(
                "S.W.O.R.D.: config.yaml is invalid",
                "Scheduled runs are stopped until it is fixed.\n" + "\n".join(lines),
                "high",
            )
    except Exception:
        log.exception("cannot send the invalid-config notification")


def _migrate_v1_cache(sources: Any, cache_dir: Path, config: Config) -> None:
    """Move v1 flat cache files into the versioned APK cache once (skipped while the config is invalid).

    Flat files written after the marker are download staging of `Sources.fetch_apk` and stay where they are.
    """
    marker = cache_dir / "apk" / V1_MIGRATED
    if marker.exists():
        return
    app_for_package = {
        a.package: app_id for app_id, a in config.apps.items() if not isinstance(a.source, PlaystoreSource)
    }
    try:
        moved = sources.cache.migrate_v1(cache_dir, app_for_package.get)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError as e:
        log.warning("cannot migrate the v1 APK cache: %s", e)
        return
    if moved:
        log.info("moved %d v1 cached APKs into the versioned cache", moved)
