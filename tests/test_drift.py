import json
from pathlib import Path

import pytest
from sqlalchemy import select

from sword.db import DeviceStatus, init_db
from sword.drift import classify, fingerprint, notices, record, record_unreachable, send_notices
from sword.planner import Action, Plan, Step
from sword.state import DeviceState

OTHER_ACTIONS = [
    "open_playstore",
    "set_ime",
    "set_home",
    "disable_pkg",
    "uninstall_pkg",
    "enable_pkg",
    "reinstall_pkg",
    "put_setting",
    "delete_setting",
]


@pytest.fixture
def session(tmp_path: Path):
    maker = init_db(tmp_path / "sword.db")
    with maker() as s:
        yield s
    maker.kw["bind"].dispose()


def _state(installed: set[str] = frozenset()) -> DeviceState:
    return DeviceState(
        model="m",
        firmware="f",
        android="a",
        abi="arm64-v8a",
        known=frozenset(installed),
        installed=frozenset(installed),
        disabled=frozenset(),
        versions={},
        settings={},
        imes=[],
        default_ime=None,
        home=None,
    )


def _step(action: Action = "disable_pkg", target: str = "com.x", **kw) -> Step:
    return Step(f"{action}:{target}", action, target, kw.pop("before", None), kw.pop("after", None), **kw)


def _apk(app: str = "app", package: str = "com.app") -> Step:
    return _step("install_apk", app, before="1", after="2", data={"package": package})


class FakeNotifier:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.sent: list[tuple[str, str, str]] = []

    def send(self, title, message, priority) -> bool:
        self.sent.append((title, message, priority))
        return self.ok


def test_classify_update_vs_missing_app():
    step = _apk()
    assert classify(step, _state({"com.app"})) == "update"
    assert classify(step, _state()) == "drift"


@pytest.mark.parametrize("action", OTHER_ACTIONS)
def test_classify_every_other_action_is_drift(action):
    assert classify(_step(action), _state({"com.x"})) == "drift"


def test_fingerprint_empty_and_order_independent():
    a, b = _step(target="a"), _step(target="b")
    assert fingerprint([]) == ""
    assert fingerprint([a, b]) == fingerprint([b, a])
    assert len(fingerprint([a])) == 64
    assert fingerprint([a]) != fingerprint([a, b])


def test_record_upsert_and_unreachable_keeps_lists(session):
    plan = Plan([_step(target="a", before="enabled", after="disabled"), _apk()], ["w"])
    row = record(session, "tv", plan, _state({"com.app"}), 1)
    assert row.reachable and row.last_run_id == 1 and row.checked_at is not None
    assert json.loads(row.drift) == [
        {"step_id": "disable_pkg:a", "action": "disable_pkg", "target": "a", "before": "enabled", "after": "disabled"}
    ]
    assert json.loads(row.updates)[0]["step_id"] == "install_apk:app"
    assert json.loads(row.warnings) == ["w"]
    assert row.drift_fp == fingerprint([plan.steps[0]]) and row.update_fp == fingerprint([plan.steps[1]])

    record_unreachable(session, "tv", 2)
    row = session.get(DeviceStatus, "tv")
    assert not row.reachable and row.last_run_id == 2
    assert json.loads(row.drift)[0]["target"] == "a"

    record(session, "tv", Plan(), _state(), 3)
    row = session.get(DeviceStatus, "tv")
    assert row.reachable and row.drift == "[]" and row.drift_fp == ""
    assert len(session.scalars(select(DeviceStatus)).all()) == 1


def test_record_unreachable_advances_checked_at(session):
    # an offline device is re-checked every drift cycle; leaving checked_at at the last
    # *successful* check freezes the overview's "last check" while the checks keep running
    record(session, "tv", Plan(), _state(), 1)
    first = session.get(DeviceStatus, "tv").checked_at

    record_unreachable(session, "tv", 2)

    assert session.get(DeviceStatus, "tv").checked_at > first


def test_record_unreachable_without_row_creates_one(session):
    record_unreachable(session, "tv", 1)
    row = session.get(DeviceStatus, "tv")
    assert not row.reachable and row.drift == "[]"


def _drift_row(session, n: int = 1) -> DeviceStatus:
    return record(session, "tv", Plan([_step(target=f"p{i}") for i in range(n)]), _state(), 1)


