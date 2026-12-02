import re
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from sword.config import Config, parse, to_data
from sword.db import Run, Snapshot, StepRow

EXAMPLE_TEXT = (Path(__file__).parent.parent / "examples/config.shield.yaml").read_text()


def state(client):
    return client.app.state.sword


def test_devices_list_shows_example_devices(make_client) -> None:
    client = make_client()
    names = [d.name for d in state(client).config.devices]
    assert len(names) >= 2
    r = client.get("/devices")
    assert r.status_code == 200
    for n in names:
        assert n in r.text
    assert "Devices" in r.text and 'href="/system"' in r.text  # nav


def test_missing_config_is_created_empty(tmp_settings, make_client, login) -> None:
    tmp_settings.config_path.unlink(missing_ok=True)
    from fastapi.testclient import TestClient

    from sword.web.app import create_app

    with TestClient(create_app(tmp_settings)) as c:
        login(c)
        assert c.get("/devices").status_code == 200
    assert tmp_settings.config_path.exists()


def test_add_device_duplicate_name_shows_error_and_not_saved(make_client) -> None:
    client = make_client()
    existing = state(client).config.devices[0]
    before = client.app.state.sword.settings.config_path.read_text()
    r = client.post(
        "/devices", data={"name": existing.name, "host": "10.0.0.9", "port": "5555", "profile": existing.profile}
    )
    assert r.status_code == 400
    assert "duplicate device name" in r.text
    assert state(client).settings.config_path.read_text() == before
    assert len(state(client).config.devices) == 2


def test_add_device_ok(make_client) -> None:
    client = make_client()
    profile = state(client).config.devices[0].profile
    r = client.post("/devices", data={"name": "Newbie", "host": "newbie.lan", "port": "5555", "profile": profile})
    assert r.status_code == 303
    assert "Newbie" in client.get("/devices").text
    assert "Newbie" in state(client).settings.config_path.read_text()


def test_edit_and_delete_device(make_client) -> None:
    client = make_client()
    d = state(client).config.devices[0]
    r = client.post(
        f"/devices/{d.name}/edit", data={"name": d.name, "host": "changed.lan", "port": "5556", "profile": d.profile}
    )
    assert r.status_code == 303
    assert state(client).config.device(d.name).host == "changed.lan"
    assert state(client).config.device(d.name).port == 5556
    r = client.post(f"/devices/{d.name}/delete")
    assert r.status_code == 303
    assert d.name not in [x.name for x in state(client).config.devices]


def test_edit_invalid_profile_400(make_client) -> None:
    client = make_client()
    d = state(client).config.devices[0]
    r = client.post(f"/devices/{d.name}/edit", data={"name": d.name, "host": d.host, "port": "5555", "profile": "nope"})
    assert r.status_code == 400
    assert "unknown profile" in r.text


def test_device_detail_shows_snapshot_and_runs(make_client) -> None:
    client = make_client()
    name = state(client).config.devices[0].name
    with state(client).sessions() as s:
        s.add(
            Snapshot(
                device=name,
                model="SHIELD Android TV",
                firmware="9.9.9",
                android="11",
                abi="arm64-v8a",
                app_versions={"smarttube": "31.5"},
                ime="ime/x",
                home="home/y",
            )
        )
        s.add(Run(trigger="manual", kind="plan", device=name, status="changed", finished_at=datetime.now(UTC)))
        s.commit()
    r = client.get(f"/devices/{name}")
    assert r.status_code == 200
    for needle in (
        "SHIELD Android TV",
        "9.9.9",
        "arm64-v8a",
        "smarttube 31.5",
        "ime/x",
        "home/y",
        "plan",
    ):
        assert needle in r.text
    assert client.get("/devices/nope").status_code == 404


