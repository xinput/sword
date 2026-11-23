"""Debloat page: per-package keep / disable / uninstall choices stored in a profile."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlencode

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from sword.adb import serial
from sword.config import (
    PACKAGE_RE,
    Config,
    ConfigError,
    Device,
    profile_rows,
    resolve_profile,
    set_member,
)
from sword.db import Snapshot
from sword.state import DeviceState, read_state
from sword.web.deps import AppState, ConfigInvalid, get_state, local, redirect, render, require_config
from sword.web.protection import component_package, profile_roles, protection_reason, snapshot_live
from sword.web.routes_profiles import profile_frame

log = logging.getLogger(__name__)
router = APIRouter()

LIVE_BUDGET = 10.0  # seconds to get a device connected before falling back to the snapshot
LIVE_INTERVAL = 1.0
CHOICES = ("keep", "disable", "uninstall")


@dataclass
class Source:
    """Where the package list of the page comes from."""

    known: frozenset[str]
    installed: frozenset[str]
    disabled: frozenset[str]
    ime: str | None
    home: str | None
    live: bool
    taken_at: datetime | None = None


def _latest_snapshot(st: AppState, device: str) -> Snapshot | None:
    with st.sessions() as s:
        return s.scalars(
            select(Snapshot).where(Snapshot.device == device).order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
        ).first()


def _from_snapshot(snap: Snapshot) -> Source:
    pk = snap.packages or {}
    return Source(
        frozenset(pk.get("known", [])),
        frozenset(pk.get("installed", [])),
        frozenset(pk.get("disabled", [])),
        snap.ime,
        snap.home,
        False,
        snap.taken_at,
    )


def _from_state(state: DeviceState) -> Source:
    return Source(state.known, state.installed, state.disabled, state.default_ime, state.home, True)


class _Budget:
    """Adb wrapper: every call gets the remaining time as its timeout; none left raises TimeoutError."""

    def __init__(self, adb: Any, budget: float):
        self.adb = adb
        self.deadline = time.monotonic() + budget

    def left(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(f"device not ready within {LIVE_BUDGET:g} s")
        return left

    def connect(self, ser: str) -> Any:
        return self.adb.connect(ser, timeout=self.left())

    def get_state(self, ser: str) -> str:
        return self.adb.get_state(ser, timeout=self.left())

    def shell(self, ser: str, *args: str, timeout: float | None = None) -> Any:
        return self.adb.shell(ser, *args, timeout=self.left())


def _live_state(st: AppState, device: Device, config: Config) -> DeviceState:
    """Connect and read the device within LIVE_BUDGET in total. Blocking; raises on any failure."""
    adb = _Budget(st.manager.adb, LIVE_BUDGET)
    ser = serial(device.host, device.port)
    adb.connect(ser)
    while adb.get_state(ser) != "device":
        adb.left()
        time.sleep(min(LIVE_INTERVAL, adb.left()))
        adb.connect(ser)
    return read_state(adb, ser, config, config.profile_for(device))


def _sources(st: AppState, config: Config, profile: str) -> dict[str, Source]:
    """Latest snapshot of every device using the profile (no device reads)."""
    out = {}
    for d in config.devices:
        if d.profile == profile and (snap := _latest_snapshot(st, d.name)) is not None:
            out[d.name] = _from_snapshot(snap)
    return out


def _pick(
    config: Config, profile: str, device: str, has_snapshot: Callable[[str], bool] = lambda name: False
) -> tuple[str, Device | None]:
    """Profile and source device; without an explicit device, the first one that was ever read wins."""
    if not profile:
        profile = default_profile(config)
    if profile not in config.profiles:
        raise HTTPException(404, "unknown profile")
    candidates = [d for d in config.devices if d.profile == profile]
    if device:
        try:
            chosen = config.device(device)
        except KeyError:
            raise HTTPException(404, "unknown device") from None
        if chosen.profile != profile:
            raise HTTPException(400, f"device {device} does not use profile {profile}")
        return profile, chosen
    read = [d for d in candidates if has_snapshot(d.name)]
    return profile, (read or candidates or [None])[0]


GROUPS = {"keep": "kept", "disable": "disabled", "uninstall": "removed"}
NOTES_FILE = Path(__file__).parent / "package_notes.yaml"


@cache
def load_notes() -> dict[str, str]:
    """Bundled one-line notes per package (config.yaml comments do not survive a web save)."""
    return yaml.safe_load(NOTES_FILE.read_text()) or {}


def _device_state(src: Source, pkg: str) -> str | None:
    if pkg in component_package(src.home):
        return "Home"
    if pkg in component_package(src.ime):
        return "Keyboard"
    if pkg not in src.known:
        return None
    if pkg not in src.installed:
        return "Removed"
    return "Disabled" if pkg in src.disabled else "Enabled"


def on_devices(pkg: str, sources: dict[str, Source]) -> str:
    """Where a package stands on the profile's devices: "Disabled on 2 of 2", "Removed on Deck" or "–"."""
    states = {name: _device_state(src, pkg) for name, src in sources.items()}
    states = {n: st for n, st in states.items() if st is not None}
    if not states:
        return "–"
    by_state: dict[str, list[str]] = {}
    for name, st in states.items():
        by_state.setdefault(st, []).append(name)
    if len(by_state) == 1:
        ((st, names),) = by_state.items()
        return f"{st} on {len(names)} of {len(sources)}"
    # mixed: name the devices that differ from the most common state (on a tie, from Enabled)
    common = max(by_state, key=lambda st: (len(by_state[st]), st == "Enabled"))
    return "; ".join(f"{st} on {', '.join(names)}" for st, names in sorted(by_state.items()) if st != common)