def test_notice_drift_changed(session):
    row = _drift_row(session, 7)
    [n] = notices(row, False)
    assert n.title == "tv: 7 drifted" and n.priority == "default"
    assert n.message.splitlines() == [f"disable_pkg p{i}" for i in range(5)]
    assert n.marks == {"notified_drift_fp": row.drift_fp}


def test_notice_back_in_sync(session):
    row = _drift_row(session)
    row.notified_drift_fp = row.drift_fp
    row = record(session, "tv", Plan(), _state(), 2)
    [n] = notices(row, False)
    assert n.title == "tv: back in sync" and n.priority == "low"
    assert n.marks == {"notified_drift_fp": ""}


def test_notice_updates_changed(session):
    row = record(session, "tv", Plan([_apk()]), _state({"com.app"}), 1)
    [n] = notices(row, True)
    assert n.title == "tv: 1 update" and n.priority == "low"
    assert n.message == "app 1 -> 2"
    assert n.marks == {"notified_update_fp": row.update_fp}


def test_notice_two_updates_plural(session):
    row = record(session, "tv", Plan([_apk(), _apk("b", "com.b")]), _state({"com.app", "com.b"}), 1)
    [n] = notices(row, True)
    assert n.title == "tv: 2 updates"


def test_notice_unreachable_and_reachable_again(session):
    record_unreachable(session, "tv", 1)
    [n] = notices(session.get(DeviceStatus, "tv"), False)
    assert n.title == "tv: unreachable" and n.priority == "default"
    assert n.marks == {"notified_reachable": False}
    row = record(session, "tv", Plan(), _state(), 2)
    row.notified_reachable = False
    [n] = notices(row, False)
    assert n.title == "tv: reachable again" and n.priority == "low"
    assert n.marks == {"notified_reachable": True}


def test_same_drift_twice_notifies_once(session):
    notifier = FakeNotifier()
    _drift_row(session)
    send_notices(session, "tv", notifier, False)
    _drift_row(session)
    send_notices(session, "tv", notifier, False)
    assert len(notifier.sent) == 1


def test_updates_silent_without_notify_updates(session):
    notifier = FakeNotifier()
    record(session, "tv", Plan([_apk()]), _state({"com.app"}), 1)
    send_notices(session, "tv", notifier, False)
    assert notifier.sent == []
    send_notices(session, "tv", notifier, True)
    assert len(notifier.sent) == 1


def test_unreachable_suppresses_drift_notice(session):
    notifier = FakeNotifier()
    _drift_row(session)
    record_unreachable(session, "tv", 2)
    send_notices(session, "tv", notifier, True)
    assert [t for t, _, _ in notifier.sent] == ["tv: unreachable"]


def test_failed_send_not_marked(session):
    _drift_row(session)
    send_notices(session, "tv", FakeNotifier(ok=False), False)
    assert session.get(DeviceStatus, "tv").notified_drift_fp == ""
    notifier = FakeNotifier()
    send_notices(session, "tv", notifier, False)
    assert len(notifier.sent) == 1
    assert session.get(DeviceStatus, "tv").notified_drift_fp != ""


def test_send_notices_without_row_is_noop(session):
    send_notices(session, "tv", FakeNotifier(), True)


BRIDGE = "com.google.android.tv.remote.service/.ImeBridgeService"


def _ime_state(ime: str | None) -> DeviceState:
    return _state().__class__(**{**_state().__dict__, "default_ime": ime})


@pytest.mark.parametrize(
    "ime",
    [BRIDGE, "com.google.android.tv.remote.service/com.google.android.tv.remote.service.ImeBridgeService"],
)
def test_classify_set_ime_while_temporary_ime_active(ime):
    step = _step("set_ime", "leankey", before=ime, after="org.liskovsoft.androidtv.rukeyboard")
    assert classify(step, _ime_state(ime), [BRIDGE]) == "temporary"


def test_classify_set_ime_other_ime_or_feature_off_is_drift():
    step = _step("set_ime", "leankey")
    assert classify(step, _ime_state("com.google.android.inputmethod.latin/.LatinIME"), [BRIDGE]) == "drift"
    assert classify(step, _ime_state(BRIDGE), []) == "drift"
    assert classify(step, _ime_state(None), [BRIDGE]) == "drift"


def test_classify_other_steps_ignore_temporary_ime():
    assert classify(_step("disable_pkg"), _ime_state(BRIDGE), [BRIDGE]) == "drift"