def test_pending_changes_from_latest_plan(make_client) -> None:
    client = make_client()
    name = state(client).config.devices[0].name
    with state(client).sessions() as s:
        old = Run(trigger="manual", kind="plan", device=name, status="changed")
        s.add(old)
        s.flush()
        s.add(StepRow(run_id=old.id, seq=1, action="disable", status="planned"))
        new = Run(trigger="manual", kind="plan", device=name, status="changed")
        s.add(new)
        s.flush()
        for i in range(3):
            s.add(StepRow(run_id=new.id, seq=i, action="disable", status="planned"))
        s.add(StepRow(run_id=new.id, seq=9, action="disable", status="ok"))
        s.commit()
    assert 'data-pending="3"' in client.get("/devices").text


def test_plan_button_creates_run_and_redirects(make_client) -> None:
    client = make_client()
    name = state(client).config.devices[0].name
    r = client.post(f"/devices/{name}/run?kind=plan")
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("/runs/")
    with state(client).sessions() as s:
        run = s.scalars(select(Run)).one()
    assert (run.kind, run.device, run.trigger) == ("plan", name, "manual")
    assert loc == f"/runs/{run.id}"


def test_run_kind_validated(make_client) -> None:
    client = make_client()
    name = state(client).config.devices[0].name
    assert client.post(f"/devices/{name}/run?kind=restore").status_code == 400
    assert client.post("/devices/nope/run?kind=plan").status_code == 404


def test_busy_device_flashes(make_client) -> None:
    client = make_client()
    name = state(client).config.devices[0].name
    lock = state(client).manager._lock(name)
    lock.acquire()
    try:
        r = client.post(f"/devices/{name}/run?kind=plan")
        assert r.status_code == 303
        assert r.headers["location"] == f"/devices/{name}"
        page = client.get(r.headers["location"])
        assert f"a run is already active on {name}" in page.text
        assert f"a run is already active on {name}" not in client.get(r.headers["location"]).text  # cleared
    finally:
        lock.release()


def test_invalid_config_banner_and_409(make_client) -> None:
    client = make_client("devices:\n  - {name: A, host: h, profile: missing}\n")
    assert state(client).config is None
    for path in ("/devices", "/activity"):
        r = client.get(path)
        assert r.status_code == 200
        assert "unknown profile" in r.text
    assert client.post("/devices/A/run?kind=plan").status_code == 409
    assert client.post("/runs/all?kind=plan").status_code == 409
    assert client.post("/devices", data={"name": "x", "host": "h", "port": "1", "profile": "p"}).status_code == 409
    assert (
        client.post("/devices/A/edit", data={"name": "A", "host": "h", "port": "1", "profile": "p"}).status_code == 409
    )
    assert client.post("/devices/A/delete").status_code == 409


def test_update_config_validates_and_reloads(make_client) -> None:
    import pytest

    from sword.config import ConfigError

    client = make_client()
    st = state(client)

    def bad(c: Config) -> Config:
        c.devices.append(c.devices[0])
        return c

    with pytest.raises(ConfigError):
        st.update_config(bad)
    assert len(st.config.devices) == 2

    def sched(c: Config) -> Config:
        c.schedule = "0 5 * * *"
        return c

    st.update_config(sched)
    assert st.config.schedule == "0 5 * * *"
    assert st.scheduler.next_run().hour == 5


def test_hostile_device_name_rejected(make_client) -> None:
    client = make_client()
    profile = state(client).config.devices[0].profile
    before = state(client).settings.config_path.read_text()
    for bad in ("');alert(1);('", "a/b", "a?b", "a#b"):
        r = client.post("/devices", data={"name": bad, "host": "h", "port": "5555", "profile": profile})
        assert r.status_code == 400
        assert "device name" in r.text
        assert "<script>alert" not in r.text
    d = state(client).config.devices[0]
    r = client.post(f"/devices/{d.name}/edit", data={"name": "x/y", "host": d.host, "port": "1", "profile": profile})
    assert r.status_code == 400 and "device name" in r.text
    assert state(client).settings.config_path.read_text() == before


def test_no_inline_handlers_and_urlencoded_links(make_client) -> None:
    client = make_client()
    name = state(client).config.devices[0].name
    for path in ("/devices", f"/devices/{name}", "/activity"):
        text = client.get(path).text.lower()
        assert "onsubmit=" not in text and "onclick=" not in text
    assert 'data-confirm="Remove' in client.get(f"/devices/{name}/settings").text


