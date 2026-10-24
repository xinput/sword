"""Apps catalog, add by URL, edit, delete and profile assignment."""

import logging
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import ValidationError
from sqlalchemy import select

from sword.config import (
    IDENT_RE,
    App,
    Config,
    ConfigError,
    GithubSource,
    PlaystoreSource,
    UrlSource,
    resolve_profile,
    set_member,
)
from sword.db import Snapshot
from sword.sources import SourceError, list_release_assets, suggest_patterns
from sword.web.deps import AppState, get_state, redirect, render, require_config

log = logging.getLogger(__name__)
router = APIRouter()

DEFAULT_ABI = "arm64-v8a"
GITHUB_RE = re.compile(
    r"https://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)(?:/releases(?:/latest)?)?/?"
)
KINDS = ("github", "url", "playstore")


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64].strip("-")


def unique_id(name: str, existing: set[str]) -> str:
    base = slugify(name)
    if not base or not IDENT_RE.fullmatch(base):
        raise ConfigError([f"cannot derive an app id from the name {name!r}; use letters or digits"])
    candidate, n = base, 2
    while candidate in existing:
        suffix = f"-{n}"
        candidate = base[: 64 - len(suffix)].strip("-") + suffix
        n += 1
    return candidate


def detect_url(url: str) -> tuple[str, str]:
    """Return ("github", "owner/repo") or ("url", url); ConfigError for anything else."""
    url = url.strip()
    m = GITHUB_RE.fullmatch(url)
    if m:
        return "github", f"{m['owner']}/{m['repo']}"
    if re.match(r"https?://[^/\s]+", url):
        return "url", url
    raise ConfigError(["only http(s) URLs are supported"])


def build_app(form: dict[str, Any]) -> App:
    """Build an App from the form values; ConfigError with readable messages when invalid."""
    kind = form.get("kind", "")
    extract = (form.get("extract") or "").strip() or None
    patterns = [p.strip() for p in (form.get("patterns") or "").splitlines() if p.strip()]
    try:
        if kind == "github":
            if not patterns:
                raise ConfigError(["at least one asset pattern is required"])
            source: Any = GithubSource(github=form.get("repo", "").strip(), assets=patterns, extract=extract)
        elif kind == "url":
            source = UrlSource(url=form.get("url", "").strip(), extract=extract)  # type: ignore[arg-type]
        elif kind == "playstore":
            source = PlaystoreSource(playstore=True)
        else:
            raise ConfigError(["source type must be github, url or playstore"])
        return App(name=form.get("name", "").strip(), package=form.get("package", "").strip(), source=source)
    except ValidationError as e:
        raise ConfigError([f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()]) from e


def first_abi(st: AppState) -> str:
    if st.config is None or not st.config.devices:
        return DEFAULT_ABI
    snap = _latest_snapshot(st, st.config.devices[0].name)
    return snap.abi if snap is not None and snap.abi else DEFAULT_ABI


def _latest_snapshot(st: AppState, device: str) -> Snapshot | None:
    with st.sessions() as s:
        return s.scalars(
            select(Snapshot).where(Snapshot.device == device).order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
        ).first()


def probe(st: AppState, app: App, abi: str) -> tuple[str, str]:
    """Resolve and fetch once; return (package, version) read from the APK. Raises SourceError."""
    release = st.sources.resolve("new", app, abi)
    path = st.sources.fetch_apk(release, getattr(app.source, "extract", None))
    info = st.sources.apk_info(path)
    return info.package, info.version_name


def verify(st: AppState, app: App) -> None:
    """Reject an app whose APK package differs from the entered package."""
    if isinstance(app.source, PlaystoreSource):
        return
    try:
        package, _ = probe(st, app, first_abi(st))
    except SourceError as e:
        raise ConfigError([f"cannot verify the APK: {e}"]) from e
    if package != app.package:
        raise ConfigError([f"APK package {package} does not match {app.package}"])


def _used_by(config: Config, app_id: str) -> list[str]:
    used = []
    for name in config.profiles:
        p = resolve_profile(config, name)
        if app_id in p.apps or p.keyboard == app_id or (p.launcher is not None and p.launcher.app == app_id):
            used.append(name)
    return used


