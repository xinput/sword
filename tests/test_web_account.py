import re

import pytest

from sword.web import routes_auth

ADMIN_PASSWORD = "test-password-123"


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(routes_auth, "FAIL_DELAY", 0)


def state(client):
    return client.app.state.sword


def pw_form(current=ADMIN_PASSWORD, new="n" * 12, new2=None):
    return {"current": current, "password": new, "password2": new if new2 is None else new2}


def test_change_password_ends_other_sessions_keeps_token(make_client):
    c = make_client()
    other = state(c).auth.new_session("B", "ip")
    api = state(c).auth.new_api_token()
    r = c.post("/account/password", data=pw_form())
    assert r.status_code == 303
    assert not state(c).auth.session_valid(other) and state(c).auth.api_token_valid(api)
    assert c.get("/devices").status_code == 200  # this session survives
    assert state(c).auth.check_login("admin", "n" * 12)


def test_change_password_wrong_current(make_client):
    c = make_client()
    r = c.post("/account/password", data=pw_form(current="nope-nope-nope"))
    assert r.status_code == 400 and "current password is wrong" in r.text
    assert state(c).auth.check_login("admin", ADMIN_PASSWORD)


def test_change_password_mismatch_and_short(make_client):
    c = make_client()
    assert c.post("/account/password", data=pw_form(new2="x" * 12)).status_code == 400
    r = c.post("/account/password", data=pw_form(new="short", new2="short"))
    assert r.status_code == 400 and "Password must be 12 to 256 characters" in r.text
    assert state(c).auth.check_login("admin", ADMIN_PASSWORD)


def test_change_password_counts_against_limiter(make_client):
    c = make_client()
    for _ in range(5):
        assert c.post("/account/password", data=pw_form(current="wrong-wrong-wrong")).status_code == 400
    r = c.post("/account/password", data=pw_form(current="wrong-wrong-wrong"))
    assert r.status_code == 429 and "Retry-After" in r.headers  # the sixth attempt is the first one held back
    assert state(c).auth.check_login("admin", ADMIN_PASSWORD)  # still the old password
    assert c.post("/account/password", data=pw_form()).status_code == 429  # even the right one waits


def test_right_current_password_clears_limiter(make_client):
    c = make_client()
    for _ in range(4):
        c.post("/account/password", data=pw_form(current="wrong-wrong-wrong"))
    # right current password, form error after it: still clears the count
    assert c.post("/account/password", data=pw_form(new2="x" * 12)).status_code == 400
    for _ in range(5):
        assert c.post("/account/password", data=pw_form(current="wrong-wrong-wrong")).status_code == 400
    assert c.post("/account/password", data=pw_form(current="wrong-wrong-wrong")).status_code == 429


def test_logout_others(make_client):
    c = make_client()
    other = state(c).auth.new_session("B", "ip")
    r = c.post("/account/logout-others")
    assert r.status_code == 303
    assert not state(c).auth.session_valid(other)
    assert c.get("/devices").status_code == 200


def test_token_shown_once_then_works(make_client):
    c = make_client()
    page = c.post("/account/token").text
    tok = re.search(r'data-token="([^"]+)"', page).group(1)
    assert c.get("/system").text.count(tok) == 0
    anon = make_client(logged_in=False)
    anon.cookies.clear()
    assert anon.get("/config/export", headers={"Authorization": f"Bearer {tok}"}).status_code == 200


def test_token_regenerate_and_revoke(make_client):
    c = make_client()
    first = re.search(r'data-token="([^"]+)"', c.post("/account/token").text).group(1)
    second = re.search(r'data-token="([^"]+)"', c.post("/account/token").text).group(1)
    assert first != second
    assert not state(c).auth.api_token_valid(first) and state(c).auth.api_token_valid(second)
    assert c.post("/account/token/revoke").status_code == 303
    assert not state(c).auth.api_token_valid(second)


@pytest.mark.parametrize(
    "path", ["/account/password", "/account/logout-others", "/account/token", "/account/token/revoke"]
)
def test_account_routes_refuse_api_token(make_client, path):
    anon = make_client()  # claims the install; the token needs an admin row
    tok = state(anon).auth.new_api_token()
    anon.cookies.clear()
    assert anon.post(path, headers={"Authorization": f"Bearer {tok}"}).status_code == 403


def test_account_routes_need_login(anon_claimed):
    assert anon_claimed.post("/account/token").status_code in (303, 401)


def test_logout_button_rendered(make_client):
    c = make_client()
    assert 'action="/logout"' in c.get("/").text
    assert 'action="/logout"' in c.get("/more").text
    assert "Account" in c.get("/system").text


def test_login_strips_username(anon_claimed):
    r = anon_claimed.post("/login", data={"username": "  admin ", "password": ADMIN_PASSWORD})
    assert r.status_code == 303
