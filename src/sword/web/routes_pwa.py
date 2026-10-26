"""PWA: web app manifest, service worker (app shell only) and the offline page."""

from importlib.metadata import version

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from sword.web.deps import WEB_DIR, templates

router = APIRouter()
APP_VERSION = version("sword")
FONTS = ["inter-400", "inter-500", "inter-600", "space-grotesk-600", "jetbrains-mono-400"]
ICONS = ["icon-192.png", "icon-512.png", "icon-512-maskable.png", "apple-touch-icon.png", "favicon-32.png"]
PRECACHE = [
    "/static/sword.css",
    "/static/sword.js",
    "/static/htmx.min.js",
    *(f"/static/fonts/{f}.woff2" for f in FONTS),
    *(f"/static/icons/{i}" for i in [*ICONS, "logo-emblem.png", "wordmark.png"]),
    "/offline",
]


@router.get("/manifest.webmanifest")
def manifest() -> Response:
    return FileResponse(WEB_DIR / "static/manifest.webmanifest", media_type="application/manifest+json")


@router.get("/sw.js")
def service_worker(request: Request) -> Response:
    resp = templates.TemplateResponse(
        request, "sw.js", {"version": APP_VERSION, "precache": PRECACHE}, media_type="text/javascript"
    )
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@router.get("/offline")
def offline(request: Request) -> Response:
    return templates.TemplateResponse(request, "offline.html", {})


@router.get("/favicon.ico")
def favicon() -> Response:
    return RedirectResponse("/static/icons/favicon-32.png", status_code=301)