def test_pending_changes_ignore_restore_plans(make_client) -> None:
    from sword.executor import RestoreSpec

    client = make_client()
    name = state(client).config.devices[0].name
    with state(client).sessions() as s:
        normal = Run(trigger="manual", kind="plan", device=name, status="changed")
        s.add(normal)
        s.flush()
        s.add(StepRow(run_id=normal.id, seq=0, action="disable", status="planned"))
        restore = Run(trigger="manual", kind="plan", device=name, status="changed")
        s.add(restore)
        s.flush()
        for i in range(5):
            s.add(StepRow(run_id=restore.id, seq=i, action="enable_pkg", status="planned"))
        s.commit()
        restore_id = restore.id
    state(client).manager._restores[restore_id] = RestoreSpec("profile", None)
    assert 'data-pending="1"' in client.get("/devices").text


# -- drift badges and check ---------------------------------------------------


def put_status(client, device, **kw):
    import json

    from sword.db import DeviceStatus

    for k in ("drift", "updates", "warnings"):
        if k in kw:
            kw[k] = json.dumps(kw[k])
    with state(client).sessions() as s:
        s.add(DeviceStatus(device=device, **kw))
        s.commit()


def item(step_id="s1", target="com.x.y"):
    return {"step_id": step_id, "action": "disable", "target": target, "before": "enabled", "after": "disabled"}


def first_device(client) -> str:
    return state(client).config.devices[0].name


def test_badge_not_checked(make_client) -> None:
    assert "not checked" in make_client().get("/devices").text


def test_badge_in_sync_links_to_run(make_client) -> None:
    client = make_client()
    put_status(client, first_device(client), last_run_id=7)
    r = client.get("/devices")
    assert "in sync" in r.text and 'href="/runs/7"' in r.text


def test_badge_without_run_has_no_link(make_client) -> None:
    client = make_client()
    put_status(client, first_device(client))
    r = client.get("/devices")
    assert "in sync" in r.text and 'href="/runs/None"' not in r.text


def test_badge_drifted(make_client) -> None:
    client = make_client()
    put_status(client, first_device(client), drift=[item("a"), item("b")])
    assert "2 drifted" in client.get("/devices").text


def test_badge_updates(make_client) -> None:
    client = make_client()
    put_status(client, first_device(client), updates=[item()])
    text = client.get("/devices").text
    assert "1 update<" in text and "1 updates" not in text


def test_badge_two_updates_plural(make_client) -> None:
    client = make_client()
    put_status(client, first_device(client), updates=[item("a"), item("b")])
    assert "2 updates" in client.get("/devices").text


def test_badge_unreachable_shows_stale_lists(make_client) -> None:
    client = make_client()
    name = first_device(client)
    put_status(client, name, reachable=False, drift=[item(target="com.stale.pkg")])
    assert "unreachable" in client.get("/devices").text
    page = client.get(f"/devices/{name}").text
    assert "unreachable" in page and "com.stale.pkg" in page and "stale" in page


def test_device_page_lists_drift_and_updates(make_client) -> None:
    client = make_client()
    name = first_device(client)
    put_status(client, name, drift=[item(target="com.drift.pkg")], updates=[item(target="com.update.pkg")])
    page = client.get(f"/devices/{name}").text
    assert "com.drift.pkg" in page and "com.update.pkg" in page and ">Check<" in page


def test_status_of_removed_device_not_shown(make_client) -> None:
    client = make_client()
    put_status(client, "Ghost", drift=[item()])
    page = client.get("/devices").text
    assert "Ghost" not in page and "1 drifted" not in page


def test_check_now_starts_check_run(make_client) -> None:
    client = make_client()
    name = first_device(client)
    r = client.post(f"/devices/{name}/run?kind=check")
    assert r.status_code == 303 and r.headers["location"].startswith("/runs/")
    with state(client).sessions() as s:
        run = s.scalars(select(Run)).one()
    assert (run.kind, run.trigger) == ("check", "manual")


