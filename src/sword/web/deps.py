"""Shared web state, config updates, flash messages and template rendering."""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import yaml
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, sessionmaker

from sword import config as cfg
from sword.auth import AuthStore
from sword.config import Config, ConfigError
from sword.runs import RunManager
from sword.scheduler import Scheduler
from sword.settings import Settings
from sword.web import labels
from sword.web.limiter import LoginLimiter

WEB_DIR = Path(__file__).parent
APP_VERSION = version("sword")  # versions the static URLs and the service worker cache
templates = Jinja2Templates(directory=WEB_DIR / "templates")
FLASH = "flash"


def _localzone() -> Any:
    """The zone timestamps are displayed in; `None` means the machine's local zone (a seam for tests)."""
    return None


def local(value: datetime) -> datetime:
    """Stored timestamps are naive UTC: read them as UTC and show them in local time."""
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return aware.astimezone(_localzone())


def _ts(value: Any) -> str:
    return local(value).strftime("%Y-%m-%d %H:%M:%S") if value else "–"


templates.env.filters["ts"] = _ts
templates.env.globals["app_version"] = APP_VERSION


def _when(value: Any) -> str:
    """Short time for lists: 07:11 today, Yesterday, else 25 Oct."""
    if not value:
        return "–"
    shown = local(value)
    days = (local(datetime.now(UTC)).date() - shown.date()).days
    if days == 0:
        return shown.strftime("%H:%M")
    if days == 1:
        return "Yesterday"
    return shown.strftime("%-d %b")


templates.env.filters["when"] = _when
templates.env.filters["plain_summary"] = labels.plain_failure
templates.env.filters["action_label"] = lambda code: labels.ACTION_LABELS.get(code, code)
templates.env.globals["describe_step"] = labels.describe
templates.env.globals["display_value"] = labels.display
templates.env.globals["names_for"] = labels.names_for


@dataclass
class CatalogCache:
    """In-memory (app, source, abi) -> (version, error) results, successes and errors alike."""

    ttl: float = 3600.0
    clock: Callable[[], float] = time.monotonic
    entries: dict[tuple, tuple[float, str | None, str | None]] = field(default_factory=dict)

    def get(self, key: tuple) -> tuple[str | None, str | None] | None:
        hit = self.entries.get(key)
        if hit is None or self.clock() - hit[0] >= self.ttl:
            return None
        return hit[1], hit[2]

    def put(self, key: tuple, version: str | None, error: str | None) -> None:
        self.entries[key] = (self.clock(), version, error)

    def clear(self) -> None:
        self.entries.clear()


@dataclass
class AppState:
    settings: Settings
    config: Config | None
    config_error: list[str]
    manager: RunManager
    scheduler: Scheduler
    sessions: sessionmaker[Session]
    sources: Any
    auth: AuthStore
    limiter: LoginLimiter
    catalog_cache: CatalogCache = field(default_factory=CatalogCache)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def update_config(self, fn: Callable[[Config], Config]) -> None:
        """Apply `fn` to a copy of the config, validate, save, swap and reload the scheduler.

        Raises ConfigError when the result is invalid; nothing is saved then.
        """
        if self.config is None:
            raise ConfigError(self.config_error)
        with self._lock:
            new = fn(self.config.model_copy(deep=True))
            validated = cfg.parse(yaml.safe_dump(cfg.to_data(new), sort_keys=False))
            cfg.save(self.settings.config_path, validated)
            if validated.apps != self.config.apps:
                # cached catalog results are keyed by app id: an edited source must not show the old version
                self.catalog_cache.clear()
            self.config = validated
            self.scheduler.reload()

    def replace_config(self, new: Config) -> None:
        """Save an already validated config (e.g. an import), swap it in and reload the scheduler."""
        with self._lock:
            cfg.save(self.settings.config_path, new)
            self.catalog_cache.clear()  # an import may define different apps under the same ids
            self.config = new
            self.config_error = []
            if self.scheduler.running:
                self.scheduler.reload()
            else:  # the app started with an invalid config, so the scheduler never ran
                self.scheduler.start()


class ConfigInvalid(Exception):
    """A page that needs the config while config.yaml is invalid: shown as the banner page, not a 404."""


def get_state(request: Request) -> AppState:
    return request.app.state.sword


def require_config(request: Request) -> Config:
    """Dependency for mutating routes: 409 while config.yaml is invalid."""
    st = get_state(request)
    if st.config is None:
        raise HTTPException(409, "config.yaml is invalid: " + "; ".join(st.config_error))
    return st.config


def redirect(url: str, flash: str | None = None) -> RedirectResponse:
    resp = RedirectResponse(url, status_code=303)
    if flash:
        resp.set_cookie(FLASH, quote(flash), httponly=True, samesite="lax", max_age=60)
    return resp


def moved(request: Request, to: str) -> RedirectResponse:
    """301 for a renamed GET page; the query string travels along (bookmarks keep their filters)."""
    query = request.url.query
    return RedirectResponse(f"{to}?{query}" if query else to, status_code=301)


NAV_PREFIXES = (
    ("/devices", "devices"),
    ("/profiles", "profiles"),
    ("/debloat", "profiles"),
    ("/settings", "profiles"),
    ("/apps", "apps"),
    ("/activity", "activity"),
    ("/runs", "activity"),
    ("/backups", "backups"),
    ("/system", "system"),
    ("/more", "more"),
)


def nav_for(path: str) -> str:
    """The navigation section a page belongs to, from its path."""
    if path == "/":
        return "overview"
    return next((key for prefix, key in NAV_PREFIXES if path == prefix or path.startswith(prefix + "/")), "")


def _next_fire(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except Exception:  # noqa: BLE001 - the footer must never break a page
        return None


def render(request: Request, name: str, status_code: int = 200, **ctx: Any) -> Response:
    st = get_state(request)
    # only a full page shows (and so consumes) the flash: an htmx partial, e.g. a poll from another tab, would
    # delete it unseen
    raw = None if request.headers.get("HX-Request") else request.cookies.get(FLASH)
    ctx.setdefault("nav", nav_for(request.url.path))
    ctx.update(
        next_apply=_next_fire(st.scheduler.next_run),
        next_check=_next_fire(st.scheduler.next_check),
        state=st,
        config=st.config,
        config_error=st.config_error,
        flash=unquote(raw) if raw else None,
        path=request.url.path,
    )
    resp = templates.TemplateResponse(request, name, ctx, status_code=status_code)
    if raw:
        resp.delete_cookie(FLASH)
    return resp
