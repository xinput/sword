import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from sword import auth
from sword.auth import (
    SETUP_ALPHABET,
    AuthStore,
    PasswordError,
    check_password_rules,
    clear_setup_code,
    hash_password,
    needs_rehash,
    new_setup_code,
    setup_code_valid,
    token_hash,
    verify_password,
)
from sword.db import Admin, AuthSession, init_db


class Freezer:
    def __init__(self, monkeypatch) -> None:
        self.now = datetime(2026, 1, 1, 12, 0, 0)
        monkeypatch.setattr(auth, "_now", lambda: self.now)

    def tick(self, **kw) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def freezer(monkeypatch):
    return Freezer(monkeypatch)


@pytest.fixture
def sm(tmp_path: Path):
    maker = init_db(tmp_path / "sword.db")
    yield maker
    maker.kw["bind"].dispose()


@pytest.fixture
def store(sm):
    return AuthStore(sm)


def _expires(sm, tok):
    with sm() as s:
        return s.get(AuthSession, token_hash(tok)).expires_at


def test_hash_roundtrip_and_format():
    h = hash_password("correct horse battery")
    assert h.startswith("scrypt$32768$8$1$") and verify_password("correct horse battery", h)
    assert not verify_password("correct horse batterY", h)


def test_non_ascii_password_roundtrips():
    assert verify_password("pässwörd mit leerzeichen", hash_password("pässwörd mit leerzeichen"))


@pytest.mark.parametrize("pw", ["x" * 11, "x" * 257, ""])
def test_password_rules(pw):
    with pytest.raises(PasswordError):
        check_password_rules(pw)


def test_overlong_password_never_hashed(monkeypatch):
    monkeypatch.setattr(hashlib, "scrypt", lambda *a, **k: pytest.fail("hashed"))
    with pytest.raises(PasswordError):
        hash_password("x" * 10_000)


def test_verify_rejects_garbage_and_weak_params():
    assert not verify_password("x" * 12, "not a hash")
    assert not verify_password("x" * 12, "scrypt$1$2$3$!!$!!")
    assert needs_rehash("not a hash") and needs_rehash("scrypt$16384$8$1$AAAA$AAAA")
    assert not needs_rehash(hash_password("x" * 12))


def test_create_admin_once(store):
    assert store.create_admin("admin", "a" * 12) and not store.create_admin("other", "b" * 12)
    assert store.admin().username == "admin" and store.claimed()


def test_create_admin_ends_leftover_sessions(store):
    leftover = store.new_session("A", "ip")
    assert store.create_admin("admin", "a" * 12)
    assert not store.session_valid(leftover)


def test_failed_create_admin_keeps_sessions(store):
    store.create_admin("admin", "a" * 12)
    tok = store.new_session("A", "ip")
    assert not store.create_admin("other", "b" * 12)
    assert store.session_valid(tok)


def test_concurrent_create_admin_makes_one(store):
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda i: store.create_admin(f"u{i}", "a" * 12), range(8)))
    assert results.count(True) == 1


def test_check_login(store):
    store.create_admin("admin", "a" * 12)
    assert store.check_login("admin", "a" * 12)
    assert not store.check_login("admin", "b" * 12) and not store.check_login("nobody", "a" * 12)


def test_check_login_rehashes_weak_hash(store, sm):
    store.create_admin("admin", "a" * 12)
    salt = b"s" * 16
    key = hashlib.scrypt(b"a" * 12, salt=salt, n=2**14, r=8, p=1, dklen=32)
    weak = f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(key).decode()}"
    with sm() as s:
        s.get(Admin, 1).password_hash = weak
        s.commit()
    assert store.check_login("admin", "a" * 12)
    assert not needs_rehash(store.admin().password_hash)
    assert store.check_login("admin", "a" * 12)


