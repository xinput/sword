"""Device tools: dashboard, package explorer and file browser."""

import logging
import posixpath
import re
import secrets
import shlex
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from sword.adb import Result
from sword.config import PACKAGE_RE, Config, ConfigError, Device, Profile, resolve_profile, set_member
from sword.db import Snapshot
from sword.devtools import dashboard as dash
from sword.devtools import files as fs
from sword.devtools import packages as pk
from sword.devtools.live import DeviceOffline, audit, open_device
from sword.web.deps import AppState, ConfigInvalid, get_state, moved, redirect, render, templates
from sword.web.protection import component_package, profile_roles, protection_reason, snapshot_live
from sword.web.routes_devices import device_busy, device_frame

log = logging.getLogger(__name__)
router = APIRouter()

templates.env.filters["uptime"] = dash.fmt_uptime
templates.env.filters["celsius"] = dash.fmt_celsius
templates.env.filters["kb"] = dash.fmt_kb
templates.env.tests["search"] = lambda value, pattern: re.search(pattern, value or "") is not None


def _device(st: AppState, name: str) -> Device:
    if st.config is None:
        raise ConfigInvalid
    try:
        return st.config.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None


def _tab(request: Request, st: AppState, dev: Device, tab: str, template: str, **ctx: Any) -> Response:
    """A full device tab page: the shared device header and tabs plus the tab's own context."""
    ctx.pop("device", None)
    return render(request, template, **device_frame(st, dev), tab=tab, **ctx)


def _dashboard_ctx(st: AppState, device: Device) -> dict:
    """Live read for the dashboard; an offline device gives the reason and the latest snapshot's age."""
    try:
        return {"dash": dash.read_dashboard(st.manager.adb, device, st.config), "offline": None, "snapshot_age": None}
    except DeviceOffline as e:
        with st.sessions() as s:
            snap = s.scalars(
                select(Snapshot)
                .where(Snapshot.device == device.name)
                .order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
            ).first()
        age = None
        if snap is not None:
            taken = snap.taken_at if snap.taken_at.tzinfo else snap.taken_at.replace(tzinfo=UTC)
            age = {"taken_at": snap.taken_at, "ago": dash.fmt_uptime((datetime.now(UTC) - taken).total_seconds())}
        return {"dash": None, "offline": e.reason, "snapshot_age": age}


@router.get("/devices/{name}/dashboard")
def device_dashboard_moved(request: Request, name: str) -> Response:
    return moved(request, f"/devices/{quote(name, safe='')}/live")


@router.get("/devices/{name}/live")
def device_live(request: Request, name: str) -> Response:
    st = get_state(request)
    device = _device(st, name)
    # the page itself never waits for the device: the partial loads on `load`
    return _tab(request, st, device, "live", "device_live.html")


def _live(request: Request, device: Device, template: str, read: Callable[[], dict], **on_error: Any) -> Response:
    """Render a live partial from `read()`. A read that fails (other than offline, which `read` handles) is logged;
    for htmx it answers a 200 error partial (`on_error`: its wrapper, see live_error.html), as htmx swaps only 2xx
    answers and would leave the page on its loading state for good.
    """
    try:
        ctx = read()
    except HTTPException:
        raise
    except Exception:
        log.exception("live read of %s for %s failed", device.name, request.url.path)
        if not request.headers.get("HX-Request"):
            raise
        error = f"Reading {device.name} failed; the server log has the details."
        return render(request, "partials/live_error.html", device=device, error=error, **on_error)
    return render(request, template, device=device, **ctx)


def _live_url(device: Device, part: str) -> str:
    return f"/devices/{quote(device.name, safe='')}/{part}"


@router.get("/devices/{name}/dashboard/live")
def device_dashboard_live(request: Request, name: str) -> Response:
    st = get_state(request)
    device = _device(st, name)
    return _live(
        request,
        device,
        "partials/dashboard_live.html",
        lambda: _dashboard_ctx(st, device),
        wrap_id="live",
        poll=_live_url(device, "dashboard/live"),
        every="10s",
    )


@router.get("/devices/{name}/live/tiles")
def device_live_tiles(request: Request, name: str) -> Response:
    st = get_state(request)
    device = _device(st, name)
    # swapped into #tiles, which keeps polling itself
    return _live(request, device, "partials/device_live_tiles.html", lambda: _dashboard_ctx(st, device))