def test_device_page_shows_warnings(make_client) -> None:
    client = make_client()
    name = first_device(client)
    put_status(client, name, warnings=["com.nvidia.ota not re-enabled"])
    page = client.get(f"/devices/{name}").text
    assert 'class="note"' in page and "com.nvidia.ota not re-enabled" in page


def test_device_page_drift_missing_values_dash(make_client) -> None:
    client = make_client()
    name = first_device(client)
    gone = {"step_id": "s1", "action": "install_apk", "target": "com.x.y", "before": None, "after": None}
    put_status(client, name, drift=[gone])
    page = client.get(f"/devices/{name}").text
    assert "com.x.y" in page and "None" not in page


# -- device frame (UI redesign) ------------------------------------------------

ROOM_CONFIG = EXAMPLE_TEXT.replace(
    "  - {name: Lounge, host: 192.0.2.149, profile: shield}",
    "  - {name: Living_Room, host: 192.0.2.149, profile: shield, room: living room}",
)


def add_plan(client, device, steps=1):
    with state(client).sessions() as s:
        run = Run(trigger="manual", kind="plan", device=device, status="ok", summary=f"{steps} planned")
        s.add(run)
        s.flush()
        for i in range(steps):
            s.add(StepRow(run_id=run.id, seq=i, action="disable_pkg", target=f"com.x.p{i}", status="planned"))
        s.commit()
        return run.id


def test_device_room_roundtrip() -> None:
    c = parse(ROOM_CONFIG)
    assert c.device("Living_Room").room == "living room"
    assert all("room" not in d for d in to_data(parse(EXAMPLE_TEXT))["devices"])


def test_device_room_empty_is_none() -> None:
    c = parse(ROOM_CONFIG.replace("room: living room", "room: ''"))
    assert c.device("Living_Room").room is None


def test_device_tabs_and_actions(make_client) -> None:
    client = make_client(ROOM_CONFIG)
    t = client.get("/devices/Living_Room").text
    for tab in ["", "/live", "/packages", "/files", "/history", "/settings"]:
        assert f'href="/devices/Living_Room{tab}"' in t
    assert 'action="/devices/Living_Room/run?kind=check"' in t and 'class="menu"' in t
    assert 'action="/devices/Living_Room/run?kind=backup"' in t
    assert re.search(r'href="/devices/Living_Room"[^>]*aria-current="page"', t)
    assert "living room" in t


def test_apply_button_counts_pending(make_client) -> None:
    client = make_client()
    add_plan(client, "Study", steps=1)
    assert "Apply 1 change<" in client.get("/devices/Study").text
    add_plan(client, "Study", steps=3)
    assert "Apply 3 changes<" in client.get("/devices/Study/history").text


def test_dashboard_redirects_to_live(make_client) -> None:
    client = make_client(ROOM_CONFIG)
    r = client.get("/devices/Living_Room/dashboard")
    assert r.status_code == 301 and r.headers["location"] == "/devices/Living_Room/live"
    t = client.get("/devices/Living_Room/live").text
    assert 'hx-get="/devices/Living_Room/dashboard/live"' in t


def test_settings_tab_edits_room(make_client) -> None:
    client = make_client(ROOM_CONFIG)
    page = client.get("/devices/Living_Room/settings").text
    assert 'name="room"' in page and 'id="remove"' in page
    r = client.post(
        "/devices/Living_Room/edit",
        data={"name": "Living_Room", "host": "h", "port": 5555, "profile": "shield", "room": "attic"},
    )
    assert r.headers["location"] == "/devices/Living_Room/settings"
    assert state(client).config.device("Living_Room").room == "attic"


def test_settings_tab_validation_error_rerenders(make_client) -> None:
    client = make_client(ROOM_CONFIG)
    r = client.post(
        "/devices/Living_Room/edit", data={"name": "Living_Room", "host": "h", "port": 5555, "profile": "nope"}
    )
    assert r.status_code == 400 and 'name="room"' in r.text and "unknown profile" in r.text


