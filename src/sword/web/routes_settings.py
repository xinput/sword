"""Settings page: the `ns/key = value` rows of a profile, with the current value per device."""

import re
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select

from sword.config import Config, ConfigError, Setting
from sword.db import Snapshot
from sword.web.deps import get_state, redirect, render, require_config

router = APIRouter()

NAMESPACES = ("global", "secure", "system")
KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _page(request: Request, profile: str, status_code: int = 200, errors: list[str] | None = None, form=None):
    st = get_state(request)
    config = st.config
    if config is None:
        return render(request, "settings.html", status_code, profile="", profiles=[], rows=[], devices=[], errors=[])
    if not profile:
        profile = config.devices[0].profile if config.devices else next(iter(config.profiles), "")
    if profile not in config.profiles:
        raise HTTPException(404, "unknown profile")
    devices = [d.name for d in config.devices if d.profile == profile]
    current: dict[str, dict] = {}
    with st.sessions() as s:
        for name in devices:
            snap = s.scalars(
                select(Snapshot).where(Snapshot.device == name).order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
            ).first()
            current[name] = (snap.settings or {}) if snap else {}
    rows = [
        {
            "setting": x,
            "id": f"{x.ns}/{x.key}",
            "vals": [(n, current[n].get(f"{x.ns}/{x.key}", "–")) for n in devices],
        }
        for x in config.profiles[profile].settings
    ]
    return render(
        request,
        "settings.html",
        status_code,
        profile=profile,
        profiles=list(config.profiles),
        rows=rows,
        devices=devices,
        namespaces=NAMESPACES,
        errors=errors or [],
        form=form or {},
    )


@router.get("/settings")
def settings(request: Request, profile: str = "") -> Response:
    return _page(request, profile)


@router.post("/settings")
def save_setting(
    request: Request,
    profile: Annotated[str, Form()],
    action: Annotated[str, Form()],
    config: Annotated[Config, Depends(require_config)],
    ns: Annotated[str, Form()] = "",
    key: Annotated[str, Form()] = "",
    value: Annotated[str, Form()] = "",
    orig: Annotated[str, Form()] = "",
) -> Response:
    st = get_state(request)
    if profile not in config.profiles:
        raise HTTPException(404, "unknown profile")
    if action not in ("add", "edit", "remove"):
        raise HTTPException(400, "action must be add, edit or remove")
    current = config.profiles[profile].settings
    if action in ("edit", "remove") and not any(f"{x.ns}/{x.key}" == orig for x in current):
        raise HTTPException(404, "unknown setting")
    form = {"ns": ns, "key": key, "value": value}
    if action != "remove":
        errors = []
        if ns not in NAMESPACES:
            errors.append("namespace must be global, secure or system")
        if not KEY_RE.fullmatch(key):
            errors.append(f"key {key!r} may contain only letters, digits and _ . : -")
        if "\n" in value or "\r" in value or "\0" in value:
            errors.append("value must be a single line")
        if not errors and f"{ns}/{key}" != orig and any((x.ns, x.key) == (ns, key) for x in current):
            errors.append(f"{ns}/{key} already exists in profile {profile}")
        if errors:
            return _page(request, profile, 400, errors, form)

    def apply(c: Config) -> Config:
        rows = c.profiles[profile].settings
        if action == "remove":
            rows[:] = [x for x in rows if f"{x.ns}/{x.key}" != orig]
        elif action == "add":
            rows.append(Setting(ns=ns, key=key, value=value))  # type: ignore[arg-type]
        else:
            rows[:] = [
                Setting(ns=ns, key=key, value=value) if f"{x.ns}/{x.key}" == orig else x  # type: ignore[arg-type]
                for x in rows
            ]
        return c

    try:
        st.update_config(apply)
    except ConfigError as e:
        return _page(request, profile, 400, e.errors, form)
    return redirect(f"/settings?profile={profile}", "settings saved")