@router.get("/devices/{name}/card/live")
def device_card_live(request: Request, name: str) -> Response:
    st = get_state(request)
    device = _device(st, name)
    return _live(
        request,
        device,
        "partials/overview_card_live.html",
        lambda: _dashboard_ctx(st, device),
        wrap_class="live-facts",
        poll=_live_url(device, "card/live"),
        every="30s",
        compact=True,
    )


# -- package explorer ------------------------------------------------------------------

CHOICES = ("keep", "disable", "uninstall")
NO_ACTIVITY = "No activities found to run"


def _package(name: str) -> str:
    # before any shell call: the name goes into device commands (quoted as well)
    if not PACKAGE_RE.fullmatch(name):
        raise HTTPException(404, "unknown package")
    return name


def _statuses(status: list[str]) -> set[str]:
    bad = set(status) - set(pk.STATUSES)
    if bad:
        raise HTTPException(400, "status must be one of " + ", ".join(pk.STATUSES))
    return set(status)


def _role(config: Config, prof: Profile, profile: str, pkg: str, live: set[str], roles: dict[str, str]) -> str:
    """keyboard / launcher / protected / app / uninstall / disable / keep from the device's resolved profile."""
    if pkg in roles:
        return roles[pkg]
    if protection_reason(config, profile, pkg, live, {}):
        return "protected"
    if pkg in {config.apps[a].package for a in prof.apps if a in config.apps}:
        return "app"
    if pkg in prof.uninstall:
        return "uninstall"
    return "disable" if pkg in prof.disable else "keep"


def _app_names(config: Config) -> dict[str, str]:
    return {a.package: a.name for a in config.apps.values()}


@router.get("/devices/{name}/packages")
def device_packages(
    request: Request,
    name: str,
    q: str = "",
    status: Annotated[list[str], Query()] = [],  # noqa: B006
) -> Response:
    st = get_state(request)
    device = _device(st, name)
    statuses = _statuses(status)
    # the page itself never waits for the device: the list loads on `load`
    params = [("q", q)] if q else []
    query = urlencode(params + [("status", s) for s in pk.STATUSES if s in statuses])
    return _tab(
        request,
        st,
        device,
        "packages",
        "device_packages.html",
        q=q,
        statuses=statuses,
        all_statuses=pk.STATUSES,
        query=query,
    )


@router.get("/devices/{name}/packages/live")
def device_packages_live(
    request: Request,
    name: str,
    q: str = "",
    status: Annotated[list[str], Query()] = [],  # noqa: B006
) -> Response:
    st = get_state(request)
    device = _device(st, name)
    statuses = _statuses(status)
    config = st.config
    assert config is not None  # _device answered 404 otherwise

    def read() -> dict:
        try:
            found = pk.read_packages(st.manager.adb, device)
        except DeviceOffline as e:
            return {"offline": e.reason, "rows": [], "total": 0}
        live = component_package(found.ime) | component_package(found.home)
        roles = profile_roles(config, device.profile)
        prof = resolve_profile(config, device.profile)
        names = _app_names(config)
        for r in found.rows:
            r.app_name = names.get(r.package)
            r.role = _role(config, prof, device.profile, r.package, live, roles)
        return {"offline": None, "rows": pk.filter_rows(found.rows, q, statuses), "total": len(found.rows)}

    # the filter form targets #packages: the error keeps that wrapper
    return _live(request, device, "partials/packages_live.html", read, wrap_id="packages")


@router.get("/devices/{name}/packages/{package}")
def device_package(request: Request, name: str, package: str) -> Response:
    st = get_state(request)
    device = _device(st, name)
    pkg = _package(package)
    config = st.config
    assert config is not None
    try:
        info = pk.read_package(st.manager.adb, device, pkg)
        offline = None
    except DeviceOffline as e:
        info, offline = None, e.reason
    if info is None and offline is None:
        raise HTTPException(404, f"{pkg} is not on {device.name}")
    prof = resolve_profile(config, device.profile)
    choice = "uninstall" if pkg in prof.uninstall else "disable" if pkg in prof.disable else "keep"
    return _tab(
        request,
        st,
        device,
        "packages",
        "device_package.html",
        pkg=pkg,
        info=info,
        offline=offline,
        app_name=_app_names(config).get(pkg),
        choice=choice,
        choices=CHOICES,
        locked=protection_reason(config, device.profile, pkg, snapshot_live(st.sessions, config, device.profile)),
    )


