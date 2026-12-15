"""Config page: schedule, ntfy, protected packages, export and import of config.yaml."""

import logging
import re
from contextlib import closing
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from pydantic import ValidationError

from sword import config as cfg
from sword.config import PROTECTED_FLOOR, Config, ConfigError, Ntfy
from sword.notify import TOKEN_ENV_PREFIX, token_env_allowed
from sword.web.deps import get_state, moved, redirect, render, require_config

log = logging.getLogger(__name__)
router = APIRouter()

MAX_IMPORT = 1024 * 1024
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def _page(
    request: Request,
    status_code: int = 200,
    errors: list[str] | None = None,
    form: dict[str, Any] | None = None,
    new_token: str | None = None,
):
    st = get_state(request)
    config = st.config
    nxt = st.scheduler.next_run() if config is not None and config.schedule else None
    nxt_check = st.scheduler.next_check() if config is not None and config.drift_schedule else None
    admin = st.auth.admin()
    resp = render(
        request,
        "system.html",
        status_code,
        errors=errors or [],
        form=form or {},
        next_run=nxt,
        next_check=nxt_check,
        floor=PROTECTED_FLOOR,
        username=admin.username if admin else "",
        has_api_token=bool(admin and admin.api_token_hash),
        new_token=new_token,
    )
    if new_token:  # the raw token must not linger in any cache
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _messages(e: ValidationError) -> list[str]:
    return [f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()]


@router.get("/config")
def config_moved(request: Request) -> Response:
    return moved(request, "/system")


@router.get("/system")
def config_page(request: Request) -> Response:
    return _page(request)


@router.post("/config/settings")
def save_settings(
    request: Request,
    _: Annotated[Config, Depends(require_config)],
    schedule: Annotated[str, Form()] = "",
    drift_schedule: Annotated[str, Form()] = "",
    notify_updates: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    token_env: Annotated[str, Form()] = "",
    protected: Annotated[str, Form()] = "",
) -> Response:
    """The System page's single Save: schedule, drift check, ntfy and protected list in one update."""
    sched = schedule.strip() or None
    drift = drift_schedule.strip() or None
    notify = bool(notify_updates)  # an unchecked checkbox sends nothing
    url, token_env = url.strip(), token_env.strip() or "NTFY_TOKEN"
    lines = list(dict.fromkeys(ln.strip() for ln in protected.splitlines() if ln.strip()))
    form = {
        "schedule": schedule,
        "drift_schedule": drift_schedule,
        "notify_updates": notify,
        "url": url,
        "token_env": token_env,
        "protected": protected,
    }
    errors: list[str] = []
    if url and not ENV_NAME_RE.fullmatch(token_env):
        errors.append(f"token variable name {token_env!r} is not a valid environment variable name")
    elif url and not token_env_allowed(token_env):
        errors.append(f"token variable name {token_env!r} must start with {TOKEN_ENV_PREFIX}")
    if errors:
        return _page(request, 400, errors, form)

    def apply(c: Config) -> Config:
        c.schedule = sched
        c.drift_schedule = drift
        c.notify_updates = notify
        c.ntfy = Ntfy(url=url, token_env=token_env) if url else None  # type: ignore[arg-type]
        c.protected = lines
        return c

    try:
        get_state(request).update_config(apply)
    except ValidationError as e:
        return _page(request, 400, _messages(e), form)
    except ConfigError as e:
        return _page(request, 400, e.errors, form)
    return redirect("/system", "settings saved")


# The per-section endpoints below stay for scripts and older pages; the System page posts to /config/settings.
@router.post("/config/schedule")
def save_schedule(
    request: Request, _: Annotated[Config, Depends(require_config)], schedule: Annotated[str, Form()] = ""
) -> Response:
    value = schedule.strip() or None

    def apply(c: Config) -> Config:
        c.schedule = value
        return c

    try:
        get_state(request).update_config(apply)
    except ConfigError as e:
        return _page(request, 400, e.errors, {"schedule": schedule})
    return redirect("/system", "schedule saved" if value else "schedule turned off")