def test_record_temporary_ime_is_not_drift_and_sends_no_notice(session):
    ime_step = _step("set_ime", "leankey", before=BRIDGE, after="org.liskovsoft.androidtv.rukeyboard")
    row = record(session, "dev", Plan(steps=[ime_step]), _ime_state(BRIDGE), 1, [BRIDGE])
    assert json.loads(row.drift) == []
    assert row.drift_fp == ""
    assert any("temporary keyboard" in w and BRIDGE in w for w in json.loads(row.warnings))
    assert notices(row, notify_updates=True) == []


def test_record_without_temporary_list_keeps_drift(session):
    ime_step = _step("set_ime", "leankey", before=BRIDGE)
    row = record(session, "dev", Plan(steps=[ime_step]), _ime_state(BRIDGE), 1)
    assert [e["action"] for e in json.loads(row.drift)] == ["set_ime"]


def test_fingerprint_counts_the_install_version():
    v2 = _step("install_apk", "app", before="1", after="2", data={"package": "com.app"})
    v3 = _step("install_apk", "app", before="1", after="3", data={"package": "com.app"})
    assert fingerprint([v2]) != fingerprint([v3])
    # other actions keep the id-only fingerprint
    assert fingerprint([_step(after="x")]) == fingerprint([_step(after="y")])


def test_newer_pending_version_notifies_again(session):
    record(session, "tv", Plan([_apk()]), _state({"com.app"}), 1)
    n = FakeNotifier()
    send_notices(session, "tv", n, notify_updates=True)
    assert len(n.sent) == 1
    newer = _step("install_apk", "app", before="1", after="3", data={"package": "com.app"})
    record(session, "tv", Plan([newer]), _state({"com.app"}), 2)
    send_notices(session, "tv", n, notify_updates=True)
    assert len(n.sent) == 2 and "1 -> 3" in n.sent[1][1]


def test_unresolved_release_keeps_previous_entries(session):
    missing = _apk("gone", "com.gone")
    record(session, "tv", Plan([_apk(), missing]), _state({"com.app"}), 1)
    n = FakeNotifier()
    send_notices(session, "tv", n, notify_updates=True)
    sent = len(n.sent)
    # the next check cannot resolve either release: both drop out of the plan
    row = record(session, "tv", Plan(), _state({"com.app"}), 2, unresolved={"app", "gone"})
    assert [e["target"] for e in json.loads(row.updates)] == ["app"]
    assert [e["target"] for e in json.loads(row.drift)] == ["gone"]
    send_notices(session, "tv", n, notify_updates=True)
    assert len(n.sent) == sent  # no "back in sync", no update reset
    assert row.notified_update_fp == row.update_fp


def test_unresolved_release_drops_entry_once_device_runs_that_version(session):
    record(session, "tv", Plan([_apk()]), _state({"com.app"}), 1)
    state = _state({"com.app"})
    state.versions["app"] = "2"
    row = record(session, "tv", Plan(), state, 2, unresolved={"app"})
    assert json.loads(row.updates) == []


def _old_fp(*ids: str) -> str:
    import hashlib

    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def test_old_format_notified_fingerprint_is_migrated_silently(session):
    # stored by a version that fingerprinted step ids only: the same steps must not notify again after the upgrade
    row = record(session, "tv", Plan([_apk(), _apk("gone", "com.gone")]), _state({"com.app"}), 1)
    row.notified_update_fp = _old_fp("install_apk:app")
    row.notified_drift_fp = _old_fp("install_apk:gone")
    session.commit()
    n = FakeNotifier()
    send_notices(session, "tv", n, notify_updates=True)
    assert n.sent == []
    row = session.get(DeviceStatus, "tv")
    assert row.notified_update_fp == row.update_fp and row.notified_drift_fp == row.drift_fp
    # a newer version still notifies afterwards
    newer = _step("install_apk", "app", before="1", after="3", data={"package": "com.app"})
    record(session, "tv", Plan([newer, _apk("gone", "com.gone")]), _state({"com.app"}), 2)
    send_notices(session, "tv", n, notify_updates=True)
    assert [t for t, _, _ in n.sent] == ["tv: 1 update"]


def test_old_format_fingerprint_of_other_steps_still_notifies(session):
    row = record(session, "tv", Plan([_apk("gone", "com.gone")]), _state(), 1)
    row.notified_drift_fp = _old_fp("install_apk:other")
    session.commit()
    n = FakeNotifier()
    send_notices(session, "tv", n, notify_updates=True)
    assert [t for t, _, _ in n.sent] == ["tv: 1 drifted"]