@router.post("/devices/{name}/packages/{package}/profile")
def package_profile(request: Request, name: str, package: str, choice: Annotated[str, Form()] = "") -> Response:
    """Keep / disable / uninstall via the device's profile: writes config.yaml only, no device lock."""
    st = get_state(request)
    device = _device(st, name)
    pkg = _package(package)
    config = st.config
    assert config is not None
    if choice not in CHOICES:
        raise HTTPException(400, "choice must be keep, disable or uninstall")
    profile = device.profile
    # like the debloat page: the keyboard and launcher of the profile's devices from their latest snapshots
    reason = protection_reason(config, profile, pkg, snapshot_live(st.sessions, config, profile))
    if choice != "keep" and reason:
        raise HTTPException(400, f"{pkg} cannot be disabled or uninstalled: {reason}")

    def apply(c: Config) -> Config:
        # set_member writes deltas for a child profile; keep clears both lists
        set_member(c, profile, "disable", pkg, choice == "disable")
        set_member(c, profile, "uninstall", pkg, choice == "uninstall")
        return c

    try:
        st.update_config(apply)
    except ConfigError as e:
        raise HTTPException(400, "; ".join(e.errors)) from e
    log.info("profile %s: %s set to %s from the package explorer", profile, pkg, choice)
    return redirect(f"/devices/{device.name}/packages/{pkg}", f"profile {profile}: {pkg} set to {choice}")


def _device_write(
    st: AppState,
    device: Device,
    action: str,
    pkg: str,
    run: Callable[[str], str | None],
    back: str | None = None,
) -> Response:
    """Run `run(serial) -> error | None` under the device lock (never waiting) and audit the result.

    409 while a run holds the lock, 503 when the device is offline; a failed command flashes its error. `pkg` is
    the audited target (a package or a path); `back` the page to return to, the package page by default. An
    HTTPException raised by `run` (a refusal) passes through unaudited.
    """
    with st.manager.device_lock(device.name) as held:
        if not held:
            raise HTTPException(409, f"a run is active on {device.name}")
        try:
            error = run(open_device(st.manager.adb, device))
        except DeviceOffline as e:
            audit(st.sessions, device.name, action, pkg, e.reason)
            raise HTTPException(503, f"{device.name} is offline: {e.reason}") from None
    audit(st.sessions, device.name, action, pkg, error)
    url = back or f"/devices/{device.name}/packages/{pkg}"
    return redirect(url, f"{action} {pkg}: ok" if error is None else f"{action} failed: {error}")


def _failure(r: Result) -> str:
    lines = (r.stderr or r.stdout).strip().splitlines()
    return lines[0] if lines else f"exit {r.exit_code}"


@router.post("/devices/{name}/packages/{package}/launch")
def package_launch(request: Request, name: str, package: str) -> Response:
    st = get_state(request)
    device = _device(st, name)
    pkg = _package(package)
    adb = st.manager.adb

    def run(ser: str) -> str | None:
        # TV apps declare LEANBACK_LAUNCHER; phone apps sideloaded onto the Shield only LAUNCHER
        for category in ("LEANBACK_LAUNCHER", "LAUNCHER"):
            r = adb.shell(
                ser, "monkey", "-p", shlex.quote(pkg), "-c", f"android.intent.category.{category}", "1", timeout=10
            )
            if NO_ACTIVITY in r.stdout + r.stderr:
                continue
            return None if r.ok else _failure(r)
        return "no launchable activity"

    return _device_write(st, device, "launch", pkg, run)


@router.post("/devices/{name}/packages/{package}/force-stop")
def package_force_stop(request: Request, name: str, package: str) -> Response:
    st = get_state(request)
    device = _device(st, name)
    pkg = _package(package)
    config = st.config
    assert config is not None
    if reason := protection_reason(config, device.profile, pkg, frozenset(), {}):
        raise HTTPException(400, f"{pkg} cannot be force-stopped: {reason}")
    adb = st.manager.adb

    def run(ser: str) -> str | None:
        # the current keyboard and launcher, read live in one extra shell call; a refusal is not audited
        ime, home = pk.read_live(adb, ser)
        live = component_package(ime) | component_package(home)
        if not live:
            # fail closed: with neither read the check below could not refuse the running keyboard or launcher
            raise HTTPException(400, f"{pkg} cannot be force-stopped: the current keyboard and launcher cannot be read")
        if reason := protection_reason(config, device.profile, pkg, live, {}):
            raise HTTPException(400, f"{pkg} cannot be force-stopped: {reason}")
        r = adb.shell(ser, "am", "force-stop", shlex.quote(pkg), timeout=10)
        return None if r.ok else _failure(r)

    return _device_write(st, device, "force-stop", pkg, run)


