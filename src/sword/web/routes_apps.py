"""Apps catalog, add by URL, edit, delete and profile assignment."""

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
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
from sword.db import Run, Snapshot, StepRow
from sword.executor import TAG_TARGET, RollbackSpec, RunRequest
from sword.sources import ApkInfo, SourceError, list_release_assets, suggest_source
from sword.sources.models import tag_version
from sword.web.deps import AppState, get_state, redirect, render, require_config

log = logging.getLogger(__name__)
router = APIRouter()

DEFAULT_ABI = "arm64-v8a"
UNIVERSAL = "universal"
GITHUB_RE = re.compile(
    r"https://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)(?:/releases(?:/latest)?)?/?"
)
KINDS = ("github", "url", "playstore")
# how often and how long a rollback with "block" waits for its runs before it takes back unused blocks
BLOCK_POLL = 2.0
BLOCK_WAIT = 4 * 3600.0
# run statuses of a rollback that went through (the app is on the target version now)
ROLLED_BACK = ("ok", "changed", "partial")


@dataclass
class _Claim:
    """A blocked version that rollbacks still in flight want kept blocked."""

    count: int = 0  # rollbacks in flight that roll a device off this version
    owned: bool = False  # a rollback added the block (not the user): it may take it back out
    keep: bool = False  # a device left this version: the block stays


# (app id, version) -> claim; the last rollback to settle decides whether an owned block is taken back out
_claims: dict[tuple[str, str], _Claim] = {}
_claims_lock = threading.Lock()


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
            if not (form.get("package") or "").strip():
                raise ConfigError(["Play Store apps need a package"])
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


def probe(st: AppState, app: App, abi: str) -> tuple[ApkInfo, str]:
    """Resolve and fetch once; return the APK manifest info and the downloaded file name. Raises SourceError."""
    release = st.sources.resolve("new", app, abi)
    path = st.sources.fetch_apk(release, getattr(app.source, "extract", None))
    return st.sources.apk_info(path), release.url.rstrip("/").rsplit("/", 1)[-1]


def with_package(st: AppState, form: dict[str, Any]) -> dict[str, Any]:
    """The form with an empty package read from the APK (GitHub and URL sources)."""
    if form.get("kind") == "playstore" or (form.get("package") or "").strip():
        return form
    app = build_app({**form, "name": form.get("name") or "new", "package": "new.app"})
    try:
        info, _ = probe(st, app, first_abi(st))
    except SourceError as e:
        raise ConfigError([f"cannot read the package from the APK: {e}"]) from e
    return {**form, "package": info.package}