def _catalog(st: AppState) -> list[dict]:
    if st.config is None:
        return []
    abi = first_abi(st)
    installed: dict[str, dict] = {}
    for d in st.config.devices:
        snap = _latest_snapshot(st, d.name)
        installed[d.name] = (snap.app_versions or {}) if snap is not None else {}
    resolved = {name: resolve_profile(st.config, name) for name in st.config.profiles}
    rows = []
    for app_id, app in st.config.apps.items():
        latest, error = "–", None
        if isinstance(app.source, PlaystoreSource):
            error = "Play Store app: no APK to resolve"
        else:
            key = (app_id, repr(app.source), abi)
            hit = st.catalog_cache.get(key)
            if hit is None:
                try:
                    version = st.sources.resolve(app_id, app, abi).version
                    hit = (version, None)
                except Exception as e:  # noqa: BLE001 - a broken source must not break the page
                    log.info("cannot resolve %s: %s", app_id, e)
                    hit = (None, str(e) or type(e).__name__)
                st.catalog_cache.put(key, *hit)
            latest = hit[0] or "–"
            error = hit[1]
        rows.append(
            {
                "id": app_id,
                "app": app,
                "latest": latest,
                "error": error,
                "installed": [(d.name, installed[d.name].get(app_id) or "–") for d in st.config.devices],
                "profiles": [(name, app_id in p.apps) for name, p in resolved.items()],
            }
        )
    return rows


def _list_page(request: Request, status_code: int = 200, errors: list[str] | None = None):
    return render(request, "apps.html", status_code, rows=_catalog(get_state(request)), errors=errors or [])


def _form_page(
    request: Request,
    status_code: int = 200,
    *,
    form: dict | None = None,
    errors: list[str] | None = None,
    assets: list[str] | None = None,
    tag: str = "",
    result: dict | None = None,
    app_id: str | None = None,
):
    return render(
        request,
        "app_form.html",
        status_code,
        form=form or {"kind": "github"},
        errors=errors or [],
        assets=assets or [],
        tag=tag,
        result=result,
        app_id=app_id,
    )


@router.get("/apps")
def apps(request: Request) -> Response:
    return _list_page(request)


@router.post("/apps/refresh")
def refresh_catalog(request: Request, _: Annotated[Config, Depends(require_config)]) -> Response:
    get_state(request).catalog_cache.clear()
    return redirect("/apps", "catalog refreshed")


@router.get("/apps/new")
def new_app(request: Request, url: Annotated[str, Query()] = "") -> Response:
    if not url.strip():
        return _form_page(request)
    st = get_state(request)
    try:
        kind, target = detect_url(url)
    except ConfigError as e:
        return _form_page(request, 400, form={"kind": "github"}, errors=e.errors)
    if kind == "url":
        name = target.rstrip("/").rsplit("/", 1)[-1]
        return _form_page(request, form={"kind": "url", "url": target, "name": name.removesuffix(".apk")})
    form = {"kind": "github", "repo": target, "name": target.split("/")[1]}
    try:
        tag, assets = list_release_assets(target, token=st.settings.github_token)
    except Exception as e:  # noqa: BLE001 - network and API failures are shown in the form
        return _form_page(request, form=form, errors=[f"cannot list the latest release of {target}: {e}"])
    form["patterns"] = "\n".join(suggest_patterns(assets, first_abi(st)))
    return _form_page(request, form=form, assets=assets, tag=tag)


@router.post("/apps/test")
def test_app(
    request: Request,
    name: Annotated[str, Form()] = "",
    package: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "github",
    repo: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    patterns: Annotated[str, Form()] = "",
    extract: Annotated[str, Form()] = "",
) -> Response:
    st = get_state(request)
    form = {
        "name": name,
        "package": package,
        "kind": kind,
        "repo": repo,
        "url": url,
        "patterns": patterns,
        "extract": extract,
    }
    result: dict[str, Any]
    try:
        app = build_app({**form, "name": name or "test", "package": package or "test.test"})
        if isinstance(app.source, PlaystoreSource):
            raise SourceError("Play Store apps have no APK to test")
        pkg, version = probe(st, app, first_abi(st))
        result = {"ok": True, "package": pkg, "version": version, "matches": not package or pkg == package}
    except ConfigError as e:
        result = {"ok": False, "message": "; ".join(e.errors)}
    except SourceError as e:
        result = {"ok": False, "message": str(e)}
    if request.headers.get("HX-Request"):
        return render(request, "partials/app_test.html", 200, result=result)
    return _form_page(request, form=form, result=result)


