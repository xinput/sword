import pytest
from sqlalchemy import select

ADMIN_USER = "admin"
ADMIN_PASSWORD = "test-password-123"
from sword.auth import COOKIE
from sword.db import LogRow
from sword.web import routes_auth
from sword.web.limiter import LoginLimiter
from sword.web.routes_auth import safe_next


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(routes_auth, "FAIL_DELAY", 0)


def state(client):
    return client.app.state.sword


@pytest.mark.parametrize(
    "bad",
    [
        "//evil.com",
        "/\\evil.com",
        "%2F%2Fevil.com",
        "https://evil.com",
        "javascript:alert(1)",
        "",
        None,
        "/%2Fevil.com",
    ],
)
def test_safe_next_refuses(bad):
    assert safe_next(bad) == "/"


def test_safe_next_keeps_local():
    assert safe_next("/devices?x=1") == "/devices?x=1"


def creds(password=ADMIN_PASSWORD, **extra):
    return {"username": ADMIN_USER, "password": password, **extra}


def test_login_ok_sets_cookie_and_redirects(anon_claimed):
    r = anon_claimed.post("/login", data=creds(next="/devices"))
    assert r.status_code == 303 and r.headers["location"] == "/devices"
    c = r.headers["set-cookie"]
    assert "sword_session=" in c and "HttpOnly" in c and "SameSite=lax" in c and "Max-Age=2592000" in c
    assert "Secure" not in c


def test_login_open_redirect_refused(anon_claimed):
    r = anon_claimed.post("/login", data=creds(next="//evil.com"))
    assert r.headers["location"] == "/"


def test_secure_cookie_when_forced(anon_claimed):
    state(anon_claimed).settings.secure_cookies = "true"
    r = anon_claimed.post("/login", data=creds())
    assert "Secure" in r.headers["set-cookie"]


def test_secure_cookie_over_https(anon_claimed):
    from fastapi.testclient import TestClient

    https = TestClient(anon_claimed.app, base_url="https://testserver", follow_redirects=False)
    assert "Secure" in https.post("/login", data=creds()).headers["set-cookie"]


def test_login_wrong_password(anon_claimed):
    r = anon_claimed.post("/login", data=creds("nope-nope-nope"))
    assert r.status_code == 401 and "sword_session" not in r.headers.get("set-cookie", "")


def test_failed_login_logged(anon_claimed):
    anon_claimed.post("/login", data=creds("nope-nope-nope"))
    with state(anon_claimed).sessions() as s:
        rows = s.scalars(select(LogRow)).all()
    assert [(r.level, "login failed" in r.message) for r in rows] == [("warn", True)]


def test_slowdown_429_then_right_password_after_wait(anon_claimed, clock):
    state(anon_claimed).limiter = LoginLimiter(clock=clock)
    for _ in range(5):
        anon_claimed.post("/login", data=creds("wrong-wrong-wrong"))
    r = anon_claimed.post("/login", data=creds())
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    clock.advance(30)
    assert anon_claimed.post("/login", data=creds()).status_code == 303


def test_login_unclaimed_goes_to_setup(anon):
    assert anon.get("/login").headers["location"] == "/setup"
    assert anon.post("/login", data=creds()).headers["location"] == "/setup"


def test_login_get_when_logged_in_redirects(make_client):
    c = make_client()
    r = c.get("/login?next=/devices")
    assert r.status_code == 303 and r.headers["location"] == "/devices"


def setup_form(code, pw="p" * 12, pw2=None, user="me"):
    return {"code": code, "username": user, "password": pw, "password2": pw if pw2 is None else pw2}


def test_setup_flow(anon, tmp_settings):
    code = (tmp_settings.data_dir / "setup-code").read_text().strip()
    assert anon.post("/setup", data=setup_form("WRONGCODE1")).status_code == 400
    r = anon.post("/setup", data=setup_form(code))
    assert r.status_code == 303 and "sword_session=" in r.headers["set-cookie"]
    assert not (tmp_settings.data_dir / "setup-code").exists()
    assert anon.get("/setup").headers["location"] == "/login"


