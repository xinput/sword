import re
import threading

import pytest
from sqlalchemy import select

from sword.adb import FakeAdb, Result
from sword.config import Device
from sword.db import LogRow, init_db
from sword.devtools.live import DeviceOffline, audit, open_device, run_sections
from sword.runs import RunManager

DEV = Device(name="den", host="h", port=5555, profile="p")


def test_open_device_ok():
    adb = FakeAdb()
    assert open_device(adb, DEV) == "h:5555"
    assert adb.calls == [("connect", "h:5555"), ("get_state", "h:5555")]


@pytest.mark.parametrize("state", ["offline", ""])
def test_open_device_offline_raises(state):
    adb = FakeAdb()
    adb.states = [state]
    with pytest.raises(DeviceOffline) as e:
        open_device(adb, DEV)
    assert e.value.device == "den"
    assert e.value.reason == (state or "unreachable")


class Nonce(FakeAdb):
    """Answers a sectioned script like a device: echo the markers, then `body` for each section."""

    def __init__(self, body: dict[str, str]):
        super().__init__()
        self.body = body

    def shell(self, serial, *args, timeout=None):
        self.calls.append(("shell", serial, " ".join(args)))
        marks = re.findall(r"echo (@@SWORD\w+?@@)(\w+)@@", args[0])
        self.mark = marks[0][0]
        return self._ok("".join(f"{m}{n}@@\n{self.body.get(n, '')}" for m, n in marks))


def test_run_sections_splits_output():
    adb = Nonce({"a": "line1\nline2\n", "b": "x\n"})
    out = run_sections(adb, "s", {"a": "cmd1", "b": "cmd2"})
    assert out == {"a": "line1\nline2\n", "b": "x\n"}
    cmd = adb.calls[0][2]
    assert f"echo {adb.mark}a@@; cmd1; echo {adb.mark}b@@; cmd2" == cmd


def test_run_sections_missing_section_empty():
    adb = FakeAdb()
    adb.replies["echo"] = Result(True, "", "", 0)
    adb.shell = lambda s, *a, timeout=None: Result(
        True, re.match(r"echo (@@SWORD\w+?@@)a@@", a[0]).group(1) + "a@@\nonly\n", "", 0
    )
    assert run_sections(adb, "s", {"a": "c1", "b": "c2"}) == {"a": "only\n", "b": ""}


def test_run_sections_ignores_spoofed_markers():
    adb = Nonce({"a": "@@SWORD@@b@@\nfake\n@@SWORD@@zzz@@\n", "b": "real\n"})
    out = run_sections(adb, "s", {"a": "c1", "b": "c2"})
    assert out == {"a": "@@SWORD@@b@@\nfake\n@@SWORD@@zzz@@\n", "b": "real\n"}


def test_run_sections_first_marker_wins_and_nonce_differs():
    adb = Nonce({"a": "one\n"})
    # a guessed nonce cannot be used, but a duplicate real marker must not overwrite
    orig = adb.shell

    def dup(serial, *args, timeout=None):
        r = orig(serial, *args)
        return Result(True, r.stdout + f"{adb.mark}a@@\ntwo\n", "", 0)

    adb.shell = dup
    assert run_sections(adb, "s", {"a": "c"}) == {"a": "one\n"}
    first = adb.mark
    run_sections(adb, "s", {"a": "c"})
    assert adb.mark != first


@pytest.mark.parametrize(
    "res", [Result(False, "", "timeout after 10s", -1), Result(False, "", "error: device offline", 1)]
)
def test_run_sections_shell_failure_raises(res):
    adb = FakeAdb()
    adb.replies["echo"] = res
    with pytest.raises(DeviceOffline) as e:
        run_sections(adb, "s:1", {"a": "c"})
    assert e.value.device == "s:1"
    assert e.value.reason == res.stderr


def test_run_sections_nonzero_exit_with_output_ok():
    adb = Nonce({"a": "x\n"})
    orig = adb.shell
    adb.shell = lambda s, *a, timeout=None: Result(False, orig(s, *a).stdout, "", 1)
    assert run_sections(adb, "s", {"a": "false"}) == {"a": "x\n"}


def test_device_lock_free_and_busy(tmp_settings):
    sm = init_db(tmp_settings.db_path)
    m = RunManager(lambda: None, FakeAdb(), None, sm, tmp_settings, lambda c: None)  # type: ignore[arg-type,return-value]
    try:
        with m.device_lock("a") as held:
            assert held is True
            seen: list[bool] = []
            t = threading.Thread(target=lambda: seen.append(m.device_lock("a").__enter__()))
            t.start()
            t.join(5)
            assert seen == [False]
        with m.device_lock("a") as again:
            assert again is True
    finally:
        sm.kw["bind"].dispose()


def test_device_lock_released_on_error(tmp_settings):
    sm = init_db(tmp_settings.db_path)
    m = RunManager(lambda: None, FakeAdb(), None, sm, tmp_settings, lambda c: None)  # type: ignore[arg-type,return-value]
    try:
        with pytest.raises(ValueError), m.device_lock("a"):
            raise ValueError("boom")
        with m.device_lock("a") as held:
            assert held is True
    finally:
        sm.kw["bind"].dispose()


def test_audit_escapes_newlines(tmp_settings):
    sm = init_db(tmp_settings.db_path)
    try:
        audit(sm, "den", "rm", "/a\nb\rc", "bad\nthing")
        with sm() as s:
            msg = s.scalars(select(LogRow)).one().message
        assert msg == "audit rm /a\\nb\\rc: bad\\nthing"
    finally:
        sm.kw["bind"].dispose()


def test_audit_swallows_commit_failure(caplog):
    def broken():
        raise RuntimeError("db gone")

    audit(broken, "den", "rm", "/a", None)  # type: ignore[arg-type]
    assert "cannot write audit row" in caplog.text


def test_audit_rows(tmp_settings):
    sm = init_db(tmp_settings.db_path)
    try:
        audit(sm, "den", "push", "/sdcard/a", None)
        audit(sm, "den", "rm", "/sdcard/b", "denied")
        with sm() as s:
            rows = s.scalars(select(LogRow).order_by(LogRow.id)).all()
        assert [(r.level, r.device, r.message) for r in rows] == [
            ("info", "den", "audit push /sdcard/a: ok"),
            ("error", "den", "audit rm /sdcard/b: denied"),
        ]
    finally:
        sm.kw["bind"].dispose()


def test_device_page_has_tabs(make_client):
    client = make_client()
    name = client.app.state.sword.config.devices[0].name
    html = client.get(f"/devices/{name}").text
    for path in ("", "/live", "/packages", "/files", "/history", "/settings"):
        assert f'href="/devices/{name}{path}"' in html