# -- file browser ----------------------------------------------------------------------
# reads take no device lock and write no audit rows; writes go through _device_write like the package actions


def _path(raw: str) -> str:
    # before any shell call: the path goes into device commands (quoted as well)
    try:
        return fs.safe_path(raw)
    except fs.PathError as e:
        raise HTTPException(400, str(e)) from None


def _crumbs(path: str) -> list[tuple[str, str]]:
    """(label, query) per folder from the root down to `path`."""
    parts = path[len(fs.ROOT) :].strip("/").split("/") if path != fs.ROOT else []
    crumbs = [(fs.ROOT, urlencode({"path": fs.ROOT}))]
    for i, part in enumerate(parts):
        crumbs.append((part, urlencode({"path": "/".join([fs.ROOT, *parts[: i + 1]])})))
    return crumbs


def _stat(st: AppState, device: Device, path: str) -> tuple[str, fs.FileStat]:
    """Serial and stat of a regular file; 400 outside the root or for a folder, 404 when missing, 503 offline."""
    try:
        ser = open_device(st.manager.adb, device)
        info = fs.read_stat(st.manager.adb, ser, path)
    except fs.PathError as e:
        raise HTTPException(400, str(e)) from None
    except FileNotFoundError:
        raise HTTPException(404, f"{path} not found on {device.name}") from None
    if not info.regular:
        raise HTTPException(400, f"{path} is not a file")
    return ser, info


def _pull(st: AppState, ser: str, remote: str, size: int) -> Path:
    """`adb pull` to a random name under <data>/tmp; the temp file is gone again when this raises."""
    tmp = st.settings.tmp_dir
    tmp.mkdir(parents=True, exist_ok=True)
    # never derived from the remote name
    local = tmp / f"{fs.PULL_PREFIX}{secrets.token_hex(16)}"
    try:
        r = st.manager.adb.pull(ser, remote, local, timeout=fs.transfer_timeout(size))
        if not r.ok:
            raise HTTPException(502, f"adb pull failed: {_failure(r)}")
    except BaseException:
        local.unlink(missing_ok=True)
        raise
    return local


class TempFileResponse(StreamingResponse):
    """Streams a TempStream and closes it however the response ends: done, failed, cancelled or client gone.

    `finally` here runs even when the body iterator never started, which no generator `finally` can promise.
    """

    def __init__(self, stream: fs.TempStream, **kwargs: Any):
        super().__init__(stream, **kwargs)
        self.temp = stream

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.temp.close()


@router.get("/devices/{name}/files")
def device_files(request: Request, name: str, path: str = "") -> Response:
    st = get_state(request)
    device = _device(st, name)
    p = _path(path)
    # the page itself never waits for the device: the listing loads on `load`
    return _tab(request, st, device, "files", "device_files.html", query=urlencode({"path": p}))


@router.get("/devices/{name}/files/live")
def device_files_live(request: Request, name: str, path: str = "") -> Response:
    st = get_state(request)
    device = _device(st, name)
    p = _path(path)
    ctx = {"device": device, "crumbs": _crumbs(p), "entries": [], "offline": None, "error": None}
    try:
        listing = fs.read_listing(st.manager.adb, open_device(st.manager.adb, device), p)
    except DeviceOffline as e:
        return render(request, "partials/files_live.html", **{**ctx, "offline": e.reason})
    except fs.PathError as e:
        status, error = 400, str(e)
    except (FileNotFoundError, NotADirectoryError):
        status, error = 404, f"no such folder: {p}"
    except PermissionError as e:
        status, error = 403, f"cannot list {p}: {e}"
    except fs.ListingFormatError as e:
        status, error = 502, f"cannot list {p}: {e}"
    else:
        paths = {e.name: posixpath.join(p, e.name) for e in listing.entries}
        q = {name: urlencode({"path": full}) for name, full in paths.items()}
        folders = [paths[e.name] for e in listing.entries if e.kind == "dir"]
        return render(
            request,
            "partials/files_live.html",
            **{**ctx, "entries": listing.entries, "q": q, "paths": paths, "folders": folders, "here": p},
        )
    if not request.headers.get("HX-Request"):
        raise HTTPException(status, error)
    # htmx swaps only 2xx answers: the page would stay on "Reading the device"
    up = urlencode({"path": posixpath.dirname(p) if p != fs.ROOT else fs.ROOT})
    return render(request, "partials/files_live.html", **{**ctx, "error": error, "up": up})


