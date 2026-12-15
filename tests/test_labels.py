from typing import get_args

from sword import planner
from sword.web.labels import ACTION_LABELS, describe, display, run_summary

NAMES = {"org.liskovsoft.androidtv.rukeyboard": "LeanKey", "org.smarttube.stable": "SmartTube"}
LEANKEY = "org.liskovsoft.androidtv.rukeyboard/.ime.LeanbackImeService"


def test_labels_cover_every_planner_action():
    assert set(ACTION_LABELS) == set(get_args(planner.Action))


def test_describe_set_ime_uses_app_name():
    assert describe("set_ime", "ime", LEANKEY, NAMES) == "Set keyboard to LeanKey"


def test_describe_install_with_version():
    assert describe("install_apk", "org.smarttube.stable", "29.27", NAMES) == "Install or update SmartTube to 29.27"


def test_describe_unknown_package_falls_back_to_package():
    assert describe("disable_pkg", "com.nvidia.stats", None, NAMES) == "Disable com.nvidia.stats"


def test_describe_setting():
    assert describe("put_setting", "global/window_animation_scale", "0.5", {}) == (
        "Set global/window_animation_scale to 0.5"
    )


def test_display_values():
    assert display(None, NAMES) == "not set"
    assert display("com.google.android.tv.remote.service/.ImeBridgeService", NAMES) == (
        "com.google.android.tv.remote.service"
    )
    assert display(LEANKEY, NAMES) == "LeanKey"


def test_unknown_action_code_is_shown_raw():
    assert ACTION_LABELS.get("frobnicate", "frobnicate") == "frobnicate"
    assert describe("frobnicate", "x", None, {}) == "frobnicate x"


def _run(kind, status="ok", summary="", started=None):
    from datetime import UTC, datetime

    from sword.db import Run

    return Run(
        device="Deck",
        kind=kind,
        trigger="manual",
        status=status,
        summary=summary,
        started_at=started or datetime.now(UTC),
    )


def _step(action, target, after=None):
    from sword.db import StepRow

    return StepRow(seq=0, action=action, target=target, after=after, status="planned")


def test_run_summary_plan_with_steps():
    steps = [_step("set_ime", "leankey", "org.liskovsoft.androidtv.rukeyboard"), _step("disable_pkg", "com.a")]
    assert run_summary(_run("plan"), steps, NAMES) == "2 changes planned: set keyboard to LeanKey"


def test_run_summary_in_sync():
    assert run_summary(_run("check"), [], NAMES) == "In sync"
    assert run_summary(_run("plan"), [], NAMES) == "Nothing to change"


def test_run_summary_lowercases_only_the_first_letter():
    steps = [_step("install_apk", "org.smarttube.stable", "29.27")]
    assert run_summary(_run("plan"), steps, NAMES) == "1 change planned: install or update SmartTube to 29.27"


def test_run_summary_backup_and_failure():
    assert run_summary(_run("backup"), [], NAMES) == "Packages, settings, launcher and keyboard saved"
    assert run_summary(_run("plan", "unreachable", "device offline"), [], NAMES) == "device offline"
    assert run_summary(_run("apply", "changed", "3 changed"), [], NAMES) == "3 changed"


# -- timestamp filters --------------------------------------------------------


def test_ts_renders_stored_utc_in_local_time(monkeypatch):
    # stored timestamps are naive UTC; `when` and the scheduler show local time, so `ts`
    # must too or the same page shows two clocks
    from datetime import UTC, datetime, timedelta, timezone

    from sword.web.deps import _ts, _when

    plus_two = timezone(timedelta(hours=2))
    monkeypatch.setattr("sword.web.deps._localzone", lambda: plus_two)
    stored = datetime(2026, 3, 1, 12, 0, 0)  # naive UTC, as the DB holds it

    assert _ts(stored) == "2026-03-01 14:00:00"
    assert _ts(datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)) == "2026-03-01 14:00:00"
    assert _ts(None) == "–"
    assert _when(stored).endswith(("14:00", "Mar"))  # same clock as ts


def test_describe_grant_perm():
    names = {"smarttube": "SmartTube", "org.smarttube.stable": "SmartTube"}
    text = describe("grant_perm", "smarttube", "android.permission.WRITE_EXTERNAL_STORAGE", names)
    assert text == "Grant WRITE_EXTERNAL_STORAGE to SmartTube"


def test_plain_failure_drops_the_exception_class() -> None:
    from sword.web.labels import plain_failure

    assert plain_failure("RuntimeError: no network") == "Unexpected error: no network"
    assert plain_failure("device unreachable") == "device unreachable"
    assert plain_failure(None) is None


def test_split_changes_counts_installs_over_a_version_as_updates():
    from sword.web.labels import change_split, split_changes

    steps = [
        {"action": "install_apk", "before": "1.0"},
        {"action": "install_apk", "before": None},
        {"action": "disable_pkg", "before": "enabled"},
    ]
    assert split_changes(steps) == (2, 1, 0)
    assert change_split(2, 1) == "2 drift, 1 update" and change_split(0, 3) == "3 updates"


def test_temporary_keyboard_step_is_neither_drift_nor_update():
    """The rule of sword.drift.classify: switching back from a temporary keyboard is its own kind."""
    from sword.web.labels import change_split, split_changes

    bridge = "com.google.android.tv.remote.service/com.google.android.tv.remote.service.ImeBridgeService"
    steps = [{"action": "set_ime", "before": bridge}, {"action": "set_ime", "before": "x/.Other"}]
    assert split_changes(steps) == (1, 0, 1)
    assert split_changes(steps, temporary_imes=()) == (2, 0, 0)
    assert change_split(0, 0, 1) == "switch keyboard back"
    assert change_split(1, 2, 1) == "1 drift, 2 updates, switch keyboard back"


def test_run_result_in_one_wording():
    from sword.web.labels import run_result

    steps = [{"action": "install_apk", "before": "1"}, {"action": "set_ime", "before": None}]
    assert run_result(_run("check", "ok", "2 planned"), steps) == "1 drift, 1 update"
    assert run_result(_run("check", "ok", "0 planned"), []) == "In sync"
    assert run_result(_run("plan", "ok", "2 planned"), steps) == "2 changes planned"
    assert run_result(_run("plan", "partial", "2 planned, 1 failed"), steps) == "2 changes planned, 1 failed"
    assert run_result(_run("plan", "ok", "0 planned"), []) == "Nothing to change"
    assert run_result(_run("plan", "failed", "RuntimeError: boom"), []) == "Unexpected error: boom"
    assert run_result(_run("apply", "changed", "3 changed"), []) == "3 changed"


def test_drift_reason_counts_every_change():
    from sword.web.labels import drift_reason

    items = [{"action": "disable_pkg", "target": "com.x"}]
    assert drift_reason(items, NAMES, total=6) == "Disable com.x is pending. (+5 more)"
    assert drift_reason(items, NAMES) == "Disable com.x is pending."