def prefill(st: AppState, form: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Fill package and name from the APK the form resolves to; errors are returned, not raised."""
    try:
        app = build_app({**form, "name": form.get("name") or "new", "package": "new.app"})
        info, _ = probe(st, app, first_abi(st))
    except (ConfigError, SourceError) as e:
        errors = e.errors if isinstance(e, ConfigError) else [str(e)]
        return form, [f"cannot read the APK, enter the package by hand: {'; '.join(errors)}"]
    return {**form, "package": info.package, "name": info.label or form.get("name", "")}, []


def verify(st: AppState, app: App) -> None:
    """Reject an app whose APK package differs from the entered package."""
    if isinstance(app.source, PlaystoreSource):
        return
    try:
        info, _ = probe(st, app, first_abi(st))
    except SourceError as e:
        raise ConfigError([f"cannot verify the APK: {e}"]) from e
    if info.package != app.package:
        raise ConfigError([f"APK package {info.package} does not match {app.package}"])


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
                "rollback": not isinstance(app.source, PlaystoreSource),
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
def new_app_form(request: Request) -> Response:
    # auto-detect downloads server side, so it is a POST (CSRF-guarded); a GET only shows the empty form
    return _form_page(request)


@router.post("/apps/new")
def new_app(request: Request, url: Annotated[str, Form()] = "") -> Response:
    if not url.strip():
        return _form_page(request)
    st = get_state(request)
    try:
        kind, target = detect_url(url)
    except ConfigError as e:
        return _form_page(request, 400, form={"kind": "github"}, errors=e.errors)
    if kind == "url":
        name = target.rstrip("/").rsplit("/", 1)[-1]
        form, errors = prefill(st, {"kind": "url", "url": target, "name": name.removesuffix(".apk")})
        return _form_page(request, form=form, errors=errors)
    form = {"kind": "github", "repo": target, "name": target.split("/")[1]}
    try:
        tag, assets = list_release_assets(target, token=st.settings.github_token)
    except Exception as e:  # noqa: BLE001 - network and API failures are shown in the form
        return _form_page(request, form=form, errors=[f"cannot list the latest release of {target}: {e}"])
    suggestion = suggest_source(assets, first_abi(st))
    if not suggestion.patterns:
        errors = [f"release {tag} of {target} has no Android APK; enter an asset pattern under Advanced"]
        return _form_page(request, form=form, errors=errors, assets=assets, tag=tag)
    form |= {"patterns": "\n".join(suggestion.patterns), "extract": suggestion.extract or ""}
    form, errors = prefill(st, form)
    return _form_page(request, form=form, errors=errors, assets=assets, tag=tag)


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
        info, asset = probe(st, app, first_abi(st))
        result = {
            "ok": True,
            "asset": asset,
            "package": info.package,
            "version": info.version_name,
            "matches": not package or info.package == package,
        }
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
    kind: Annotated[str, Form()],
    package: Annotated[str, Form()] = "",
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
        form = with_package(st, form)
        app = build_app(form)
        verify(st, app)

        def add(c: Config) -> Config:
            # the id is picked under the config lock: two adds of the same name never overwrite each other
            c.apps[unique_id(app.name, set(c.apps))] = app
            return c

        st.update_config(add)
    except ConfigError as e:
        return _form_page(request, 400, form=form, errors=e.errors)
    return redirect("/apps", f"added app {app.name}")


def _put(c: Config, app_id: str, app: App) -> Config:
    # the form has no fields for them: an edit keeps the blocked versions and permissions of the stored app
    old = c.apps.get(app_id)
    if old is not None:
        app = app.model_copy(update={"skip": list(old.skip), "permissions": list(old.permissions)})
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
    kind: Annotated[str, Form()],
    package: Annotated[str, Form()] = "",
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
        form = with_package(st, form)
        app = build_app(form)
        verify(st, app)

        def save(c: Config) -> Config:
            if app_id not in c.apps:
                raise KeyError(app_id)  # deleted meanwhile: an edit never brings it back
            return _put(c, app_id, app)

        st.update_config(save)
    except KeyError as e:
        raise HTTPException(404, "unknown app") from e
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
    next_: Annotated[str, Form(alias="next")] = "",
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
    # the profile's Apps tab sends next=profile to come back to it
    target = f"/profiles/{quote(profile, safe='')}/apps" if next_ == "profile" else "/apps"
    return redirect(target, f"{app} {verb} profile {profile}")


# -- rollback and blocked versions --------------------------------------------------------------


def _rollback_app(request: Request, app_id: str) -> App:
    app = _existing(request, app_id)
    if isinstance(app.source, PlaystoreSource):
        raise HTTPException(400, "Play Store apps cannot be rolled back")
    return app


def _rollback_context(st: AppState, app_id: str, app: App) -> dict[str, Any]:
    """Offered targets and devices of the rollback form; the POST validates against the same targets.

    Targets: cached versions first, then history releases that are not cached; blocked versions are left out.
    `offered` also hides the versions installed on the profile devices; devices are preselected against its first
    entry, never against a hidden one. Devices without the app installed are not preselected (nothing to roll back).
    History is listed for the ABI of the first preselected device (else of the first device with a snapshot).
    """
    assert st.config is not None
    cfg_ = st.config
    snaps = {d.name: _latest_snapshot(st, d.name) for d in cfg_.devices}
    installed = {n: ((s.app_versions or {}).get(app_id) if s is not None else None) for n, s in snaps.items()}
    in_profile = {d.name: app_id in resolve_profile(cfg_, d.profile).apps for d in cfg_.devices}
    pre = [d.name for d in cfg_.devices if in_profile[d.name]]
    abi = next((snaps[n].abi for n in [*pre, *snaps] if snaps[n] is not None and snaps[n].abi), None)
    error = note = None
    history = []
    if abi is None:
        note = "No device snapshot yet, so only universal cached versions are listed. Run a check first."
    else:
        try:
            history = list(st.sources.history(app_id, app, abi))
        except SourceError as e:
            log.info("no history for %s: %s", app_id, e)
            error = "GitHub not reachable, showing cached versions only"
    # a version cached for `abi` that is a GitHub release goes by its tag: each device then matches the asset for
    # its own ABI (from its cache, else downloaded) instead of failing on another ABI's cache
    tags: dict[str, str] = {}
    for h in history:
        known = h.cached_version or getattr(h, "version", None)
        if known is not None:
            tags.setdefault(known, h.tag)
    options: list[dict[str, Any]] = []
    for e in st.sources.cache.entries(app_id):
        if e.abi in (abi, UNIVERSAL) and e.version not in app.skip:
            if any(o["version"] == e.version for o in options):
                continue
            value = TAG_TARGET + tags[e.version] if e.version in tags else e.version
            options.append({"value": value, "version": e.version, "label": e.version, "cached": True})
    for h in history:
        # blocked and installed versions are versionNames: compare the asset's versionName when known,
        # else the tag without its "v" (v1.2.3 -> 1.2.3)
        version = getattr(h, "version", None) or tag_version(h.tag)
        if h.cached_version is not None or version in app.skip:
            continue
        if any(o["value"] == TAG_TARGET + h.tag for o in options):
            continue
        label = h.tag + (" (pre-release)" if h.prerelease else "")
        # the tag, not this ABI's asset URL: each device matches the asset for its own ABI
        options.append({"value": TAG_TARGET + h.tag, "version": version, "label": label, "cached": False})
    preselected = {n for n in pre if installed[n] is not None}
    hidden = {installed[n] for n in preselected}
    offered = [o for o in options if o["version"] not in hidden]
    newest = offered[0]["version"] if offered else None
    return {
        "options": options,
        "offered": offered,
        "history_error": error,
        "note": note,
        "installed": installed,
        "devices": [
            {
                "name": d.name,
                "installed": installed[d.name] or "–",
                "checked": in_profile[d.name] and installed[d.name] not in (None, newest),
            }
            for d in cfg_.devices
        ],
    }


@router.get("/apps/{app_id}/rollback")
def rollback_form(request: Request, app_id: str) -> Response:
    app = _rollback_app(request, app_id)
    ctx = _rollback_context(get_state(request), app_id, app)
    ctx["options"] = ctx.pop("offered")
    return render(request, "app_rollback.html", 200, app_id=app_id, app=app, **ctx)


@router.post("/apps/{app_id}/rollback")
def rollback_submit(
    request: Request,
    app_id: str,
    cfgd: Annotated[Config, Depends(require_config)],
    target: Annotated[str, Form()],
    device: Annotated[list[str] | None, Form()] = None,
    block: Annotated[str, Form()] = "",
    allow_data_loss: Annotated[str, Form()] = "",
    allow_signer_change: Annotated[str, Form()] = "",
) -> Response:
    app = _rollback_app(request, app_id)
    st = get_state(request)
    ctx = _rollback_context(st, app_id, app)
    chosen = next((o for o in ctx["options"] if o["value"] == target), None)
    if chosen is None:
        # a cached version by its versionName (a form from before it was offered by tag)
        chosen = next((o for o in ctx["options"] if o["cached"] and o["version"] == target), None)
    if chosen is None:
        raise HTTPException(400, "unknown rollback target")
    target = chosen["value"]
    names = list(dict.fromkeys(device or []))
    if not names or any(n not in ctx["installed"] for n in names):
        raise HTTPException(400, "select at least one configured device")
    missing = [n for n in names if ctx["installed"][n] is None]
    if missing:
        # nothing to roll back there; refused before any skip entry is written or any run starts
        raise HTTPException(400, f"{app.name} is not installed on {', '.join(missing)}; an apply installs it")
    new: list[str] = []
    wanted: list[str] = []
    if block:
        # every version this rollback moves devices off, blocked already or not: a block another rollback added
        # must not be taken back out while this one still needs it
        wanted = list(
            dict.fromkeys(v for n in names if (v := ctx["installed"][n]) and v not in (target, chosen["version"]))
        )
        new = [v for v in wanted if v not in app.skip]
        _claim(app_id, wanted, new)
        if new:
            # written before the runs start: their config copy must already block it, or the re-read after the
            # rollback reports the newer version as an update
            try:
                st.update_config(lambda c: _add_skip(c, app_id, new))
            except KeyError as e:
                _release(st, app_id, wanted, set(), drop=False)
                raise HTTPException(404, "unknown app") from e
            except ConfigError as e:
                _release(st, app_id, wanted, set(), drop=False)
                return _list_page(request, 400, e.errors)
    spec = RollbackSpec(app_id, target, bool(allow_data_loss), bool(allow_signer_change))
    reqs = [RunRequest(kind="rollback", device=n, trigger="manual", rollback=spec) for n in names]
    try:
        ids, busy = st.manager.start_many(reqs)
    except BaseException:
        if wanted:
            _release(st, app_id, wanted, set())
        raise
    if not ids and wanted:
        # every device was busy: nothing rolled back, so nothing this rollback added may stay blocked
        _release(st, app_id, wanted, set())
    elif wanted:
        # a failed rollback (e.g. INSTALL_FAILED_VERSION_DOWNGRADE) leaves the device on the version just blocked:
        # once the runs are done, a block no device actually left behind is taken back out
        started = dict(zip([n for n in names if n not in busy], ids, strict=False))
        versions = {n: ctx["installed"][n] for n in started}
        threading.Thread(
            target=_settle_blocks,
            args=(st, app_id, started, versions, new),
            kwargs={"wanted": wanted, "claimed": True},
            name=f"rollback-blocks-{app_id}",
            daemon=True,
        ).start()
    msg = f"rolling {app_id} back to {chosen['version']} on {len(ids)} device(s)"
    if busy:
        msg += f"; busy, skipped: {', '.join(busy)}"
    return redirect("/activity", msg)


def _add_skip(c: Config, app_id: str, versions: list[str]) -> Config:
    if app_id not in c.apps:
        raise KeyError(app_id)  # deleted since the form was read
    c.apps[app_id].skip += [v for v in versions if v not in c.apps[app_id].skip]
    return c


def _drop_skip(c: Config, app_id: str, versions: list[str]) -> Config:
    if app_id in c.apps:  # deleted meanwhile: nothing left to unblock
        c.apps[app_id].skip = [v for v in c.apps[app_id].skip if v not in versions]
    return c


def _drop_blocks(st: AppState, app_id: str, versions: list[str]) -> None:
    try:
        st.update_config(lambda c: _drop_skip(c, app_id, versions))
    except ConfigError:
        log.exception("cannot take the rollback block of %s back out", app_id)


def _claim(app_id: str, wanted: list[str], new: list[str]) -> None:
    """Register a rollback in flight that wants `wanted` blocked; it added `new` itself."""
    with _claims_lock:
        for v in wanted:
            claim = _claims.setdefault((app_id, v), _Claim())
            claim.count += 1
            if v in new:
                claim.owned = True


def _disown(app_id: str, versions: list[str]) -> None:
    """The user changed the block of `versions` themselves: no rollback may take it back out any more."""
    with _claims_lock:
        for v in versions:
            if (claim := _claims.get((app_id, v))) is not None:
                claim.owned = False


def _check_owned(st: AppState, app_id: str, versions: list[str]) -> None:
    """A claimed block that is gone from the config was removed by the user: a later re-add is theirs."""
    app = st.config.apps.get(app_id) if st.config is not None else None
    skip = set(app.skip) if app is not None else set()
    _disown(app_id, [v for v in versions if v not in skip])


def _release(st: AppState, app_id: str, wanted: list[str], left: set[str], drop: bool = True) -> list[str]:
    """This rollback is done: `left` are the versions its devices moved off. Takes back out (and returns) the blocks
    a rollback added that no device left, once no other rollback in flight still claims them."""
    out: list[str] = []
    with _claims_lock:
        for v in wanted:
            claim = _claims.get((app_id, v))
            if claim is None:
                continue
            claim.count -= 1
            if v in left or not drop:
                claim.keep = True
            if claim.count <= 0:
                del _claims[(app_id, v)]
                if claim.owned and not claim.keep:
                    out.append(v)
    if out:
        _drop_blocks(st, app_id, out)
    return out


def _left(st: AppState, app_id: str, device: str, run_id: int, status: str, version: str | None) -> bool:
    """Whether the rollback run moved `device` off `version`: it went through, or it failed after it changed the
    device (an uninstall already done, or the app not on that version any more in the re-read after the run)."""
    if status in ROLLED_BACK:
        return True
    with st.sessions() as s:
        run = s.get(Run, run_id)
        if run is None:
            return False
        uninstalled = s.scalars(
            select(StepRow.id).where(
                StepRow.run_id == run_id, StepRow.action == "uninstall_pkg", StepRow.status == "ok"
            )
        ).first()
        if uninstalled is not None:
            return True
        snap = s.scalars(
            select(Snapshot)
            .where(Snapshot.device == device, Snapshot.taken_at >= run.started_at)
            .order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
        ).first()
        if snap is None:
            return False
        return (snap.app_versions or {}).get(app_id) != version


def _settle_blocks(
    st: AppState,
    app_id: str,
    started: dict[str, int],
    installed: dict[str, str | None],
    new: list[str],
    poll: float | None = None,
    wait: float | None = None,
    wanted: list[str] | None = None,
    claimed: bool = False,
) -> list[str]:
    """Wait for the rollback runs `started` (device -> run id), then unblock each of `new` that no device left.

    Only blocks this rollback added (`new`) are ever taken back out, and only when no other rollback still in
    flight wants them, the user did not remove (and maybe re-add) them meanwhile, and no device of any of those
    rollbacks left the version. `wanted` (default `new`) are all the versions this rollback moves devices off;
    `claimed` when the caller registered them already. Returns the versions unblocked. Never raises: it runs in
    its own thread.
    """
    wanted = list(new) if wanted is None else wanted
    if not claimed:
        _claim(app_id, wanted, new)
    left: set[str] = set()
    done = False
    try:
        deadline = time.monotonic() + (BLOCK_WAIT if wait is None else wait)
        while True:
            _check_owned(st, app_id, wanted)
            with st.sessions() as s:
                rows = s.query(Run.id, Run.status).filter(Run.id.in_(list(started.values()))).all()
            status = dict(rows)
            if len(status) < len(set(started.values())):
                log.warning("rollback runs of %s not found; leaving the blocks %s", app_id, new)
                return _release(st, app_id, wanted, left, drop=False)
            if all(v != "running" for v in status.values()):
                break
            if time.monotonic() >= deadline:
                log.warning("rollback runs of %s still running; leaving the blocks %s", app_id, new)
                return _release(st, app_id, wanted, left, drop=False)
            time.sleep(BLOCK_POLL if poll is None else poll)
        _check_owned(st, app_id, wanted)
        left = {
            v
            for n, rid in started.items()
            if (v := installed.get(n)) is not None and _left(st, app_id, n, rid, status[rid], v)
        }
        done = True
        return _release(st, app_id, wanted, left)
    except Exception:
        log.exception("cannot settle the rollback blocks of %s", app_id)
        if not done:
            try:
                _release(st, app_id, wanted, left, drop=False)
            except Exception:
                log.exception("cannot release the rollback claims of %s", app_id)
        return []


@router.post("/apps/{app_id}/skip/remove")
def remove_skip(
    request: Request, app_id: str, cfgd: Annotated[Config, Depends(require_config)], version: Annotated[str, Form()]
) -> Response:
    _existing(request, app_id)

    def change(c: Config) -> Config:
        if app_id not in c.apps:
            raise KeyError(app_id)  # deleted since the check above
        c.apps[app_id].skip = [v for v in c.apps[app_id].skip if v != version]
        return c

    try:
        get_state(request).update_config(change)
    except KeyError as e:
        raise HTTPException(404, "unknown app") from e
    except ConfigError as e:
        return _list_page(request, 400, e.errors)
    # the user's own decision: a rollback in flight that added this block no longer owns it
    _disown(app_id, [version])
    return redirect("/apps", f"{version} is no longer blocked for {app_id}")