@router.get("/devices/{name}/files/view")
def device_file_view(request: Request, name: str, path: str = "") -> Response:
    st = get_state(request)
    device = _device(st, name)
    p = _path(path)
    ctx = {"device": device, "crumbs": _crumbs(posixpath.dirname(p)), "query": urlencode({"path": p})}
    try:
        ser, info = _stat(st, device, p)
    except DeviceOffline as e:
        return _tab(
            request,
            st,
            device,
            "files",
            "device_file_view.html",
            **ctx,
            file_name=posixpath.basename(p),
            offline=e.reason,
            error=None,
        )
    text, error = None, None
    if info.size <= fs.VIEW_LIMIT:
        try:
            local = _pull(st, ser, info.path, info.size)
        except HTTPException as e:
            error = e.detail
        else:
            try:
                # strict: anything that is not UTF-8 is offered as a download instead
                text = local.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                pass
            finally:
                local.unlink(missing_ok=True)
    return _tab(
        request,
        st,
        device,
        "files",
        "device_file_view.html",
        **ctx,
        file_name=posixpath.basename(p),
        offline=None,
        size=info.size,
        text=text,
        error=error,
    )


@router.get("/devices/{name}/files/download")
def device_file_download(request: Request, name: str, path: str = "") -> Response:
    st = get_state(request)
    device = _device(st, name)
    p = _path(path)
    try:
        ser, info = _stat(st, device, p)
    except DeviceOffline as e:
        raise HTTPException(503, f"{device.name} is offline: {e.reason}") from None
    if info.size > fs.DOWNLOAD_LIMIT:
        raise HTTPException(413, f"{p} is larger than 2 GiB")
    local = _pull(st, ser, info.path, info.size)
    try:
        size = local.stat().st_size
    except BaseException:
        local.unlink(missing_ok=True)
        raise
    # RFC 5987: any name, any bytes, without breaking the header
    disposition = f"attachment; filename*=UTF-8''{quote(posixpath.basename(p), safe='')}"
    return TempFileResponse(
        fs.TempStream(local),
        media_type="application/octet-stream",
        headers={"Content-Disposition": disposition, "Content-Length": str(size)},
    )


def _folder_url(device: Device, folder: str) -> str:
    return f"/devices/{device.name}/files?{urlencode({'path': folder})}"


def _file_write(
    st: AppState, device: Device, action: str, target: str, folder: str, op: Callable[[Any, str], Result]
) -> Response:
    """`op(adb, serial) -> Result` as a device write; its refusals map to 400 / 404 / 409 and are not audited."""
    adb = st.manager.adb

    def run(ser: str) -> str | None:
        try:
            r = op(adb, ser)
        except fs.PathError as e:
            raise HTTPException(400, str(e)) from None
        except NotADirectoryError as e:
            raise HTTPException(404, f"no such folder: {e}") from None
        except FileNotFoundError as e:
            raise HTTPException(404, f"{e} not found on {device.name}") from None
        except FileExistsError as e:
            raise HTTPException(409, f"{e} already exists") from None
        return None if r.ok else _failure(r)

    return _device_write(st, device, action, target, run, _folder_url(device, folder))


def _name(raw: str) -> str:
    # before any shell call, like _path
    try:
        return fs.safe_name(raw)
    except fs.PathError as e:
        raise HTTPException(400, str(e)) from None


def _entry_path(raw: str) -> str:
    p = _path(raw)
    if p == fs.ROOT:
        raise HTTPException(400, f"{fs.ROOT} itself cannot be changed")
    return p


@router.post("/devices/{name}/files/delete")
def file_delete(request: Request, name: str, path: Annotated[str, Form()] = "") -> Response:
    st = get_state(request)
    device = _device(st, name)
    p = _entry_path(path)
    return _file_write(st, device, "delete", p, posixpath.dirname(p), lambda adb, ser: fs.delete(adb, ser, p))


@router.post("/devices/{name}/files/rename")
def file_rename(
    request: Request, name: str, path: Annotated[str, Form()] = "", new_name: Annotated[str, Form()] = ""
) -> Response:
    st = get_state(request)
    device = _device(st, name)
    p, new = _entry_path(path), _name(new_name)
    parent = posixpath.dirname(p)
    target = f"{p} -> {posixpath.join(parent, new)}"
    return _file_write(st, device, "rename", target, parent, lambda adb, ser: fs.rename(adb, ser, p, new))


