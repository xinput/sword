import re

import pytest

from sword.web.auth import PUBLIC_PATHS


def state(client):
    return client.app.state.sword


@pytest.mark.parametrize(
    ("path", "status", "location"),
    [
        ("/login", 303, "/setup"),  # unclaimed: the login page sends to setup
        ("/setup", 200, None),
        ("/healthz", 200, None),
        ("/static/sword.css", 200, None),
        ("/manifest.webmanifest", 200, None),
        ("/sw.js", 200, None),
        ("/offline", 200, None),
        ("/favicon.ico", 301, "/static/icons/favicon-32.png"),
    ],
)
def test_allowlist_open(anon, path, status, location):
    r = anon.get(path)
    assert (r.status_code, r.headers.get("location")) == (status, location)


def all_routes(routes, prefix=""):
    """(path, methods) of every route, descending into included routers.

    FastAPI >= 0.162 keeps an included router as one lazy `_IncludedRouter` entry in `app.routes`.
    """
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from all_routes(inner.routes, prefix + getattr(route.include_context, "prefix", ""))
        elif getattr(route, "path", ""):
            yield prefix + route.path, getattr(route, "methods", None) or set()


def test_every_other_route_needs_login(anon_claimed):
    # walks app.routes so routes added later are covered too
    routes = list(all_routes(anon_claimed.app.routes))
    assert set(anon_claimed.app.openapi()["paths"]) <= {path for path, _ in routes}  # the walk misses no router
    for path, methods in routes:
        if path in PUBLIC_PATHS or path.startswith("/static"):
            continue
        url = re.sub(r"\{[^}]+\}", "x", path)
        for method in methods - {"HEAD", "OPTIONS"}:
            r = anon_claimed.request(method, url, headers={"Accept": "application/json"})
            assert r.status_code == 401, (method, path)


def test_navigation_redirects_to_login_with_next(anon_claimed):
    r = anon_claimed.get("/devices?x=1", headers={"Sec-Fetch-Mode": "navigate"})
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fdevices%3Fx%3D1"


