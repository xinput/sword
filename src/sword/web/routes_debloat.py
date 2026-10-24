"""Debloat page: per-package keep / disable / uninstall choices stored in a profile."""

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy import select

from sword.adb import serial
from sword.config import (
    PACKAGE_RE,
    Config,
    ConfigError,
    Device,
    is_protected,
    profile_rows,
    resolve_profile,
    set_member,
)
from sword.db import Snapshot
from sword.state import DeviceState, read_state
from sword.web.deps import AppState, get_state, redirect, render, require_config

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


def _pkg(component: str | None) -> set[str]:
    """Package part of `pkg/.Class` (IME id, home activity)."""
    if not component:
        return set()
    return {component.split("/", 1)[0].strip()} - {""}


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


def _pick(config: Config, profile: str, device: str) -> tuple[str, Device | None]:
    if not profile:
        profile = config.devices[0].profile if config.devices else next(iter(config.profiles), "")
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
    return profile, (candidates[0] if candidates else None)


def _profile_roles(config: Config, profile: str) -> dict[str, str]:
    """Packages of the profile's configured keyboard and launcher apps -> lock reason."""
    prof = resolve_profile(config, profile)
    roles: dict[str, str] = {}
    for role, app_id in (("keyboard", prof.keyboard), ("launcher", prof.launcher.app if prof.launcher else None)):
        if app_id is not None and app_id in config.apps:
            roles[config.apps[app_id].package] = f"{role} of profile {profile}"
    return roles


def _rows(config: Config, profile: str, src: Source | None) -> list[dict]:
    prof = resolve_profile(config, profile)
    current = {**{p: "disable" for p in prof.disable}, **{p: "uninstall" for p in prof.uninstall}}
    # child provenance per package: (list, marker); removed parent packages are listed too
    marks: dict[str, list[tuple[str, str]]] = {}
    for field, section in profile_rows(config, profile).items():
        if field in ("disable", "uninstall"):
            for r in section:
                if r["marker"] is not None:
                    marks.setdefault(r["item"], []).append((field, r["marker"]))
    extras = (_pkg(src.ime) | _pkg(src.home)) if src else set()
    roles = _profile_roles(config, profile)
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
        reason = None
        if pkg in roles:
            reason = roles[pkg]
        elif is_protected(pkg, config, extras):
            reason = "current keyboard or launcher" if pkg in extras else "protected package"
        rows.append(
            {
                "pkg": pkg,
                "status": status,
                "choice": current.get(pkg, "keep"),
                "protected": reason,
                "marks": marks.get(pkg, []),
            }
        )
    return rows


@router.get("/debloat")
def debloat(request: Request, profile: str = "", device: str = "") -> Response:
    st = get_state(request)
    config = st.config
    if config is None:
        return render(request, "debloat.html", profile="", device=None, devices=[], profiles=[], rows=[], note=None)
    profile, dev = _pick(config, profile, device)
    parent = config.profiles[profile].extends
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
                    note = f"device not reachable, showing snapshot from {snap.taken_at:%Y-%m-%d %H:%M:%S}"
    return render(
        request,
        "debloat.html",
        profile=profile,
        parent=parent,
        device=dev,
        devices=[d for d in config.devices if d.profile == profile],
        profiles=list(config.profiles),
        rows=_rows(config, profile, src) if src is not None or dev is None else [],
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
        if not PACKAGE_RE.fullmatch(pkg):
            raise HTTPException(400, f"{pkg!r} is not a valid package name")
        if what not in CHOICES:
            raise HTTPException(400, f"choice for {pkg} must be keep, disable or uninstall")
        picks[pkg] = what
    # keyboard and launcher of the devices using this profile (from the latest snapshots) are protected too
    extras: set[str] = set()
    for d in config.devices:
        if d.profile == profile and (snap := _latest_snapshot(st, d.name)) is not None:
            extras |= _pkg(snap.ime) | _pkg(snap.home)
    extras |= set(_profile_roles(config, profile))
    bad = sorted(p for p, c in picks.items() if c != "keep" and is_protected(p, config, extras))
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
    return redirect(f"/debloat?profile={profile}", "debloat choices saved")
