from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response

from sword.config import Config, ConfigError, children_of, copy_profile, is_child, profile_rows, resolve_profile
from sword.web.deps import ConfigInvalid, get_state, moved, redirect, render, require_config

router = APIRouter()


def _list_page(request: Request, status_code: int = 200, errors: list[str] | None = None):
    cfg = get_state(request).config
    rows = []
    if cfg is not None:
        for name, p in cfg.profiles.items():
            rows.append(
                {
                    "name": name,
                    "parent": p.extends,
                    "devices": sum(1 for d in cfg.devices if d.profile == name),
                    "children": children_of(cfg, name),
                }
            )
    return render(request, "profiles.html", status_code, rows=rows, errors=errors or [])


def profile_frame(cfg: Config | None, name: str) -> dict:
    """Context of the profile header and tabs, shared by every profile tab; 404 for an unknown profile."""
    if cfg is None:
        raise ConfigInvalid
    if name not in cfg.profiles:
        raise HTTPException(404, "unknown profile")
    p = cfg.profiles[name]
    prof = resolve_profile(cfg, name)
    return {
        "pname": name,
        "parent": p.extends,
        "child": is_child(p),
        "used_by": [d.name for d in cfg.devices if d.profile == name],
        "counts": {
            "debloat": len(prof.disable) + len(prof.uninstall),
            "apps": len(prof.apps),
            "settings": len(prof.settings),
        },
    }


def _tab(request: Request, name: str, tab: str, status_code: int = 200, errors: list[str] | None = None, **ctx):
    cfg = get_state(request).config
    frame = profile_frame(cfg, name)
    assert cfg is not None
    return render(
        request,
        f"profile_{tab}.html",
        status_code,
        **frame,
        tab=tab,
        rows=profile_rows(cfg, name),
        errors=errors or [],
        **ctx,
    )


def _detail_page(request: Request, name: str, status_code: int = 200, errors: list[str] | None = None):
    """Copy and delete errors show on the Apps tab: it needs no device read."""
    return apps_tab(request, name, status_code, errors)


def apps_tab(request: Request, name: str, status_code: int = 200, errors: list[str] | None = None):
    cfg = get_state(request).config
    profile_frame(cfg, name)
    assert cfg is not None
    in_profile = {r["item"] for r in profile_rows(cfg, name)["apps"] if r["marker"] != "removed"}
    others = [(app_id, a) for app_id, a in cfg.apps.items() if app_id not in in_profile]
    return _tab(request, name, "apps", status_code, errors, apps=cfg.apps, others=others)


@router.get("/profiles")
def profiles(request: Request) -> Response:
    return _list_page(request)


@router.get("/profiles/{name}")
def profile_detail(request: Request, name: str) -> Response:
    profile_frame(get_state(request).config, name)
    return moved(request, f"/profiles/{quote(name, safe='')}/debloat")


@router.get("/profiles/{name}/apps")
def profile_apps(request: Request, name: str) -> Response:
    return apps_tab(request, name)


@router.get("/profiles/{name}/keyboard")
def profile_keyboard(request: Request, name: str) -> Response:
    return _tab(request, name, "keyboard")


@router.post("/profiles/{name}/copy")
def copy(
    request: Request,
    name: str,
    new_name: Annotated[str, Form()],
    mode: Annotated[Literal["independent", "extends"], Form()],
    cfgd: Annotated[Config, Depends(require_config)],
) -> Response:
    if name not in cfgd.profiles:
        raise HTTPException(404, "unknown profile")

    def do(c: Config) -> Config:
        try:
            copy_profile(c, name, new_name, mode)
        except ValueError as e:
            raise ConfigError([str(e)]) from e
        return c

    try:
        get_state(request).update_config(do)
    except ConfigError as e:
        return _detail_page(request, name, 400, e.errors)
    return redirect(f"/profiles/{quote(new_name, safe='')}/debloat", f"copied {name} to {new_name}")


@router.post("/profiles/{name}/delete")
def delete(request: Request, name: str, cfgd: Annotated[Config, Depends(require_config)]) -> Response:
    if name not in cfgd.profiles:
        raise HTTPException(404, "unknown profile")
    errors = []
    if kids := children_of(cfgd, name):
        errors.append(f"profile {name!r} is the parent of: {', '.join(kids)}")
    if devs := [d.name for d in cfgd.devices if d.profile == name]:
        errors.append(f"profile {name!r} is used by devices: {', '.join(devs)}")
    if errors:
        return _detail_page(request, name, 400, errors)

    def drop(c: Config) -> Config:
        c.profiles.pop(name, None)
        return c

    try:
        get_state(request).update_config(drop)
    except ConfigError as e:  # the config changed since the checks above (e.g. a device now uses the profile)
        return _detail_page(request, name, 400, e.errors)
    return redirect("/profiles", f"deleted profile {name}")
