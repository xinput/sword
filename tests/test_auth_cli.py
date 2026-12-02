import getpass
import os
import subprocess
import sys

import pytest

from sword.auth import AuthStore, main, new_setup_code, setup_code_path
from sword.db import AuthSession, init_db

PW = "correct horse battery"


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("SWORD_DATA", str(tmp_path))
    return tmp_path


def store_for(data):
    sm = init_db(data / "sword.db")
    return AuthStore(sm), sm


def prompts(monkeypatch, *answers):
    it = iter(answers)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(it))


def seeded(data):
    store, sm = store_for(data)
    store.create_admin("me", PW)
    store.new_session("ua", "1.2.3.4")
    store.new_api_token()
    return store, sm


def test_set_password_creates_admin_when_unclaimed(data, capsys):
    new_setup_code(data)
    assert main(["set-password", "--username", " me ", "--random"]) == 0
    out = capsys.readouterr().out
    password = out.split("Password: ")[1].strip()
    assert len(password) == 20 and password.isalnum()
    store, sm = store_for(data)
    assert store.admin().username == "me"
    assert store.check_login("me", password)
    assert not setup_code_path(data).exists()
    sm.kw["bind"].dispose()


def test_set_password_prompts_for_username(data, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    prompts(monkeypatch, PW, PW)
    assert main(["set-password"]) == 0
    assert PW not in capsys.readouterr().out
    store, sm = store_for(data)
    assert store.check_login("admin", PW)
    sm.kw["bind"].dispose()


def test_set_password_ends_sessions_and_revokes_token(data, monkeypatch, capsys):
    store, sm = seeded(data)
    token = store.new_api_token()
    prompts(monkeypatch, "another passphrase!", "another passphrase!")
    assert main(["set-password"]) == 0
    out = capsys.readouterr()
    assert "another passphrase!" not in out.out + out.err
    assert "sessions ended" in out.out
    assert store.check_login("me", "another passphrase!")
    assert not store.check_login("me", PW)
    assert not store.api_token_valid(token)
    with sm() as s:
        assert s.query(AuthSession).count() == 0
    sm.kw["bind"].dispose()


def test_set_password_mismatch_exits_1(data, monkeypatch, capsys):
    store, sm = seeded(data)
    prompts(monkeypatch, "first password!!", "second password!")
    assert main(["set-password"]) == 1
    assert "do not match" in capsys.readouterr().err
    assert store.check_login("me", PW)
    sm.kw["bind"].dispose()


def test_set_password_rule_violation_exits_1(data, monkeypatch, capsys):
    store, sm = seeded(data)
    prompts(monkeypatch, "short", "short")
    assert main(["set-password"]) == 1
    assert "Password must be" in capsys.readouterr().err
    assert store.check_login("me", PW)
    sm.kw["bind"].dispose()


def test_logout_all(data, capsys):
    store, sm = seeded(data)
    token = store.new_api_token()
    assert main(["logout-all"]) == 0
    assert "unchanged" in capsys.readouterr().out
    with sm() as s:
        assert s.query(AuthSession).count() == 0
    assert not store.api_token_valid(token)
    assert store.check_login("me", PW)
    sm.kw["bind"].dispose()


def test_logout_all_without_admin_exits_1(data, capsys):
    assert main(["logout-all"]) == 1
    assert "no admin" in capsys.readouterr().err


def test_module_runs_without_warning(data):
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-m", "sword.auth", "logout-all"],
        env={**os.environ, "SWORD_DATA": str(data)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "RuntimeWarning" not in proc.stderr
    assert "Traceback" not in proc.stderr
