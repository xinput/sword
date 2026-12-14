from pathlib import Path

import pytest

from sword.adb import FakeAdb, Result
from sword.config import Config
from sword.state import (
    StateError,
    parse_granted_permissions,
    parse_home,
    parse_packages,
    parse_version_code,
    parse_version_name,
    read_state,
)

FIX = Path(__file__).parent / "fixtures" / "adb"
HOME_CMD = "cmd package resolve-activity --brief -c android.intent.category.HOME -a android.intent.action.MAIN"


def fx(name: str) -> str:
    return (FIX / name).read_text()


def test_parse_packages():
    pkgs = parse_packages(fx("pm-list-d.txt"))
    assert pkgs == frozenset({"com.nvidia.ota"})
    assert "org.mozilla.tv.firefox" in parse_packages(fx("pm-list-u.txt"))
    assert parse_packages("") == frozenset()


def test_parse_version_name_first_only():
    assert parse_version_name(fx("dumpsys-package-smarttube.txt")) == "30.12"


def test_parse_version_name_missing():
    assert parse_version_name("Unable to find package: x\n") is None


def test_parse_home_last_line():
    assert parse_home(fx("resolve-home.txt")) == "com.spocky.projengmenu/.ui.home.MainActivity"
    assert parse_home("\n\n") is None


@pytest.fixture
def cfg() -> Config:
    return Config.model_validate(
        {
            "apps": {
                "tube": {"name": "T", "package": "com.liskovsoft.smarttubetv.beta", "source": {"playstore": True}},
                "gone": {"name": "G", "package": "com.gone", "source": {"playstore": True}},
                "other": {"name": "O", "package": "com.other", "source": {"playstore": True}},
            },
            "profiles": {
                "p": {
                    "apps": ["tube", "gone"],
                    "settings": [
                        {"ns": "global", "key": "a", "value": "1"},
                        {"ns": "secure", "key": "b", "value": "2"},
                    ],
                }
            },
            "devices": [{"name": "D", "host": "h", "profile": "p"}],
        }
    )


def fake() -> FakeAdb:
    a = FakeAdb()
    a.replies = {
        "getprop ro.product.model": fx("getprop-model.txt"),
        "getprop ro.build.display.id": fx("getprop-display-id.txt"),
        "getprop ro.build.version.release": fx("getprop-release.txt"),
        "getprop ro.product.cpu.abi": fx("getprop-abi.txt"),
        "pm list packages -u": fx("pm-list-u.txt"),
        "pm list packages -d": fx("pm-list-d.txt"),
        "pm list packages": fx("pm-list.txt"),
        "dumpsys package com.liskovsoft.smarttubetv.beta": fx("dumpsys-package-smarttube.txt"),
        "dumpsys package com.gone": "Unable to find package: com.gone\n",
        "settings get global a": "null\n",
        "settings get secure b": "42\n",
        "ime list -a -s": fx("ime-list.txt"),
        "settings get secure default_input_method": "com.google.android.tv.inputmethod/.Ime\n",
        HOME_CMD: fx("resolve-home.txt"),
    }
    return a


def test_read_state(cfg):
    a = fake()
    s = read_state(a, "h:5555", cfg, cfg.profiles["p"])
    assert (s.model, s.firmware, s.android, s.abi) == (
        "SHIELD_ANDROID_TV",
        "SHIELD Android TV 9 (synthetic)",
        "9",
        "arm64-v8a",
    )
    assert "org.mozilla.tv.firefox" in s.known
    assert "org.mozilla.tv.firefox" not in s.installed
    assert s.disabled == frozenset({"com.nvidia.ota"})
    assert s.versions == {"tube": "30.12", "gone": None}
    assert s.settings == {("global", "a"): None, ("secure", "b"): "42"}
    assert s.imes[0].startswith("org.liskovsoft")
    assert s.default_ime == "com.google.android.tv.inputmethod/.Ime"
    assert s.home == "com.spocky.projengmenu/.ui.home.MainActivity"
    cmds = [c[2] for c in a.calls if c[0] == "shell"]
    # com.gone is not installed: no version, so no dumpsys
    assert [c for c in cmds if c.startswith("dumpsys")] == ["dumpsys package com.liskovsoft.smarttubetv.beta"]
    assert [c for c in cmds if c.startswith("settings get") and "default_input" not in c] == [
        "settings get global a",
        "settings get secure b",
    ]


def test_null_default_ime(cfg):
    a = fake()
    a.replies["settings get secure default_input_method"] = "null\n"
    assert read_state(a, "s", cfg, cfg.profiles["p"]).default_ime is None


def test_command_failure_raises(cfg):
    a = fake()
    a.replies["pm list packages -d"] = Result(False, "", "boom", 1)
    with pytest.raises(StateError, match="pm list packages -d"):
        read_state(a, "s", cfg, cfg.profiles["p"])


