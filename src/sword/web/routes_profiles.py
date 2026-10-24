from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response

from sword.config import Config, ConfigError, children_of, copy_profile, is_child, profile_rows
from sword.web.deps import get_state, redirect, render, require_config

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


def _detail_page(request: Request, name: str, status_code: int = 200, errors: list[str] | None = None):
    cfg = get_state(request).config
    if cfg is None or name not in cfg.profiles:
        raise HTTPException(404, "unknown profile")
    p = cfg.profiles[name]
    return render(
        request,
        "profile.html",
        status_code,
        pname=name,
        child=is_child(p),
        parent=p.extends,
        rows=profile_rows(cfg, name),
        errors=errors or [],
    )


@router.get("/profiles")
def profiles(request: Request) -> Response:
    return _list_page(request)


@router.get("/profiles/{name}")
def profile_detail(request: Request, name: str) -> Response:
    return _detail_page(request, name)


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
    return redirect(f"/profiles/{quote(new_name, safe='')}", f"copied {name} to {new_name}")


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
