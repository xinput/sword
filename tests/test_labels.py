from typing import get_args

from sword import planner
from sword.web.labels import ACTION_LABELS, describe, display

NAMES = {"org.liskovsoft.androidtv.rukeyboard": "LeanKey", "org.smarttube.stable": "SmartTube"}
LEANKEY = "org.liskovsoft.androidtv.rukeyboard/.ime.LeanbackImeService"


def test_labels_cover_every_planner_action():
    assert set(ACTION_LABELS) == set(get_args(planner.Action))


def test_describe_set_ime_uses_app_name():
    assert describe("set_ime", "ime", LEANKEY, NAMES) == "Set keyboard to LeanKey"


def test_describe_install_with_version():
    assert describe("install_apk", "org.smarttube.stable", "29.27", NAMES) == "Install/Update SmartTube to 29.27"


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
