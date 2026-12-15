"""Page details from the UI review: change counts, Apply all confirmation, grouped changes, schedule zone."""

import html
import json
import re
from datetime import UTC, datetime, timedelta

from sword.db import DeviceStatus, Run, StepRow


def state(client):
    return client.app.state.sword


def add_run(client, device, steps, kind="plan", status="ok", **extra):
    """A finished plan or check with planned steps given as (action, target, before, after)."""
    with state(client).sessions() as s:
        run = Run(trigger="manual", kind=kind, device=device, status=status, summary=f"{len(steps)} planned", **extra)
        s.add(run)
        s.flush()
        for i, (action, target, before, after) in enumerate(steps):
            s.add(
                StepRow(
                    run_id=run.id, seq=i, action=action, target=target, before=before, after=after, status="planned"
                )
            )
        s.commit()
        return run.id


def mixed(n_disable, n_updates):
    """`n_disable` drift steps and `n_updates` installs over an installed version."""
    steps = [("disable_pkg", f"com.x.p{i}", "enabled", "disabled") for i in range(n_disable)]
    steps += [("install_apk", f"app{i}", "1.0", "2.0") for i in range(n_updates)]
    return steps


def put_status(client, device, drift=0, updates=0):
    entry = {"step_id": "s", "action": "disable_pkg", "target": "com.x", "before": None, "after": None}
    with state(client).sessions() as s:
        s.add(
            DeviceStatus(
                device=device, reachable=True, drift=json.dumps([entry] * drift), updates=json.dumps([entry] * updates)
            )
        )
        s.commit()


def confirm_of(page: str) -> str:
    m = re.search(r'action="/runs/all\?kind=apply" data-confirm="([^"]*)"', page)
    assert m, "Apply all has no confirmation"
    return html.unescape(m.group(1))


def test_apply_all_asks_first_with_counts_per_device(make_client):
    client = make_client()
    add_run(client, "Lounge", mixed(19, 2))
    add_run(client, "Study", mixed(0, 1))
    for path in ("/", "/activity"):
        msg = confirm_of(client.get(path).text)
        assert msg == "Apply to 2 devices? Lounge: 21 changes. Study: 1 change. A backup is taken first.", path


def test_apply_all_confirm_without_plan(make_client):
    client = make_client()
    msg = confirm_of(client.get("/").text)
    assert "Lounge and Study: not planned yet." in msg and msg.startswith("Apply to 2 devices?")


def test_single_device_apply_has_no_confirmation(make_client):
    client = make_client()
    add_run(client, "Study", mixed(1, 0))
    t = client.get("/devices/Study").text
    assert re.search(r'<form class="inline head-actions" method="post" action="/devices/Study/run\?kind=apply">', t)
    assert 'run?kind=apply" data-confirm' not in t


def test_one_change_count_everywhere(make_client):
    client = make_client()
    add_run(client, "Lounge", mixed(19, 2))
    put_status(client, "Lounge", drift=19, updates=2)
    home = client.get("/").text
    assert "21 changes</span>" in home and "19 drifted" not in home
    assert '<p class="hint change-split">19 drift, 2 updates</p>' in home and "21 changes · " not in home
    dev = client.get("/devices/Lounge").text
    assert "21 changes</span>" in dev and "Apply 21 changes<" in dev
    assert '<p class="hint change-split">19 drift, 2 updates</p>' in dev and "21 changes · " not in dev


def test_change_count_from_status_without_plan(make_client):
    client = make_client()
    put_status(client, "Study", updates=1)
    home = client.get("/").text
    # one kind only: the badge says it all, no split line under it
    assert "1 change</span>" in home and "change-split" not in home


def test_device_changes_grouped_and_long_groups_folded(make_client):
    client = make_client()
    steps = mixed(7, 1) + [("set_ime", "leankey", "x/.Y", "org.x/.Ime"), ("put_setting", "global/a", "0", "1")]
    add_run(client, "Lounge", steps)
    t = client.get("/devices/Lounge").text
    groups = re.findall(r'<details class="change-group" data-group="(\w+)"( open)?>', t)
    assert groups == [("apps", " open"), ("home", " open"), ("disable", ""), ("settings", " open")]
    assert re.search(r"Disable</span><span class=\"count\">7</span>", t)
    assert 'class="hint">Disable</span>' not in t  # no kind label repeated on each row


def test_overview_next_apply_only_once_on_desktop(make_client):
    client = make_client()
    t = client.get("/").text
    if state(client).scheduler.next_run() is not None:
        assert '<p class="note info phone-only">' in t
    assert t.count("Next apply") <= 2  # sidebar footer, plus the phone-only note


def test_footer_and_system_show_zone(make_client):
    client = make_client()
    nxt = state(client).scheduler.next_run()
    assert nxt is not None  # the example config has a schedule
    shown = nxt.strftime("%a, %-d %b · %H:%M %Z")
    assert shown in client.get("/").text
    sys_page = client.get("/system").text
    assert shown in sys_page and "times in " in sys_page


