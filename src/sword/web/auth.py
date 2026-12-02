"""Deny-by-default login gate: every path outside a short allowlist needs the API token or a session cookie.

Pure ASGI (SSE responses must not be buffered); it runs inside `Guard`. How the request was authenticated is left in
`scope["state"]["auth"]` ("session" or "token"), so account routes can refuse the API token. Authenticated responses
get `Cache-Control: private, no-store` unless the route set its own, so no shared or disk cache keeps them.
"""

import logging
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request, cookie_parser
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

try:
    from starlette._utils import get_route_path  # what Starlette's router matches on: root_path stripped
except ImportError:  # private helper; same logic if a Starlette release drops it

    def get_route_path(scope: Scope) -> str:
        path, root = scope["path"], scope.get("root_path", "")
        if root and path.startswith(root) and path[len(root) : len(root) + 1] in ("/", ""):
            return path[len(root) :]
        return path


from sword.auth import COOKIE, AuthStore

log = logging.getLogger(__name__)

PUBLIC_PATHS = frozenset(
    {"/login", "/setup", "/healthz", "/manifest.webmanifest", "/sw.js", "/offline", "/favicon.ico"}
)
PUBLIC_PREFIXES = ("/static/",)


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def forwarded_untrusted(scope: Scope, headers: Headers) -> bool:
    """True when the request carries X-Forwarded-For that uvicorn did not apply.

    uvicorn keeps the header either way. For a trusted proxy it replaces `scope["client"]` with one of the
    forwarded addresses; for an untrusted one the client stays the proxy's own address.
    """
    forwarded = headers.get("x-forwarded-for")
    if forwarded is None:
        return False
    client = scope.get("client")
    return client is None or client[0] not in {h.strip() for h in forwarded.split(",")}


def auth_kind(request: Request) -> str | None:
    """How the middleware authenticated this request: "session", "token" or None."""
    return request.scope.get("state", {}).get("auth")


def session_token(request: Request) -> str | None:
    """The raw session token of a request authenticated by its session cookie, else None."""
    return request.cookies.get(COOKIE) if auth_kind(request) == "session" else None


def is_navigation(headers: Headers) -> bool:
    """A top-level browser page load or plain form submit (as opposed to fetch, htmx, SSE or a script)."""
    mode = headers.get("sec-fetch-mode")
    if mode is not None:
        return mode == "navigate"
    return "text/html" in headers.get("accept", "") and "hx-request" not in headers


def _bearer(headers: Headers) -> str | None:
    scheme, _, token = headers.get("authorization", "").partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


def _cookie(headers: Headers) -> str | None:
    # the parser behind `request.cookies`, so the middleware and `session_token` read the same value
    return cookie_parser(headers.get("cookie", "")).get(COOKIE) or None


def _check(auth: AuthStore, bearer: str | None, cookie: str | None) -> tuple[str | None, bool]:
    """(auth kind or None, claimed). Blocking DB calls: run in a worker thread.

    A session only counts on a claimed install: rows left from before the admin row was removed must not log in.
    """
    if bearer is not None and auth.api_token_valid(bearer):
        return "token", True
    claimed = auth.claimed()
    if claimed and cookie is not None and auth.session_valid(cookie):
        return "session", True
    return None, claimed


class AuthGate:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._warned_forwarded = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":  # no websocket route checks credentials yet: refuse rather than let it through
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = Headers(scope=scope)
        if not self._warned_forwarded and forwarded_untrusted(scope, headers):
            self._warned_forwarded = True
            log.warning(
                "requests carry X-Forwarded-For from a proxy uvicorn does not trust: client IPs (and the login "
                "slow-down) see the proxy's address; set FORWARDED_ALLOW_IPS to the proxy's IP"
            )
        if is_public(get_route_path(scope)):
            await self.app(scope, receive, send)
            return

        app_state = getattr(scope["app"].state, "sword", None)
        if app_state is None:  # lifespan has not run: fail closed
            await PlainTextResponse("not ready", status_code=503)(scope, receive, send)
            return

        kind, claimed = await run_in_threadpool(_check, app_state.auth, _bearer(headers), _cookie(headers))
        if kind is not None:
            scope.setdefault("state", {})["auth"] = kind

            async def send_no_store(message: Message) -> None:
                if message["type"] == "http.response.start":  # headers only: streamed bodies pass untouched
                    headers = MutableHeaders(scope=message)
                    if "cache-control" not in headers:
                        headers["Cache-Control"] = "private, no-store"
                await send(message)

            await self.app(scope, receive, send_no_store)
            return
        await self._refuse(scope, headers, "/login" if claimed else "/setup")(scope, receive, send)

    @staticmethod
    def _refuse(scope: Scope, headers: Headers, target: str) -> Response:
        # `target` and `next` are app paths; the browser needs them under the root path sword is mounted at
        root = scope.get("root_path", "").rstrip("/")
        if is_navigation(headers):
            url = root + target
            if target == "/login" and scope["method"] == "GET":
                query = scope.get("query_string", b"").decode("latin-1")
                url += "?next=" + quote(get_route_path(scope) + ("?" + query if query else ""), safe="")
            return RedirectResponse(url, status_code=303)
        if "hx-request" in headers:
            return PlainTextResponse("login required", status_code=401, headers={"HX-Redirect": root + target})
        return PlainTextResponse("login required", status_code=401)
