"""Settings page: the `ns/key = value` rows of a profile, with the current value per device."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select

from sword.config import (
    KEY_RE,
    Config,
    ConfigError,
    Setting,
    drop_setting,
    is_child,
    profile_rows,
    put_setting,
    resolve_profile,
    revert_setting,
)
from sword.db import Snapshot
from sword.web.deps import get_state, redirect, render, require_config

router = APIRouter()

NAMESPACES = ("global", "secure", "system")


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
    # resolved rows; for a child each carries its marker, and rows the child removes are listed too
    rows = [
        {
            "setting": r["item"],
            "id": f"{r['ns']}/{r['key']}",
            "vals": [(n, current[n].get(f"{r['ns']}/{r['key']}", "–")) for n in devices],
            "marker": r["marker"],
            "parent_value": r.get("parent_value"),
        }
        for r in profile_rows(config, profile)["settings"]
    ]
    return render(
        request,
        "settings.html",
        status_code,
        profile=profile,
        parent=config.profiles[profile].extends,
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
    if action not in ("add", "edit", "remove", "revert"):
        raise HTTPException(400, "action must be add, edit, remove or revert")
    if action == "revert":
        if not is_child(config.profiles[profile]):
            raise HTTPException(400, f"profile {profile} is a base profile and has no parent to revert to")
        # rows the child removed are not in the resolved settings but can be reverted
        if not any(f"{r['ns']}/{r['key']}" == orig for r in profile_rows(config, profile)["settings"]):
            raise HTTPException(404, "unknown setting")
    current = resolve_profile(config, profile).settings
    if action in ("edit", "remove") and not any(f"{x.ns}/{x.key}" == orig for x in current):
        raise HTTPException(404, "unknown setting")
    form = {"ns": ns, "key": key, "value": value}
    if action in ("add", "edit"):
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
        o_ns, _, o_key = orig.partition("/")
        if action == "remove":
            drop_setting(c, profile, o_ns, o_key)
        elif action == "revert":
            revert_setting(c, profile, o_ns, o_key)
        else:
            new = Setting(ns=ns, key=key, value=value)  # type: ignore[arg-type]
            if action == "edit" and (ns, key) != (o_ns, o_key):
                prof = c.profiles[profile]
                if not is_child(prof):
                    # a renamed row keeps its position in a base profile, as in v1
                    prof.settings = [new if (x.ns, x.key) == (o_ns, o_key) else x for x in prof.settings]
                    return c
                drop_setting(c, profile, o_ns, o_key)
            put_setting(c, profile, new)
        return c

    try:
        st.update_config(apply)
    except ConfigError as e:
        return _page(request, profile, 400, e.errors, form)
    return redirect(f"/settings?profile={profile}", "settings saved")