def _rows(config: Config, profile: str, src: Source | None, sources: dict[str, Source] | None = None) -> list[dict]:
    prof = resolve_profile(config, profile)
    current = {**{p: "disable" for p in prof.disable}, **{p: "uninstall" for p in prof.uninstall}}
    # child provenance per package: (list, marker); removed parent packages are listed too
    marks: dict[str, list[tuple[str, str]]] = {}
    for field, section in profile_rows(config, profile).items():
        if field in ("disable", "uninstall"):
            for r in section:
                if r["marker"] is not None:
                    marks.setdefault(r["item"], []).append((field, r["marker"]))
    extras = (component_package(src.ime) | component_package(src.home)) if src else set()
    roles = profile_roles(config, profile)
    notes = load_notes()
    app_names = {a.package: a.name for a in config.apps.values()}
    rows = []
    for pkg in sorted((src.known if src else frozenset()) | set(current) | set(marks)):
        if src is None or pkg not in src.known:
            status = "not on device"
        elif pkg not in src.installed:
            status = "removed"
        elif pkg in src.disabled:
            status = "disabled"
        else:
            status = "installed"
        reason = protection_reason(config, profile, pkg, extras, roles)
        choice = current.get(pkg, "keep")
        rows.append(
            {
                "pkg": pkg,
                "status": status,
                "choice": choice,
                "protected": reason,
                "marks": marks.get(pkg, []),
                "note": notes.get(pkg) or app_names.get(pkg),
                "on_devices": on_devices(pkg, sources or {}),
                "group": "protected" if reason else GROUPS[choice],
            }
        )
    return rows


def default_profile(config: Config) -> str:
    return config.devices[0].profile if config.devices else next(iter(config.profiles), "")


@router.get("/debloat")
def debloat_moved(request: Request, profile: str = "", device: str = "") -> Response:
    config = get_state(request).config
    if config is None:
        raise ConfigInvalid
    # a target computed from the config can change, so only an explicit profile is a permanent move
    status = 301 if profile else 302
    profile = profile or default_profile(config)
    url = f"/profiles/{quote(profile, safe='')}/debloat"
    return RedirectResponse(f"{url}?{urlencode({'device': device})}" if device else url, status_code=status)


