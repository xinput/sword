import struct

import pytest

from sword.web.routes_pwa import APP_VERSION


@pytest.fixture
def client(make_client):
    return make_client()


def test_manifest(client):
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/manifest+json")
    m = r.json()
    assert (m["name"], m["short_name"], m["start_url"], m["scope"], m["display"]) == (
        "S.W.O.R.D.",
        "SWORD",
        "/",
        "/",
        "standalone",
    )
    assert m["theme_color"] == m["background_color"] == "#0B0E13"
    sizes = {(i["sizes"], i.get("purpose", "any")) for i in m["icons"]}
    assert {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= sizes


@pytest.mark.parametrize(
    "name,size",
    [
        ("icon-192.png", 192),
        ("icon-512.png", 512),
        ("icon-512-maskable.png", 512),
        ("apple-touch-icon.png", 180),
        ("favicon-32.png", 32),
    ],
)
def test_icon_sizes(client, name, size):
    r = client.get(f"/static/icons/{name}")
    assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", r.content[16:24])
    assert (w, h) == (size, size)


def test_service_worker(client):
    r = client.get("/sw.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/javascript")
    assert r.headers["cache-control"] == "no-cache"
    assert r.headers["service-worker-allowed"] == "/"
    assert f"sword-shell-{APP_VERSION}" in r.text
    assert '"/offline"' in r.text and f'"/static/sword.css?v={APP_VERSION}"' in r.text
    precache = r.text.split("PRECACHE")[1].split("]")[0]
    assert '"/"' not in precache  # no page HTML in the precache list
    assert "/events" in r.text  # explicitly bypassed


def test_offline_page(client):
    r = client.get("/offline")
    assert r.status_code == 200 and "offline" in r.text.lower() and "<script" not in r.text


def test_favicon_redirect(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 301 and r.headers["location"] == "/static/icons/favicon-32.png"
