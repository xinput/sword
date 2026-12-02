"""Login, first-run setup and logout pages."""

import logging
import math
import time
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from sword.auth import COOKIE, SESSION_DAYS, PasswordError, check_password_rules, clear_setup_code, setup_code_valid
from sword.db import LogRow
from sword.web.auth import auth_kind, session_token
from sword.web.deps import AppState, get_state, redirect, templates
from sword.web.routes_config import _page as system_page

log = logging.getLogger(__name__)
router = APIRouter()
FAIL_DELAY = 0.5  # seconds every failed attempt waits, on top of the limiter


def safe_next(value: str | None) -> str:
    """`value` if it is a local path (no scheme, no host, no protocol-relative form), else "/"."""
    if not value or not value.startswith("/") or value[1:2] in ("/", "\\"):
        return "/"
    decoded = unquote(value)
    if decoded[1:2] in ("/", "\\") or any(ord(c) < 32 for c in decoded):
        return "/"
    parts = urlsplit(decoded)
    if parts.scheme or parts.netloc:
        return "/"
    return value


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _cookie_secure(request: Request) -> bool:
    return get_state(request).settings.secure_cookies == "true" or request.url.scheme == "https"


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    secure = _cookie_secure(request)
    response.set_cookie(
        COOKIE,
        token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


def _redirect(url: str) -> Response:
    return _no_store(RedirectResponse(url, status_code=303))


def _page(request: Request, template: str, status: int = 200, headers: dict[str, str] | None = None, **ctx) -> Response:
    resp = templates.TemplateResponse(request, template, ctx, status_code=status, headers=headers)
    return _no_store(resp)


def _throttled(request: Request, template: str, wait: float, **ctx) -> Response:
    seconds = max(1, math.ceil(wait))
    return _page(
        request,
        template,
        429,
        {"Retry-After": str(seconds)},
        error=f"Too many attempts. Try again in {seconds} seconds.",
        **ctx,
    )


def _failed(state: AppState, ip: str) -> None:
    state.limiter.failed(ip)
    time.sleep(FAIL_DELAY)
    log.warning("login failed from %s", ip)
    with state.sessions() as s:
        s.add(LogRow(ts=datetime.now(UTC), level="warn", run_id=None, device=None, message=f"login failed from {ip}"))
        s.commit()


def _start_session(request: Request, state: AppState, ip: str, target: str) -> Response:
    state.limiter.succeeded(ip)
    token = state.auth.new_session(request.headers.get("user-agent", "")[:200], ip)
    resp = _redirect(target)
    set_session_cookie(resp, request, token)
    return resp


@router.get("/login")
def login_page(request: Request, next: str = "") -> Response:
    state = get_state(request)
    if not state.auth.claimed():
        return _redirect("/setup")
    token = request.cookies.get(COOKIE)
    if token is not None and state.auth.session_valid(token):
        return _redirect(safe_next(next))
    return _page(request, "login.html", next=safe_next(next) if next else "", error=None, username="")


@router.post("/login")
def login(
    request: Request,
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "",
) -> Response:
    state = get_state(request)
    if not state.auth.claimed():
        return _redirect("/setup")
    ip = client_ip(request)
    ctx = {"next": safe_next(next) if next else "", "username": username}
    wait = state.limiter.retry_after(ip)
    if wait > 0:
        return _throttled(request, "login.html", wait, **ctx)
    username = username.strip()
    if not state.auth.check_login(username, password):
        _failed(state, ip)
        return _page(request, "login.html", 401, error="Wrong username or password.", **ctx)
    return _start_session(request, state, ip, safe_next(next))


@router.get("/setup")
def setup_page(request: Request) -> Response:
    if get_state(request).auth.claimed():
        return _redirect("/login")
    return _page(request, "setup.html", error=None, username="")


@router.post("/setup")
def setup(
    request: Request,
    code: Annotated[str, Form()] = "",
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    password2: Annotated[str, Form()] = "",
) -> Response:
    state = get_state(request)
    if state.auth.claimed():
        return _redirect("/login")
    ip = client_ip(request)
    ctx = {"username": username}
    wait = state.limiter.retry_after(ip)
    if wait > 0:
        return _throttled(request, "setup.html", wait, **ctx)
    if not setup_code_valid(state.settings.data_dir, code.strip().upper()):
        _failed(state, ip)
        return _page(request, "setup.html", 400, error="Wrong setup code.", **ctx)
    username = username.strip()
    ctx = {"username": username}
    if not username:
        return _page(request, "setup.html", 400, error="Choose a username.", **ctx)
    if password != password2:
        return _page(request, "setup.html", 400, error="The passwords do not match.", **ctx)
    try:
        check_password_rules(password)
    except PasswordError as e:
        return _page(request, "setup.html", 400, error=str(e), **ctx)
    if not state.auth.create_admin(username, password):  # lost a race with another setup
        return _redirect("/login")
    clear_setup_code(state.settings.data_dir)
    return _start_session(request, state, ip, "/")


@router.post("/logout")
def logout(request: Request) -> Response:
    token = session_token(request)
    if token is not None:
        get_state(request).auth.end_session(token)
    resp = _redirect("/login")
    resp.delete_cookie(COOKIE, path="/", secure=_cookie_secure(request), httponly=True, samesite="lax")
    return resp


def require_session(request: Request) -> str:
    """The session token; 403 for a request that came with the API token (anonymous ones never get here)."""
    token = session_token(request)
    if token is None or auth_kind(request) != "session":
        raise HTTPException(403, "this needs a login session, not the API token")
    return token


@router.post("/account/password")
def change_password(
    request: Request,
    token: Annotated[str, Depends(require_session)],
    current: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    password2: Annotated[str, Form()] = "",
) -> Response:
    state = get_state(request)
    ip = client_ip(request)
    wait = state.limiter.retry_after(ip)
    if wait > 0:
        seconds = max(1, math.ceil(wait))
        resp = system_page(request, 429, [f"Too many attempts. Try again in {seconds} seconds."])
        resp.headers["Retry-After"] = str(seconds)
        return _no_store(resp)
    admin = state.auth.admin()
    if admin is None or not state.auth.check_login(admin.username, current):
        _failed(state, ip)
        return _no_store(system_page(request, 400, ["The current password is wrong."]))
    state.limiter.succeeded(ip)
    if password != password2:
        return _no_store(system_page(request, 400, ["The new passwords do not match."]))
    try:
        check_password_rules(password)
    except PasswordError as e:
        return _no_store(system_page(request, 400, [str(e)]))
    state.auth.set_password(password, keep_session=token)
    return _no_store(redirect("/system", "password changed; other sessions signed out"))


@router.post("/account/logout-others")
def logout_others(request: Request, token: Annotated[str, Depends(require_session)]) -> Response:
    n = get_state(request).auth.end_sessions(except_token=token)
    return _no_store(redirect("/system", f"signed out {n} other session{'' if n == 1 else 's'}"))


@router.post("/account/token")
def create_token(request: Request, _: Annotated[str, Depends(require_session)]) -> Response:
    raw = get_state(request).auth.new_api_token()
    return _no_store(system_page(request, new_token=raw))


@router.post("/account/token/revoke")
def revoke_token(request: Request, _: Annotated[str, Depends(require_session)]) -> Response:
    get_state(request).auth.revoke_api_token()
    return _no_store(redirect("/system", "API token revoked"))