@router.get("/profiles/{profile}/debloat")
def debloat(request: Request, profile: str, device: str = "") -> Response:
    st = get_state(request)
    config = st.config
    frame = profile_frame(config, profile)
    assert config is not None
    profile, dev = _pick(config, profile, device, lambda name: _latest_snapshot(st, name) is not None)
    note = None
    src: Source | None = None
    if dev is not None:
        if dev.name in st.manager.active():
            snap = _latest_snapshot(st, dev.name)
            src = _from_snapshot(snap) if snap else None
            note = f"A run is active on {dev.name}; showing the latest snapshot instead of connecting."
            if snap is None:
                note += " No snapshot exists yet."
        else:
            try:
                src = _from_state(_live_state(st, dev, config))
            except Exception as e:  # noqa: BLE001 - any failure falls back to the snapshot
                log.info("debloat live read of %s failed: %s", dev.name, e)
                snap = _latest_snapshot(st, dev.name)
                if snap is None:
                    note = f"Device not reachable and no snapshot exists yet for {dev.name}. Run a plan first."
                else:
                    src = _from_snapshot(snap)
                    note = f"device not reachable, showing snapshot from {local(snap.taken_at):%Y-%m-%d %H:%M:%S}"
    return render(
        request,
        "profile_debloat.html",
        **frame,
        tab="debloat",
        profile=profile,
        device=dev,
        devices=[d for d in config.devices if d.profile == profile],
        rows=_rows(config, profile, src, _sources(st, config, profile)) if src is not None or dev is None else [],
        note=note,
        has_source=src is not None,
    )


@router.post("/debloat")
async def save_debloat(request: Request, config: Annotated[Config, Depends(require_config)]) -> Response:
    form = await request.form()
    profile = str(form.get("profile", ""))
    # one radio group per package: field `r:<package>` = keep | disable | uninstall
    items = [(k.removeprefix("r:"), str(v)) for k, v in form.multi_items() if k.startswith("r:")]
    return await run_in_threadpool(_save, request, config, profile, items)


def _save(request: Request, config: Config, profile: str, items: list[tuple[str, str]]) -> Response:
    st = get_state(request)
    if profile not in config.profiles:
        raise HTTPException(404, "unknown profile")
    picks: dict[str, str] = {}
    for pkg, what in items:
        # the device can list dotless system packages such as "android"; config cannot hold them, so keep is a no-op
        if what == "keep" and not PACKAGE_RE.fullmatch(pkg):
            continue
        if not PACKAGE_RE.fullmatch(pkg):
            raise HTTPException(400, f"{pkg!r} is not a valid package name")
        if what not in CHOICES:
            raise HTTPException(400, f"choice for {pkg} must be keep, disable or uninstall")
        picks[pkg] = what
    # keyboard and launcher of the devices using this profile (from the latest snapshots) are protected too
    extras = snapshot_live(st.sessions, config, profile)
    roles = profile_roles(config, profile)
    bad = sorted(p for p, c in picks.items() if c != "keep" and protection_reason(config, profile, p, extras, roles))
    if bad:
        raise HTTPException(400, "protected packages cannot be disabled or uninstalled: " + ", ".join(bad))

    def apply(c: Config) -> Config:
        # set_member keeps base lists in v1 order (append new, drop deselected) and writes deltas for a child
        for pkg, what in picks.items():
            set_member(c, profile, "disable", pkg, what == "disable")
            set_member(c, profile, "uninstall", pkg, what == "uninstall")
        return c

    try:
        st.update_config(apply)
    except ConfigError as e:
        raise HTTPException(400, "; ".join(e.errors)) from e
    return redirect(f"/profiles/{quote(profile, safe='')}/debloat", "debloat choices saved")