def test_second_setup_with_same_code_refused(anon, tmp_settings):
    code = (tmp_settings.data_dir / "setup-code").read_text().strip()
    anon.post("/setup", data=setup_form(code))
    r = anon.post("/setup", data=setup_form(code, user="evil", pw="q" * 12))
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert state(anon).auth.admin().username == "me"
    assert state(anon).auth.check_login("me", "p" * 12)


def test_setup_password_mismatch_and_short(anon, tmp_settings):
    code = (tmp_settings.data_dir / "setup-code").read_text().strip()
    r = anon.post("/setup", data=setup_form(code, pw2="different-password"))
    assert r.status_code == 400 and "do not match" in r.text
    r = anon.post("/setup", data=setup_form(code, pw="short"))
    assert r.status_code == 400 and "Password must be 12 to 256 characters" in r.text
    assert not state(anon).auth.claimed()


def test_setup_wrong_code_is_slowed(anon, clock):
    state(anon).limiter = LoginLimiter(clock=clock)
    for _ in range(5):
        anon.post("/setup", data=setup_form("WRONGCODE1"))
    assert anon.post("/setup", data=setup_form("WRONGCODE1")).status_code == 429


def test_logout_ends_session(make_client):
    c = make_client()
    token = c.cookies.get(COOKIE)
    r = c.post("/logout")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(('sword_session="";', "sword_session=;"))
    assert "Max-Age=0" in cookie and "expires=" in cookie
    assert not state(c).auth.session_valid(token)


def test_no_store(anon_claimed):
    assert anon_claimed.get("/login").headers["cache-control"] == "no-store"
    assert anon_claimed.post("/login", data=creds("nope-nope-nope")).headers["cache-control"] == "no-store"


def test_concurrent_wrong_logins_are_throttled(anon_claimed, monkeypatch):
    # attempts are counted before the password check, so a burst cannot run past the 5 free ones
    monkeypatch.setattr(routes_auth, "FAIL_DELAY", 0.2)
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    n = 20
    barrier = Barrier(n)

    def attempt(_):
        barrier.wait()
        return anon_claimed.post("/login", data=creds("wrong-wrong-wrong")).status_code

    with ThreadPoolExecutor(n) as pool:
        codes = list(pool.map(attempt, range(n)))
    assert sorted(codes) == [401] * 5 + [429] * 15


def test_attempt_counted_up_front_and_cleared_by_success(anon_claimed, clock):
    state(anon_claimed).limiter = LoginLimiter(clock=clock)
    for _ in range(4):
        anon_claimed.post("/login", data=creds("wrong-wrong-wrong"))
    assert anon_claimed.post("/login", data=creds()).status_code == 303  # 5th attempt, right password
    for _ in range(5):  # count starts over
        assert anon_claimed.post("/login", data=creds("wrong-wrong-wrong")).status_code == 401
    assert anon_claimed.post("/login", data=creds()).status_code == 429


def _session_count(client):
    from sword.db import AuthSession

    with state(client).sessions() as s:
        return len(s.scalars(select(AuthSession)).all())


def test_login_again_ends_presented_session(make_client):
    c = make_client()
    old = c.cookies.get(COOKIE)
    r = c.post("/login", data=creds())
    assert r.status_code == 303
    assert not state(c).auth.session_valid(old) and _session_count(c) == 1


def test_setup_ends_presented_session(anon, tmp_settings):
    stale = state(anon).auth.new_session("A", "ip")
    anon.cookies.set(COOKIE, stale)
    code = (tmp_settings.data_dir / "setup-code").read_text().strip()
    assert anon.post("/setup", data=setup_form(code)).status_code == 303
    assert not state(anon).auth.session_valid(stale) and _session_count(anon) == 1