@router.post("/devices/{name}/files/move")
def file_move(
    request: Request, name: str, path: Annotated[str, Form()] = "", target: Annotated[str, Form()] = ""
) -> Response:
    st = get_state(request)
    device = _device(st, name)
    p, t = _entry_path(path), _path(target)
    audit_target = f"{p} -> {fs.move_dest(p, t)}"
    return _file_write(st, device, "move", audit_target, posixpath.dirname(p), lambda adb, ser: fs.move(adb, ser, p, t))


@router.post("/devices/{name}/files/mkdir")
def file_mkdir(
    request: Request, name: str, path: Annotated[str, Form()] = "", new: Annotated[str, Form(alias="name")] = ""
) -> Response:
    # the form field `name` is the new folder; the path parameter `name` is the device
    st = get_state(request)
    device = _device(st, name)
    folder, n = _path(path), _name(new)
    target = posixpath.join(folder, n)
    return _file_write(st, device, "mkdir", target, folder, lambda adb, ser: fs.mkdir(adb, ser, folder, n))


# the most body an upload may send: the file plus room for the boundaries and the small text fields
UPLOAD_BODY_LIMIT = fs.UPLOAD_LIMIT + 1024**2


class _CountedBody:
    """The request body as one async iterator that counts what it read, so a refusal can drain the rest.

    Answering before the client finished sending makes the server close the connection with the body unread, and
    browsers then show a connection reset instead of the answer. `drain()` reads and discards the rest, up to
    UPLOAD_BODY_LIMIT in all.
    """

    def __init__(self, chunks: AsyncIterator[bytes]):
        self._chunks = chunks
        self.read = 0

    def __aiter__(self) -> "_CountedBody":
        return self

    async def __anext__(self) -> bytes:
        chunk = await self._chunks.__anext__()
        self.read += len(chunk)
        return chunk

    async def drain(self) -> None:
        try:
            while self.read <= UPLOAD_BODY_LIMIT:
                await self.__anext__()
        except (StopAsyncIteration, ClientDisconnect):
            pass


@router.post("/devices/{name}/files/upload")
async def file_upload(request: Request, name: str) -> Response:
    """Multipart `file`, `path` (folder), `overwrite`: streamed to <data>/tmp, then pushed under the device lock.

    The body is parsed here, not by FastAPI, so the 2 GiB limit holds while it arrives (413) instead of after the
    whole body sat in a spooled temp file.
    """
    st = get_state(request)
    device = _device(st, name)
    body = _CountedBody(request.stream())
    if await run_in_threadpool(device_busy, st, device.name):
        # refuse before storing anything: a run would only refuse the push after the whole upload
        await body.drain()
        raise HTTPException(409, f"a run is active on {device.name}")
    tmp = st.settings.tmp_dir
    tmp.mkdir(parents=True, exist_ok=True)
    # never derived from the client's name
    local = tmp / f"{fs.PUSH_PREFIX}{secrets.token_hex(16)}"
    try:
        with local.open("xb") as out:
            try:
                up = await fs.receive_upload(body, request.headers.get("content-type", ""), out, fs.UPLOAD_LIMIT)
            except ClientDisconnect:
                # the client is gone mid-body: nothing to push and nobody to answer; the temp file goes in `finally`
                log.info("upload to %s: client disconnected", device.name)
                return Response(status_code=400)
            except fs.UploadTooLarge:
                # past the limit there is nothing more to read: the rest of the body is left unread
                raise HTTPException(413, "the file is larger than 2 GiB") from None
            except ValueError as e:
                await body.drain()
                raise HTTPException(400, str(e)) from None
        if up.filename is None:
            raise HTTPException(400, "no file given")
        folder, n = _path(up.fields.get("path", "")), _name(fs.client_basename(up.filename))
        overwrite = up.fields.get("overwrite", "") not in ("", "0", "false", "off")
        target = posixpath.join(folder, n)
        # blocking adb calls: off the event loop
        return await run_in_threadpool(
            _file_write,
            st,
            device,
            "upload",
            target,
            folder,
            lambda adb, ser: fs.push(adb, ser, local, folder, n, overwrite),
        )
    finally:
        local.unlink(missing_ok=True)
