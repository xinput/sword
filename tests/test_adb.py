import os
from pathlib import Path

import pytest

from sword.adb import Adb, FakeAdb, Result, ensure_pubkey, install_timeout, serial

FAKE_BIN = str(Path(__file__).parent / "fixtures" / "bin" / "adb")


@pytest.fixture
def adb(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_ADB_LOG", str(tmp_path / "log.txt"))
    return Adb(tmp_path / "adbkey", binary=FAKE_BIN, timeout=10)


def test_shell_strips_cr(adb, monkeypatch):
    monkeypatch.setenv("FAKE_ADB_MODE", "crlf")
    r = adb.shell("h:5555", "echo", "x")
    assert r.ok
    assert r.stdout == "a\nb\n"


@pytest.mark.parametrize("mode", ["failure", "error", "exception", "security", "notallowed"])
def test_failure_in_stdout_counts_as_failed(adb, monkeypatch, mode):
    monkeypatch.setenv("FAKE_ADB_MODE", mode)
    r = adb.shell("h:5555", "pm", "x")
    assert r.exit_code == 0
    assert r.ok is False


def test_nonzero_exit_fails(adb, monkeypatch):
    monkeypatch.setenv("FAKE_ADB_MODE", "exit1")
    r = adb.shell("h:5555", "x")
    assert r.ok is False and r.exit_code == 1 and "boom" in r.stderr


def test_non_utf8_output_is_replaced_not_raised(adb, monkeypatch):
    # a file name in Latin-1 on the device must not make a listing fail
    monkeypatch.setenv("FAKE_ADB_MODE", "nonutf8")
    r = adb.shell("h:5555", "ls")
    assert r.ok
    assert r.stdout == "caf\ufffd.txt\n"
    assert r.stderr == "\ufffd err\n"


def test_timeout_returns_failed_result(adb, monkeypatch):
    monkeypatch.setenv("FAKE_ADB_MODE", "sleep")
    r = adb.shell("h:5555", "x", timeout=0.5)
    assert r.ok is False
    assert "timeout" in r.stderr


def test_key_env_passed(adb, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_ADB_MODE", "keyenv")
    assert adb.shell("h:5555", "x").stdout == str(tmp_path / "adbkey")


def test_commands_built(adb, tmp_path):
    adb.connect("h:5555")
    adb.shell("h:5555", "pm", "list", "packages")
    adb.install("h:5555", tmp_path / "a.apk")
    adb.pull("h:5555", "/sdcard/x", tmp_path / "x")
    assert adb.get_state("h:5555") == "ok"
    lines = (tmp_path / "log.txt").read_text().splitlines()
    assert lines == [
        "connect h:5555",
        "-s h:5555 shell pm list packages",
        f"-s h:5555 install -r {tmp_path / 'a.apk'}",
        f"-s h:5555 pull /sdcard/x {tmp_path / 'x'}",
        "-s h:5555 get-state",
    ]


def test_get_state_empty_on_failure(adb, monkeypatch):
    monkeypatch.setenv("FAKE_ADB_MODE", "exit1")
    assert adb.get_state("h:5555") == ""


def test_ensure_pubkey_readonly_dir(tmp_path, monkeypatch):
    key = tmp_path / "ro" / "adbkey"
    key.parent.mkdir()
    key.write_text("k")
    key.parent.chmod(0o555)
    try:
        monkeypatch.setenv("PATH", f"{Path(FAKE_BIN).parent}:{os.environ['PATH']}")
        out = ensure_pubkey(key, tmp_path / "cache")
    finally:
        key.parent.chmod(0o755)
    assert out == tmp_path / "cache" / "adbkey.pub"
    assert out.read_text().strip() == "PUBKEYDATA"


def test_ensure_pubkey_existing(tmp_path):
    key = tmp_path / "adbkey"
    pub = tmp_path / "adbkey.pub"
    pub.write_text("x")
    assert ensure_pubkey(key, tmp_path / "cache") == pub


def test_serial():
    assert serial("tv", 5555) == "tv:5555"


def test_fake_adb_records_and_replies(tmp_path):
    f = FakeAdb()
    f.replies["pm list packages"] = "package:a\n"
    f.replies["getprop"] = Result(True, "generic", "", 0)
    f.replies["settings get"] = ["1", "2"]
    f.fail_on.add("pm clear x")
    f.states = ["offline", "device"]

    assert f.shell("s", "pm", "list", "packages -3").stdout == "package:a\n"
    assert f.shell("s", "getprop", "ro.x").stdout == "generic"
    assert f.shell("s", "settings", "get", "a").stdout == "1"
    assert f.shell("s", "settings", "get", "b").stdout == "2"
    assert f.shell("s", "settings", "get", "c").stdout == "2"
    assert f.shell("s", "unknown").ok and f.shell("s", "unknown").stdout == ""
    assert f.shell("s", "pm", "clear", "x").ok is False
    assert f.get_state("s") == "offline"
    assert f.get_state("s") == "device"
    assert f.get_state("s") == "device"
    (tmp_path / "a.apk").write_text("apk")
    assert f.install("s", tmp_path / "a.apk").ok
    assert f.pull("s", "/r", tmp_path / "l").ok
    assert f.connect("s").ok
    f.fail_on.add("connect s")
    assert f.connect("s").ok is False
    assert ("shell", "s", "pm list packages -3") in f.calls
    assert ("install", "s", str(tmp_path / "a.apk")) in f.calls
    assert ("pull", "s", "/r", str(tmp_path / "l")) in f.calls
    assert ("connect", "s") in f.calls
    assert ("get_state", "s") in f.calls


def test_adb_install_downgrade_flag(adb, tmp_path):
    (tmp_path / "a.apk").write_text("apk")
    adb.install("h:5555", tmp_path / "a.apk", downgrade=True)
    adb.install("h:5555", tmp_path / "a.apk")
    lines = (tmp_path / "log.txt").read_text().splitlines()
    assert lines == [f"-s h:5555 install -r -d {tmp_path / 'a.apk'}", f"-s h:5555 install -r {tmp_path / 'a.apk'}"]

    f = FakeAdb()
    apk = tmp_path / "a.apk"
    f.replies[f"install s {apk} -d"] = "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]\n"
    r = f.install("s", apk, downgrade=True)
    assert r.ok is False and "INSTALL_FAILED_VERSION_DOWNGRADE" in r.stdout
    assert f.install("s", apk).ok
    f.fail_on.add(f"install s {apk}")
    assert f.install("s", apk).ok is False
    assert f.calls == [("install", "s", str(apk), "-d"), ("install", "s", str(apk)), ("install", "s", str(apk))]


def test_fake_adb_install_reply_is_exact(tmp_path):
    f = FakeAdb()
    apk = tmp_path / "a.apk"
    apk.write_text("apk")
    f.replies[f"install s {apk}"] = "Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]\n"
    assert f.install("s", apk, downgrade=True).ok  # the plain install's reply does not answer -d
    assert f.install("s", apk).ok is False


def test_fake_adb_push_recorded(tmp_path):
    f = FakeAdb()
    assert f.push("s", tmp_path / "l", "/r").ok
    assert ("push", "s", tmp_path / "l", "/r") in f.calls
    f.fail_on.add(f"push s {tmp_path / 'l'} /r")
    assert f.push("s", tmp_path / "l", "/r").ok is False


def test_adb_push_args(adb, tmp_path):
    adb.push("h:5555", tmp_path / "y", "/sdcard/y")
    assert (tmp_path / "log.txt").read_text().splitlines() == [f"-s h:5555 push {tmp_path / 'y'} /sdcard/y"]


@pytest.mark.parametrize("action", ["pull", "push"])
def test_adb_transfer_timeout(adb, monkeypatch, tmp_path, action):
    monkeypatch.setenv("FAKE_ADB_MODE", "sleep")
    if action == "pull":
        r = adb.pull("h:5555", "/sdcard/x", tmp_path / "x", timeout=0.5)
    else:
        r = adb.push("h:5555", tmp_path / "x", "/sdcard/x", timeout=0.5)
    assert r.ok is False and r.stderr == "timeout after 0.5s"


def test_fake_adb_records_transfer_timeouts(tmp_path):
    f = FakeAdb()
    f.pull("s", "/r", tmp_path / "l", timeout=120)
    f.push("s", tmp_path / "l", "/r")
    assert f.transfer_timeouts == [("pull", 120), ("push", None)]


def test_fake_install_fails_when_the_apk_is_missing(tmp_path):
    # a real adb cannot stat a file that is not there; the fake said ok and hid a bug
    # where the APK was deleted between fetching it and installing it
    f = FakeAdb()
    r = f.install("S", tmp_path / "gone.apk")
    assert not r.ok
    assert "gone.apk" in r.stderr or "gone.apk" in r.stdout


def test_install_timeout_scales_with_the_apk(tmp_path):
    small, big = tmp_path / "s.apk", tmp_path / "b.apk"
    small.write_bytes(b"x" * 1000)
    with big.open("wb") as f:
        f.truncate(400_000_000)  # sparse: 400 MB
    assert install_timeout(small) == 300
    assert install_timeout(big) == 520
    assert install_timeout(tmp_path / "missing.apk") == 300


def test_install_uses_the_install_timeout(adb, monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(adb, "_run", lambda args, timeout=None: seen.setdefault("t", timeout))
    apk = tmp_path / "a.apk"
    apk.write_bytes(b"x")
    adb.install("h:5555", apk)
    assert seen["t"] == 300


def test_nul_in_argument_returns_failed_result(adb):
    r = adb.shell("h:5555", "settings", "put", "global", "k", "a\0b")
    assert r.ok is False and r.exit_code == -1 and "invalid argument" in r.stderr


def test_disconnect_command(adb, tmp_path):
    adb.disconnect("h:5555")
    assert "disconnect h:5555" in (tmp_path / "log.txt").read_text()
    f = FakeAdb()
    assert f.disconnect("s").ok and f.calls == [("disconnect", "s")]


@pytest.mark.parametrize(
    ("mode", "state"),
    [
        ("offline", "offline"),
        ("unauthorized", "unauthorized"),
        ("notfound", ""),
        ("exit1", ""),
        ("state_device", "device"),
    ],
)
def test_get_state_maps_adb_errors(adb, monkeypatch, mode, state):
    # a real `adb get-state` reports an offline or unauthorised transport on stderr with exit code 1
    monkeypatch.setenv("FAKE_ADB_MODE", mode)
    assert adb.get_state("h:5555") == state
