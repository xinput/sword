"""Request guard: refuses cross-site writes and unknown Host headers, and adds security headers.

The login session is a cookie the browser sends on its own, so a page that can make the logged-in browser send a
request to sword can drive adb with it. The guard (which runs before the login gate) closes two ways in:

- CSRF: any web page can auto-submit a form to sword. Writes are refused unless the browser says the request
  came from sword's own pages (`Sec-Fetch-Site`, with `Origin` as the fallback for older browsers).
- DNS rebinding: a page whose host name re-resolves to sword is same-origin to the browser and can read
  responses. Only the `SWORD_ALLOWED_HOSTS` allowlist stops that, as the Host header is the attacker's name.
"""

import logging
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def parse_hosts(value: str) -> list[str]:
    """`SWORD_ALLOWED_HOSTS`: comma-separated names; `.example.com` also allows its subdomains; `*` allows all."""
    return [h.strip().lower() for h in value.split(",") if h.strip()]


def host_name(host: str) -> str:
    """The name part of a Host header: drops the port, keeps an IPv6 literal without its brackets."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:].partition("]")[0]
    return host.rpartition(":")[0] if host.count(":") == 1 else host


def host_allowed(host: str, allowed: list[str]) -> bool:
    if "*" in allowed:
        return True
    name = host_name(host)
    if not name:
        return False
    return any(name == a or (a.startswith(".") and (name.endswith(a) or name == a[1:])) for a in allowed)


def same_origin(headers: Headers) -> bool:
    """True unless the browser marks the request as coming from another site.

    Requests with neither header (curl, scripts) are allowed: they are not driven by a web page.
    """
    site = headers.get("sec-fetch-site")
    if site is not None:
        return site in ("same-origin", "none")
    origin = headers.get("origin")
    if origin is None:
        return True
    if origin == "null":
        return False
    return urlsplit(origin).netloc.lower() == headers.get("host", "").strip().lower()


class Guard:
    def __init__(self, app: ASGIApp, allowed_hosts: list[str]):
        self.app = app
        self.allowed_hosts = allowed_hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        problem = None
        if not host_allowed(headers.get("host", ""), self.allowed_hosts):
            problem = 400, "unknown host; add it to SWORD_ALLOWED_HOSTS"
        elif scope["method"] not in SAFE_METHODS and not same_origin(headers):
            problem = 403, "cross-site request refused"
        if problem is not None:
            log.warning("%s %s refused: %s", scope["method"], scope["path"], problem[1])
            await PlainTextResponse(problem[1], status_code=problem[0], headers=SECURITY_HEADERS)(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                for k, v in SECURITY_HEADERS.items():
                    if k not in out:
                        out[k] = v
            await send(message)

        await self.app(scope, receive, send_with_headers)