def test_history_tab_lists_runs(make_client) -> None:
    client = make_client()
    run_id = add_plan(client, "Study")
    t = client.get("/devices/Study/history").text
    assert f'href="/runs/{run_id}"' in t and 'href="/activity?device=Study"' in t


def test_add_device_with_room(make_client) -> None:
    client = make_client()
    client.post("/devices", data={"name": "Den", "host": "den.lan", "port": "5555", "profile": "shield", "room": "den"})
    assert state(client).config.device("Den").room == "den"


# -- device overview tab ---------------------------------------------------------

BRIDGE = "com.google.android.tv.remote.service/.ImeBridgeService"
LEANKEY_PKG = "org.liskovsoft.androidtv.rukeyboard"


def add_ime_plan(client, device):
    with state(client).sessions() as s:
        s.add(Snapshot(device=device, model="SHIELD Android TV", firmware="9.1.0", android="11", ime=BRIDGE))
        run = Run(trigger="manual", kind="plan", device=device, status="ok", summary="1 planned")
        s.add(run)
        s.flush()
        s.add(
            StepRow(
                run_id=run.id,
                seq=0,
                action="set_ime",
                target="leankey",
                before=BRIDGE,
                after=LEANKEY_PKG,
                status="planned",
            )
        )
        s.commit()
        return run.id


def test_overview_lists_planned_step_in_plain_words(make_client) -> None:
    client = make_client()
    add_ime_plan(client, "Study")
    t = client.get("/devices/Study").text
    assert "What Apply would change" in t
    assert "Set keyboard to LeanKey" in t and 'title="set_ime"' in t
    assert ">set_ime<" not in t  # the code is not shown as text
    assert '<code class="chip-from">com.google.android.tv.remote.service</code>' in t
    assert '<code class="chip-to">LeanKey</code>' in t
    assert "temporary keyboard" in t


def test_overview_in_sync_message(make_client) -> None:
    client = make_client()
    add_plan(client, "Study", steps=0)
    assert "Nothing to change." in client.get("/devices/Study").text


def test_overview_shows_check_findings_without_plan(make_client) -> None:
    client = make_client()
    put_status(
        client,
        "Study",
        drift=[
            {"step_id": "s", "action": "disable_pkg", "target": "com.x.y", "before": "enabled", "after": "disabled"}
        ],
    )
    t = client.get("/devices/Study").text
    assert "Found by the last check" in t and "Disable com.x.y" in t


def test_overview_facts_from_snapshot(make_client) -> None:
    client = make_client()
    add_ime_plan(client, "Study")
    t = client.get("/devices/Study").text
    assert "SHIELD Android TV" in t and "9.1.0 · Android 11" in t and "SmartTube" in t


# -- failed plans and checks (UI review 2026-11) ---------------------------------


def add_run(client, device, kind, status, summary="RuntimeError: no network"):
    with state(client).sessions() as s:
        run = Run(trigger="manual", kind=kind, device=device, status=status, summary=summary)
        s.add(run)
        s.commit()
        return run.id


def test_failed_plan_is_not_reported_as_in_sync(make_client) -> None:
    client = make_client()
    run_id = add_run(client, "Study", "plan", "failed")
    t = client.get("/devices/Study").text
    assert "Nothing to change." not in t
    assert "The last plan failed" in t and f'href="/runs/{run_id}"' in t
    assert "Unexpected error: no network" in t  # the exception class stays on the run page
    row = re.search(
        r"<tr>\s*<td[^>]*><a href=\"/devices/Study\">.*?</tr>", client.get("/devices").text, re.DOTALL
    )
    assert row is not None and 'data-pending=""' in row.group(0)


def test_failed_check_shows_on_badge_and_overview(make_client) -> None:
    client = make_client()
    run_id = add_run(client, "Study", "check", "failed")
    assert "check failed" in client.get("/devices/Study").text
    t = client.get("/").text
    assert "check failed" in t
    assert f'last check <a href="/runs/{run_id}">failed' in t