@router.post("/config/drift")
def save_drift(
    request: Request,
    _: Annotated[Config, Depends(require_config)],
    drift_schedule: Annotated[str, Form()] = "",
    notify_updates: Annotated[str, Form()] = "",
) -> Response:
    value = drift_schedule.strip() or None
    notify = bool(notify_updates)  # an unchecked checkbox sends nothing

    def apply(c: Config) -> Config:
        c.drift_schedule = value
        c.notify_updates = notify
        return c

    try:
        get_state(request).update_config(apply)
    except ConfigError as e:
        return _page(request, 400, e.errors, {"drift_schedule": drift_schedule, "notify_updates": notify})
    return redirect("/system", "drift check saved" if value else "drift check turned off")


@router.post("/config/ntfy")
def save_ntfy(
    request: Request,
    _: Annotated[Config, Depends(require_config)],
    url: Annotated[str, Form()] = "",
    token_env: Annotated[str, Form()] = "",
) -> Response:
    url, token_env = url.strip(), token_env.strip() or "NTFY_TOKEN"
    form = {"url": url, "token_env": token_env}
    if url and not ENV_NAME_RE.fullmatch(token_env):
        return _page(
            request, 400, [f"token variable name {token_env!r} is not a valid environment variable name"], form
        )
    if url and not token_env_allowed(token_env):
        return _page(request, 400, [f"token variable name {token_env!r} must start with {TOKEN_ENV_PREFIX}"], form)

    def apply(c: Config) -> Config:
        c.ntfy = Ntfy(url=url, token_env=token_env) if url else None  # type: ignore[arg-type]
        return c

    try:
        get_state(request).update_config(apply)
    except ValidationError as e:
        return _page(request, 400, _messages(e), form)
    except ConfigError as e:
        return _page(request, 400, e.errors, form)
    return redirect("/system", "ntfy saved" if url else "ntfy turned off")


@router.post("/config/ntfy/test")
def test_ntfy(request: Request, config: Annotated[Config, Depends(require_config)]) -> Response:
    notifier = get_state(request).manager.notifier_factory(config)
    if notifier is None:
        return redirect("/system", "ntfy is not configured")
    with closing(notifier):
        try:
            ok = notifier.send("S.W.O.R.D. test", "This is a test notification from S.W.O.R.D.", "low")
        except Exception:
            log.exception("ntfy test failed")
            ok = False
    return redirect("/system", "test notification sent" if ok else "test notification failed, see the logs")


@router.post("/config/protected")
def save_protected(
    request: Request, _: Annotated[Config, Depends(require_config)], protected: Annotated[str, Form()] = ""
) -> Response:
    lines = list(dict.fromkeys(ln.strip() for ln in protected.splitlines() if ln.strip()))

    def apply(c: Config) -> Config:
        c.protected = lines
        return c

    try:
        get_state(request).update_config(apply)
    except ConfigError as e:
        return _page(request, 400, e.errors, {"protected": protected})
    return redirect("/system", "protected list saved")


@router.get("/config/export")
def export(request: Request) -> Response:
    data = get_state(request).settings.config_path.read_bytes()
    return Response(
        data, media_type="application/x-yaml", headers={"Content-Disposition": "attachment; filename=config.yaml"}
    )


@router.post("/config/import")
def import_config(request: Request, file: Annotated[UploadFile, File()]) -> Response:
    # no require_config: importing is how an invalid config gets fixed
    data = file.file.read(MAX_IMPORT + 1)
    if len(data) > MAX_IMPORT:
        return _page(request, 413, ["the file is larger than 1 MiB"])
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _page(request, 400, ["the file is not UTF-8 text"])
    try:
        new = cfg.parse(text)
    except ConfigError as e:
        return _page(request, 400, e.errors)
    get_state(request).replace_config(new)
    return redirect("/system", "config imported")