def test_html_accept_without_fetch_metadata_counts_as_navigation(anon_claimed):
    r = anon_claimed.get("/devices", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fdevices"


def test_form_post_after_expiry_goes_to_login(anon_claimed):
    r = anon_claimed.post(
        "/runs/all?kind=apply", headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin"}
    )
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_htmx_gets_hx_redirect(anon_claimed):
    r = anon_claimed.get("/devices", headers={"HX-Request": "true"})
    assert r.status_code == 401 and r.headers["hx-redirect"] == "/login"


def test_other_requests_get_plain_401(anon_claimed):
    r = anon_claimed.get("/devices", headers={"Accept": "application/json"})
    assert r.status_code == 401 and r.text == "login required"


def test_unclaimed_goes_to_setup(anon):
    assert anon.get("/", headers={"Sec-Fetch-Mode": "navigate"}).headers["location"] == "/setup"


def test_stale_cookie_on_reset_install_goes_to_setup(anon):  # Review Focus 3
    anon.cookies.set("sword_session", "leftover")
    r = anon.get("/", headers={"Sec-Fetch-Mode": "navigate"})
    assert r.status_code == 303 and r.headers["location"] == "/setup"


def test_valid_session_on_unclaimed_install_refused(anon):
    # a session row whose admin row is gone (install reset by deleting the admin) must not log in
    anon.cookies.set("sword_session", state(anon).auth.new_session("pytest", "ip"))
    r = anon.get("/devices", headers={"Accept": "application/json"})
    assert r.status_code == 401


def test_healthz_open_while_unclaimed(anon):  # Review Focus 5
    assert anon.get("/healthz").status_code == 200


def test_session_and_token_accepted(make_client):
    c = make_client()  # logged in by the fixture
    assert c.get("/devices").status_code == 200
    anon = make_client(logged_in=False)
    tok = state(anon).auth.new_api_token()
    assert anon.get("/config/export", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    assert anon.get("/config/export", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_auth_kind_recorded(make_client):
    from fastapi import Request

    from sword.web.auth import auth_kind, session_token

    c = make_client()
    seen = []

    @c.app.get("/whoami-test")
    def whoami(request: Request) -> dict:
        seen.append((auth_kind(request), session_token(request)))
        return {}

    assert c.get("/whoami-test").status_code == 200
    tok = state(c).auth.new_api_token()
    cookie = c.cookies.get("sword_session")
    c.cookies.clear()
    assert c.get("/whoami-test", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    assert seen == [("session", cookie), ("token", None)]


def test_websocket_refused(make_client):
    from starlette.websockets import WebSocket, WebSocketDisconnect

    c = make_client()

    @c.app.websocket("/ws-test")
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()

    with pytest.raises(WebSocketDisconnect) as exc, c.websocket_connect("/ws-test") as conn:
        conn.receive_text()
    assert exc.value.code == 1008


def test_no_app_state_fails_closed(tmp_settings):
    from fastapi.testclient import TestClient

    from sword.web.app import create_app

    client = TestClient(create_app(tmp_settings), follow_redirects=False)  # lifespan not run
    assert client.get("/devices").status_code == 503
    assert client.get("/healthz").status_code == 200


def test_setup_code_logged_on_unclaimed_start(make_client, caplog, tmp_settings):
    make_client(logged_in=False)
    code = (tmp_settings.data_dir / "setup-code").read_text().strip()
    assert code in caplog.text and "/setup" in caplog.text


def test_trusted_forwarded_for_does_not_warn(anon_claimed, caplog):
    # a trusted proxy: uvicorn set the client to a forwarded address but kept the header
    from fastapi.testclient import TestClient

    trusted = TestClient(anon_claimed.app, client=("9.9.9.9", 1))
    assert trusted.get("/healthz", headers={"X-Forwarded-For": "9.9.9.9"}).status_code == 200
    assert trusted.get("/healthz", headers={"X-Forwarded-For": "8.8.8.8, 9.9.9.9"}).status_code == 200
    assert "FORWARDED_ALLOW_IPS" not in caplog.text


def test_root_path_allowlist(anon_claimed):
    from fastapi.testclient import TestClient

    behind = TestClient(anon_claimed.app, root_path="/sword", follow_redirects=False)
    assert behind.get("/sword/healthz").status_code == 200
    assert behind.get("/sword/devices", headers={"Accept": "application/json"}).status_code == 401


def test_untrusted_forwarded_for_warns_once(anon_claimed, caplog):
    for _ in range(2):
        anon_claimed.get("/healthz", headers={"X-Forwarded-For": "9.9.9.9"})
    assert caplog.text.count("FORWARDED_ALLOW_IPS") == 1


def test_authenticated_responses_not_cached(make_client):
    c = make_client()
    assert c.get("/devices").headers["cache-control"] == "private, no-store"
    assert c.get("/manifest.webmanifest").headers.get("cache-control") != "private, no-store"  # allowlisted
    assert c.get("/static/sword.css").headers.get("cache-control") != "private, no-store"


def test_route_cache_control_kept(make_client):
    c = make_client()
    assert c.post("/account/token").headers["cache-control"] == "no-store"


def test_root_path_redirects(anon_claimed):
    from fastapi.testclient import TestClient

    behind = TestClient(anon_claimed.app, root_path="/sword", follow_redirects=False)
    r = behind.get("/sword/devices?x=1", headers={"Sec-Fetch-Mode": "navigate"})
    assert r.headers["location"] == "/sword/login?next=%2Fdevices%3Fx%3D1"
    assert behind.get("/sword/devices", headers={"HX-Request": "true"}).headers["hx-redirect"] == "/sword/login"
    r = behind.post("/sword/login", data={"username": "admin", "password": "test-password-123", "next": "/devices"})
    assert r.status_code == 303 and r.headers["location"] == "/sword/devices"
    assert behind.post("/sword/logout").headers["location"] == "/sword/login"