def test_check_failed_before_last_status_is_ignored(make_client) -> None:
    client = make_client()
    run_id = add_run(client, "Study", "check", "failed")
    put_status(client, "Study", reachable=True, last_run_id=run_id + 1)
    t = client.get("/devices/Study").text
    assert "check failed" not in t and "in sync" in t


def test_app_version_none_reads_not_installed(make_client) -> None:
    client = make_client()
    with state(client).sessions() as s:
        s.add(Snapshot(device="Study", taken_at=datetime.now(UTC), app_versions={"smarttube": None}))
        s.commit()
    t = client.get("/devices/Study").text
    assert "smarttube not installed" in t and "None" not in t


# -- a plan only holds until the device changes ----------------------------------


def add_check(client, device, steps=1, status="ok"):
    with state(client).sessions() as s:
        run = Run(trigger="manual", kind="check", device=device, status=status, summary=f"{steps} planned")
        s.add(run)
        s.flush()
        for i in range(steps):
            s.add(StepRow(run_id=run.id, seq=i, action="disable_pkg", target=f"com.x.c{i}", status="planned"))
        s.commit()
        return run.id


def pending_cell(client, device):
    row = re.search(rf"<tr>\s*<td[^>]*><a href=\"/devices/{device}\">.*?</tr>", client.get("/devices").text, re.DOTALL)
    assert row is not None
    return row.group(0)


def test_apply_after_a_plan_clears_the_pending_changes(make_client) -> None:
    client = make_client()
    add_plan(client, "Study", steps=2)
    add_run(client, "Study", "apply", "changed", summary="2 changed")
    t = client.get("/devices/Study").text
    assert "com.x.p0" not in t and "com.x.p1" not in t
    assert "Apply 2 changes" not in t
    assert 'data-pending=""' in pending_cell(client, "Study")


def test_unreachable_apply_keeps_the_plan(make_client) -> None:
    client = make_client()
    add_plan(client, "Study", steps=2)
    add_run(client, "Study", "apply", "unreachable", summary="not reachable")
    t = client.get("/devices/Study").text
    assert "com.x.p0" in t and "Apply 2 changes" in t


def test_partial_apply_still_clears_the_plan(make_client) -> None:
    client = make_client()
    add_plan(client, "Study", steps=2)
    add_run(client, "Study", "apply", "partial", summary="1 changed, 1 failed")
    assert "com.x.p0" not in client.get("/devices/Study").text


def test_rollback_and_restore_also_clear_the_plan(make_client) -> None:
    for kind in ("rollback", "restore"):
        client = make_client()
        add_plan(client, "Study", steps=1)
        add_run(client, "Study", kind, "changed", summary="1 changed")
        assert "com.x.p0" not in client.get("/devices/Study").text


def test_check_after_an_apply_shows_what_is_left(make_client) -> None:
    client = make_client()
    add_plan(client, "Study", steps=2)
    add_run(client, "Study", "apply", "changed", summary="2 changed")
    add_check(client, "Study", steps=1)
    t = client.get("/devices/Study").text
    assert "com.x.c0" in t and "from the check at" in t
    assert "Apply 1 change" in t and "com.x.p0" not in t


def test_empty_check_after_an_apply_reports_in_sync(make_client) -> None:
    client = make_client()
    add_plan(client, "Study", steps=2)
    add_run(client, "Study", "apply", "changed", summary="2 changed")
    add_check(client, "Study", steps=0)
    assert "Nothing to change." in client.get("/devices/Study").text


def test_add_device_rejects_an_option_like_host(make_client) -> None:
    client = make_client()
    profile = state(client).config.devices[0].profile
    r = client.post("/devices", data={"name": "Bad", "host": "-a", "port": "5555", "profile": profile})
    assert r.status_code == 400 and "host name" in r.text
    r = client.post("/devices", data={"name": "Bad", "host": "tv", "port": "70000", "profile": profile})
    assert r.status_code == 400
