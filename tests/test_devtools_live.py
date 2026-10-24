import threading

import pytest
from sqlalchemy import select

from sword.adb import FakeAdb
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


def test_run_sections_splits_output():
    adb = FakeAdb()
    adb.replies["echo @@SWORD@@a@@"] = "@@SWORD@@a@@\nline1\nline2\n@@SWORD@@b@@\nx\n"
    out = run_sections(adb, "s", {"a": "cmd1", "b": "cmd2"})
    assert out == {"a": "line1\nline2\n", "b": "x\n"}
    assert adb.calls == [("shell", "s", "echo @@SWORD@@a@@; cmd1; echo @@SWORD@@b@@; cmd2")]


def test_run_sections_missing_section_empty():
    adb = FakeAdb()
    adb.replies["echo"] = "@@SWORD@@a@@\nonly\n"
    assert run_sections(adb, "s", {"a": "c1", "b": "c2"}) == {"a": "only\n", "b": ""}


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
    for path in ("", "/dashboard", "/packages", "/files"):
        assert f'href="/devices/{name}{path}"' in html