def test_setting_key_is_passed_as_one_quoted_argument(cfg):
    from sword.config import Setting

    bad = Setting.model_construct(ns="global", key="a;reboot", value="1")
    profile = cfg.profiles["p"].model_copy(update={"settings": [bad]})
    a = fake()
    read_state(a, "s", cfg, profile)
    cmds = [c[2] for c in a.calls if c[0] == "shell"]
    assert "settings get global 'a;reboot'" in cmds
    assert "settings get global a;reboot" not in cmds


@pytest.mark.parametrize(
    ("component", "short"),
    [
        ("com.a/com.a.Main", "com.a/.Main"),
        ("com.a/com.a.ui.Main", "com.a/.ui.Main"),
        ("com.a/.Main", "com.a/.Main"),
        ("com.a/com.b.Main", "com.a/com.b.Main"),
        ("com.a/com.ab.Main", "com.a/com.ab.Main"),
        (None, None),
    ],
)
def test_short_component(component, short):
    from sword.state import short_component

    assert short_component(component) == short


@pytest.mark.parametrize(
    "text",
    [
        "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=false\nandroid/com.android.internal.app.ResolverActivity\n",
        "No activity found\n",
        "",
    ],
)
def test_parse_home_no_single_launcher(text):
    assert parse_home(text) is None


def test_version_is_none_for_package_removed_for_the_user(cfg):
    a = fake()
    pkg = "com.liskovsoft.smarttubetv.beta"
    a.replies["pm list packages"] = "".join(
        ln + "\n" for ln in fx("pm-list.txt").splitlines() if ln.strip() != f"package:{pkg}"
    )
    s = read_state(a, "s", cfg, cfg.profiles["p"])
    assert pkg not in s.installed
    assert s.versions["tube"] is None  # dumpsys still prints the versionName of the system image copy


DUMPSYS_PERMS = """Packages:
  Package [com.perm.app] (1a2b3c):
    versionName=1.2.3
    requested permissions:
      android.permission.INTERNET
      android.permission.WRITE_EXTERNAL_STORAGE
      android.permission.RECORD_AUDIO
    install permissions:
      android.permission.INTERNET: granted=true
    runtime permissions:
      android.permission.WRITE_EXTERNAL_STORAGE: granted=true, flags=[ USER_SET ]
      android.permission.RECORD_AUDIO: granted=false, flags=[ USER_SET ]
"""


def test_parse_granted_permissions():
    assert parse_granted_permissions(DUMPSYS_PERMS) == frozenset(
        {"android.permission.INTERNET", "android.permission.WRITE_EXTERNAL_STORAGE"}
    )
    assert parse_granted_permissions("Unable to find package: x\n") == frozenset()


def test_read_state_granted_permissions_for_configured_apps():
    cfg = Config.model_validate(
        {
            "apps": {
                "perm": {
                    "name": "P",
                    "package": "com.perm.app",
                    "source": {"playstore": True},
                    "permissions": ["android.permission.WRITE_EXTERNAL_STORAGE", "android.permission.RECORD_AUDIO"],
                },
                "plain": {"name": "N", "package": "com.plain", "source": {"playstore": True}},
            },
            "profiles": {"p": {"apps": ["perm", "plain"]}},
            "devices": [{"name": "D", "host": "h", "profile": "p"}],
        }
    )
    a = fake()
    a.replies["pm list packages"] = "package:com.perm.app\npackage:com.plain\n"
    a.replies["pm list packages -u"] = "package:com.perm.app\npackage:com.plain\n"
    a.replies["dumpsys package com.perm.app"] = DUMPSYS_PERMS
    a.replies["dumpsys package com.plain"] = "versionName=1.0\n"
    s = read_state(a, "h:5555", cfg, cfg.profiles["p"])
    assert s.versions == {"perm": "1.2.3", "plain": "1.0"}
    # only apps with configured permissions are tracked; plain apps stay out of the map
    assert s.granted == {
        "perm": frozenset({"android.permission.INTERNET", "android.permission.WRITE_EXTERNAL_STORAGE"})
    }


def test_read_state_granted_empty_when_not_installed():
    cfg = Config.model_validate(
        {
            "apps": {
                "perm": {
                    "name": "P",
                    "package": "com.perm.app",
                    "source": {"playstore": True},
                    "permissions": ["android.permission.WRITE_EXTERNAL_STORAGE"],
                }
            },
            "profiles": {"p": {"apps": ["perm"]}},
            "devices": [{"name": "D", "host": "h", "profile": "p"}],
        }
    )
    a = fake()
    a.replies["pm list packages"] = ""
    a.replies["pm list packages -u"] = ""
    s = read_state(a, "h:5555", cfg, cfg.profiles["p"])
    assert s.granted == {"perm": frozenset()}


def test_parse_version_code() -> None:
    assert parse_version_code(fx("dumpsys-package-smarttube.txt")) == 1234
    assert parse_version_code("versionName=1.0\n") is None
    assert parse_version_code("    versionCode=abc minSdk=21\n") is None