@router.post("/apps")
def create_app(
    request: Request,
    cfgd: Annotated[Config, Depends(require_config)],
    name: Annotated[str, Form()],
    package: Annotated[str, Form()],
    kind: Annotated[str, Form()],
    repo: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    patterns: Annotated[str, Form()] = "",
    extract: Annotated[str, Form()] = "",
) -> Response:
    st = get_state(request)
    form = {
        "name": name,
        "package": package,
        "kind": kind,
        "repo": repo,
        "url": url,
        "patterns": patterns,
        "extract": extract,
    }
    try:
        app = build_app(form)
        app_id = unique_id(app.name, set(cfgd.apps))
        verify(st, app)
        st.update_config(lambda c: _put(c, app_id, app))
    except ConfigError as e:
        return _form_page(request, 400, form=form, errors=e.errors)
    return redirect("/apps", f"added app {app.name}")


def _put(c: Config, app_id: str, app: App) -> Config:
    c.apps[app_id] = app
    return c


def _form_values(app: App) -> dict[str, Any]:
    src = app.source
    form: dict[str, Any] = {"name": app.name, "package": app.package}
    if isinstance(src, GithubSource):
        form |= {"kind": "github", "repo": src.github, "patterns": "\n".join(src.assets), "extract": src.extract or ""}
    elif isinstance(src, UrlSource):
        form |= {"kind": "url", "url": str(src.url), "extract": src.extract or ""}
    else:
        form |= {"kind": "playstore"}
    return form


def _existing(request: Request, app_id: str) -> App:
    st = get_state(request)
    if st.config is None or app_id not in st.config.apps:
        raise HTTPException(404, "unknown app")
    return st.config.apps[app_id]


@router.get("/apps/{app_id}/edit")
def edit_form(request: Request, app_id: str) -> Response:
    return _form_page(request, form=_form_values(_existing(request, app_id)), app_id=app_id)


@router.post("/apps/{app_id}/edit")
def edit_app(
    request: Request,
    app_id: str,
    cfgd: Annotated[Config, Depends(require_config)],
    name: Annotated[str, Form()],
    package: Annotated[str, Form()],
    kind: Annotated[str, Form()],
    repo: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    patterns: Annotated[str, Form()] = "",
    extract: Annotated[str, Form()] = "",
) -> Response:
    _existing(request, app_id)
    st = get_state(request)
    form = {
        "name": name,
        "package": package,
        "kind": kind,
        "repo": repo,
        "url": url,
        "patterns": patterns,
        "extract": extract,
    }
    try:
        app = build_app(form)
        verify(st, app)
        st.update_config(lambda c: _put(c, app_id, app))
    except ConfigError as e:
        return _form_page(request, 400, form=form, errors=e.errors, app_id=app_id)
    return redirect("/apps", f"saved app {app.name}")


@router.post("/apps/{app_id}/delete")
def delete_app(request: Request, app_id: str, cfgd: Annotated[Config, Depends(require_config)]) -> Response:
    _existing(request, app_id)
    st = get_state(request)
    used = _used_by(cfgd, app_id)
    if used:
        return _list_page(request, 400, [f"cannot delete {app_id}: used by profile {', '.join(used)}"])
    st.update_config(lambda c: _with_apps(c, {k: v for k, v in c.apps.items() if k != app_id}))
    return redirect("/apps", f"deleted app {app_id}")


def _with_apps(c: Config, apps_: dict[str, App]) -> Config:
    c.apps = apps_
    return c


@router.post("/profiles/{profile}/apps")
def assign_app(
    request: Request,
    profile: str,
    cfgd: Annotated[Config, Depends(require_config)],
    app: Annotated[str, Form()],
    action: Annotated[str, Form()],
) -> Response:
    if profile not in cfgd.profiles:
        raise HTTPException(404, "unknown profile")
    if app not in cfgd.apps:
        raise HTTPException(404, "unknown app")
    if action not in ("add", "remove"):
        raise HTTPException(400, "action must be add or remove")
    st = get_state(request)

    def change(c: Config) -> Config:
        set_member(c, profile, "apps", app, action == "add")
        return c

    try:
        st.update_config(change)
    except ConfigError as e:
        return _list_page(request, 400, e.errors)
    verb = "added to" if action == "add" else "removed from"
    return redirect("/apps", f"{app} {verb} profile {profile}")