def test_system_off_state_is_explicit(make_client):
    client = make_client()
    t = client.get("/system").text
    drift = t[t.index("<h2>Drift check</h2>") :]
    drift = drift[: drift.index("</section>")]
    if state(client).config.drift_schedule is None:
        assert "Off</span>" in drift
        assert 'placeholder="0 */6 * * *"' not in drift and "For example <code>0 */6 * * *</code>" in drift


def test_run_page_plan_steps_neutral(make_client):
    client = make_client()
    rid = add_run(client, "Lounge", mixed(1, 1))
    t = client.get(f"/runs/{rid}").text
    assert "pill-muted" in t and 'pill-warn">' not in t
    assert "<th>ms</th>" not in t
    assert '<span class="step-ids"' in t and "<code>install_apk</code>" in t


def test_run_page_apply_keeps_duration(make_client):
    client = make_client()
    rid = add_run(client, "Lounge", [], kind="apply", status="changed")
    assert "<th>ms</th>" in client.get(f"/runs/{rid}").text


def test_activity_relative_time_duration_and_check_wording(make_client):
    client = make_client()
    start = datetime.now(UTC) - timedelta(minutes=5)
    rid = add_run(
        client,
        "Lounge",
        mixed(19, 2),
        kind="check",
        status="changed",
        started_at=start,
        finished_at=start + timedelta(seconds=12),
    )
    t = client.get("/activity").text
    row = t[t.index(f'href="/runs/{rid}"') :]
    row = row[: row.index("</tr>")]
    assert "5 min ago" in row and 'title="' in row
    assert "12 s" in row
    assert "19 drift, 2 updates" in row and "planned" not in row
    assert "<th>Duration</th>" in t
    # auto-submit only for pointer choices (sword.js); a visible Filter button for keyboard users
    assert '<form class="toolbar" method="get" action="/activity" data-autosubmit>' in t
    assert "onchange=" not in t and "<button>Filter</button>" in t and "<noscript><button>Filter" not in t


def test_packages_page_filter_chips(make_client):
    client = make_client()
    t = client.get("/devices/Lounge/packages?status=user").text
    assert '<label class="chip"><input type="checkbox" name="status" value="user" checked>' in t
    assert "<noscript><button>Filter</button></noscript>" in t


# -- one wording for change counts and runs (UI review round 2) ------------------

BRIDGE = "com.google.android.tv.remote.service/.ImeBridgeService"


def test_overview_split_only_when_more_than_one_kind(make_client):
    client = make_client()
    add_run(client, "Lounge", mixed(19, 2))
    add_run(client, "Study", mixed(0, 1))
    t = client.get("/").text
    assert '<p class="hint change-split">19 drift, 2 updates</p>' in t
    assert "21 changes · 19 drift" not in t and "1 change · 1 update" not in t
    assert ">Apply 21 changes</button>" in t and ">Apply 1 change</button>" in t


def test_apply_all_confirm_sums_up_devices_in_sync(make_client):
    client = make_client()
    add_run(client, "Lounge", mixed(2, 0))
    add_run(client, "Study", [])
    msg = confirm_of(client.get("/").text)
    assert msg == "Apply to 2 devices? Lounge: 2 changes. Study is in sync. A backup is taken first."


def test_temporary_keyboard_is_not_drift(make_client):
    client = make_client()
    add_run(client, "Lounge", [("set_ime", "leankey", BRIDGE, "org.x")])
    put_status(client, "Lounge")
    t = client.get("/").text
    assert ">Switch keyboard back</button>" in t
    assert "Lounge: switch keyboard back." in confirm_of(t)
    assert "drift" not in client.get("/devices/Lounge").text.split("<main", 1)[-1].split("What Apply would change")[0]


def test_in_sync_badge_not_shown_with_pending_drift(make_client):
    client = make_client()
    add_run(client, "Lounge", mixed(1, 0))
    put_status(client, "Lounge")
    t = client.get("/devices/Lounge").text
    assert '<span class="pill pill-ok">in sync</span>' not in t and ">Apply 1 change</button>" in t


def test_history_uses_run_wording_and_relative_time(make_client):
    client = make_client()
    start = datetime.now(UTC) - timedelta(hours=2)
    add_run(client, "Lounge", mixed(1, 1), kind="check", started_at=start, finished_at=start + timedelta(seconds=60))
    add_run(client, "Lounge", mixed(3, 0), started_at=start, finished_at=start + timedelta(seconds=61))
    t = client.get("/devices/Lounge/history").text
    assert (
        "1 drift, 1 update" in t
        and "3 changes planned" in t
        and " planned</span>" not in t.replace("changes planned</span>", "")
    )
    assert "2 h ago</time>" in t
    run = client.get("/runs/1").text
    assert "2 h ago</time> · 1 min</p>" in run and "1 drift, 1 update" in run
    assert "1 min 1 s" in client.get("/activity").text


def test_running_run_duration(make_client):
    client = make_client()
    add_run(client, "Lounge", [], kind="apply", status="running", started_at=datetime.now(UTC))
    t = client.get("/activity").text
    assert '<td data-label="Duration" class="nowrap">running…</td>' in t