def test_rehash_does_not_undo_a_concurrent_password_change(store, monkeypatch):
    store.create_admin("admin", "a" * 12)

    def changed_meanwhile(stored):  # the password changes between the check and the rehash
        store.set_password("n" * 12)
        return True

    monkeypatch.setattr(auth, "needs_rehash", changed_meanwhile)
    assert store.check_login("admin", "a" * 12)
    monkeypatch.undo()
    assert store.check_login("admin", "n" * 12) and not store.check_login("admin", "a" * 12)


def test_session_lifecycle_and_hash_only(store, sm):
    tok = store.new_session("UA", "1.2.3.4")
    assert store.session_valid(tok) and not store.session_valid(tok + "x")
    with sm() as s:
        row = s.scalars(select(AuthSession)).one()
        assert row.token_hash == token_hash(tok) and row.token_hash != tok
    store.end_session(tok)
    assert not store.session_valid(tok)


def test_sliding_refresh_writes_at_most_hourly(store, sm, freezer):
    tok = store.new_session("UA", "ip")
    first = _expires(sm, tok)
    freezer.tick(minutes=30)
    store.session_valid(tok)
    assert _expires(sm, tok) == first
    freezer.tick(minutes=31)
    store.session_valid(tok)
    assert _expires(sm, tok) > first


def test_session_expires_after_30_days(store, freezer):
    tok = store.new_session("UA", "ip")
    freezer.tick(days=30, seconds=1)
    assert not store.session_valid(tok)


def test_user_agent_truncated(store, sm):
    store.new_session("u" * 500, "ip")
    with sm() as s:
        assert len(s.scalars(select(AuthSession)).one().user_agent) == 200


def test_end_sessions_except(store):
    keep, drop = store.new_session("A", "ip"), store.new_session("B", "ip")
    assert store.end_sessions(except_token=keep) == 1
    assert store.session_valid(keep) and not store.session_valid(drop)
    assert store.end_sessions() == 1


def test_set_password_keeps_only_given_session_and_token(store):
    store.create_admin("admin", "a" * 12)
    keep, drop = store.new_session("A", "ip"), store.new_session("B", "ip")
    api = store.new_api_token()
    store.set_password("n" * 12, keep_session=keep)
    assert store.session_valid(keep) and not store.session_valid(drop) and store.api_token_valid(api)
    assert store.check_login("admin", "n" * 12) and not store.check_login("admin", "a" * 12)


def test_set_password_enforces_rules(store):
    store.create_admin("admin", "a" * 12)
    with pytest.raises(PasswordError):
        store.set_password("short")


def test_api_token_replace_and_revoke(store):
    store.create_admin("admin", "a" * 12)
    t1 = store.new_api_token()
    t2 = store.new_api_token()
    assert not store.api_token_valid(t1) and store.api_token_valid(t2)
    store.revoke_api_token()
    assert not store.api_token_valid(t2)


def test_setup_code(tmp_path):
    code = new_setup_code(tmp_path)
    assert len(code) == 10 and set(code) <= set(SETUP_ALPHABET)
    assert (tmp_path / "setup-code").stat().st_mode & 0o777 == 0o600
    assert setup_code_valid(tmp_path, code.lower()) is False and setup_code_valid(tmp_path, code)
    clear_setup_code(tmp_path)
    assert not setup_code_valid(tmp_path, code)


def test_scrypt_runs_at_most_two_at_once(monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from sword import auth

    running = peak = 0
    lock = threading.Lock()
    real = auth.hashlib.scrypt

    def counting(*a, **kw):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.02)
        try:
            return real(*a, **kw)
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(auth.hashlib, "scrypt", counting)
    stored = auth.hash_password("x" * 12)
    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(lambda _: auth.verify_password("x" * 12, stored), range(8)))
    assert peak == 2


def test_empty_setup_code_file_accepts_nothing(tmp_path):
    (tmp_path / "setup-code").write_text("\n")
    assert not setup_code_valid(tmp_path, "")
    new_setup_code(tmp_path)
    assert not setup_code_valid(tmp_path, "")
