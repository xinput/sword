import re
import time
from pathlib import Path
from urllib.parse import quote, unquote

import pytest
import yaml
from sqlalchemy import select

from sword.adb import FakeAdb
from sword.db import LogRow
from sword.devtools import packages as p

FIX = Path(__file__).parent / "fixtures" / "devtools"
EXAMPLE = Path(__file__).parent.parent / "examples" / "config.shield.yaml"
VENDING_DIR = "/data/app/com.android.vending-Xk2pQ9vL0mR4tY7wE1zA3g=="
LEANBACK = "monkey -p org.smarttube.stable -c android.intent.category.LEANBACK_LAUNCHER 1"
LAUNCHER = "monkey -p org.smarttube.stable -c android.intent.category.LAUNCHER 1"
HOSTILE = ["; rm -rf /", "$(id)", "`id`", "a.b;id", "a.b\n", "a.b c", "'a.b'", "../../data", "ä.b", "nodot", "a.b\x00"]


def lists() -> dict[str, str]:
    parts = re.split(r"@@SWORDfixture@@(\w+)@@\n", (FIX / "pm_list.txt").read_text())
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def dumpsys() -> str:
    return (FIX / "dumpsys_package.txt").read_text()


def rows() -> dict[str, p.PackageRow]:
    s = lists()
    return {r.package: r for r in p.parse_package_lists(s["full"], s["disabled"], s["system"], s["installed"])}


class DeviceAdb(FakeAdb):
    """Answers every sectioned script from the fixtures, using the call's own marker; other commands go to FakeAdb."""

    def __init__(self, **override: str):
        super().__init__()
        self.sections = {**lists(), "dumpsys": dumpsys(), "size": "41234567\n1048576\n", **override}

    def shell(self, serial, *args, timeout=None):
        m = re.search(r"echo (@@SWORD\w+?@@)\w+@@", args[0]) if args else None
        if m is None:
            return super().shell(serial, *args, timeout=timeout)
        self.calls.append(("shell", serial, " ".join(args)))
        mark = m.group(1)
        names = re.findall(re.escape(mark) + r"(\w+)@@", args[0])
        return self._ok("".join(f"{mark}{n}@@\n{self.sections.get(n, '')}" for n in names))


def shells(adb) -> list[str]:
    return [c[2] for c in adb.calls if c[0] == "shell"]


def setup(make_client, config_text=None, **override):
    client = make_client(config_text)
    sw = client.app.state.sword
    sw.manager.adb = adb = DeviceAdb(**override)
    return client, adb, sw.config.devices[0].name


def flash(r) -> str:
    return unquote(r.cookies.get("flash", ""))


def audits(client) -> list[str]:
    with client.app.state.sword.sessions() as s:
        msgs = s.scalars(select(LogRow.message).order_by(LogRow.id)).all()
    return [m for m in msgs if m.startswith("audit ")]


# -- parsers ---------------------------------------------------------------------


def test_parse_package_lists_status_flags_and_uid():
    r = rows()
    assert list(r) == sorted(r)
    v = r["com.android.vending"]
    assert (v.path, v.uid, v.system, v.disabled, v.removed) == (
        "/system/priv-app/Phonesky/Phonesky.apk",
        10023,
        True,
        False,
        False,
    )
    assert (r["com.nvidia.ota"].system, r["com.nvidia.ota"].disabled) == (True, True)
    side = r["com.example.sideload"]
    assert (side.system, side.disabled, side.removed, side.uid) == (False, False, False, 10090)
    assert r["android"].uid == 1000
    assert all(x.app_name is None and x.role is None for x in r.values())


def test_parse_package_lists_path_with_equals_signs():
    assert rows()["com.spocky.projengmenu"].path == (
        "/data/app/com.spocky.projengmenu-Xk2pQ9vL0mR4tY7wE1zA3g==/base.apk"
    )


def test_removed_package_from_list_difference():
    r = rows()
    netflix = r["com.netflix.ninja"]
    assert netflix.removed and not netflix.disabled
    # `-s` lists installed packages only: a removed system package is recognized by its path
    assert netflix.system
    assert [x.package for x in r.values() if x.removed] == ["com.netflix.ninja"]


def test_parse_package_lists_skips_noise():
    assert p.parse_package_lists("garbage\npackage:\n", "", "", "") == []
    assert p.parse_package_lists("package:/x/base.apk=a.b\n", "", "", "package:a.b\n")[0].uid is None


def test_parse_dumpsys_package():
    info = p.parse_dumpsys_package(dumpsys(), "com.android.vending")
    assert info.package == "com.android.vending"
    # the first block (the update), not the one under "Hidden system packages"
    assert info.version_name == "22.0.18-21 [0] [PR] 375210537"
    assert info.version_code == 82201810
    assert info.first_install == "2009-01-01 01:00:00"
    assert info.last_update == "2026-09-30 03:12:46"
    assert info.code_path == VENDING_DIR
    assert info.data_dir == "/data/user/0/com.android.vending"
    assert info.enabled == "default"
    assert info.requested_permissions == [
        "android.permission.INTERNET",
        "android.permission.ACCESS_NETWORK_STATE",
        "android.permission.INSTALL_PACKAGES",
        "android.permission.READ_EXTERNAL_STORAGE",
        "android.permission.ACCESS_FINE_LOCATION",
    ]
    assert info.granted_permissions == [
        "android.permission.INTERNET",
        "android.permission.ACCESS_NETWORK_STATE",
        "android.permission.INSTALL_PACKAGES",
        "android.permission.READ_EXTERNAL_STORAGE",
    ]
    assert info.apk_size is None


def test_parse_dumpsys_launcher_activities():
    info = p.parse_dumpsys_package(dumpsys(), "com.android.vending")
    # the receiver with a LAUNCHER category and the non-launcher filters are left out
    assert info.launcher_activities == [
        ("com.android.vending/com.google.android.finsky.tvmainactivity.TvMainActivity", "LEANBACK_LAUNCHER"),
        ("com.android.vending/com.google.android.finsky.activities.MainActivity", "LAUNCHER"),
    ]


@pytest.mark.parametrize(
    "line,state",
    [
        ("installed=true enabled=3", "disabled by user"),
        ("installed=true enabled=1", "enabled"),
        ("installed=true enabled=2", "disabled"),
        ("installed=false enabled=0", "not installed for user 0"),
    ],
)
def test_parse_dumpsys_enabled_states(line, state):
    text = dumpsys().replace(
        "installed=true hidden=false suspended=false stopped=false notLaunched=false enabled=0", line, 1
    )
    assert p.parse_dumpsys_package(text, "com.android.vending").enabled == state


def test_parse_dumpsys_unknown_package():
    assert p.parse_dumpsys_package(dumpsys(), "com.other.pkg") is None
    assert p.parse_dumpsys_package("Unable to find package: a.b\n", "a.b") is None


def test_parse_size_and_command():
    assert p.parse_size("41234567\n1048576\n") == 42283143
    assert p.parse_size("stat: '/x/*.apk': No such file or directory\n") is None
    assert p.size_command("/data/app/a.b-1==") == "stat -c %s /data/app/a.b-1==/*.apk"
    assert p.size_command("/system/app/Foo.apk") == "stat -c %s /system/app/Foo.apk"
    assert p.size_command("/data/app/it's here") == "stat -c %s '/data/app/it'\"'\"'s here'/*.apk"


# -- list -------------------------------------------------------------------------


def test_packages_page_renders_without_device(make_client):
    client, adb, name = setup(make_client)
    r = client.get(f"/devices/{name}/packages?q=smart&status=user")
    assert r.status_code == 200
    assert f'hx-get="/devices/{name}/packages/live?q=smart&amp;status=user"' in r.text
    assert 'aria-current="page"' in r.text and ">Packages<" in r.text
    assert 'value="smart"' in r.text
    assert adb.calls == []


def test_packages_live_rows_and_roles(make_client):
    client, adb, name = setup(make_client)
    r = client.get(f"/devices/{name}/packages/live")
    assert r.status_code == 200 and "<html" not in r.text
    roles = dict(re.findall(r'data-package="([\w.]+)" data-role="(\w+)"', r.text))
    assert roles == {
        "android": "protected",
        "com.android.providers.tv": "protected",
        "com.android.vending": "protected",
        "com.example.sideload": "keep",
        "com.google.android.apps.mediashell": "protected",
        "com.google.android.tvlauncher": "keep",
        "com.google.android.tvrecommendations": "disable",
        "com.netflix.ninja": "uninstall",
        "com.nvidia.ota": "disable",
        "com.spocky.projengmenu": "launcher",
        "org.liskovsoft.androidtv.rukeyboard": "keyboard",
        "org.smarttube.stable": "app",
    }
    assert "SmartTube" in r.text and "10087" in r.text
    assert f'href="/devices/{name}/packages/org.smarttube.stable"' in r.text
    assert len(shells(adb)) == 1
    for cmd in ("pm list packages -f -U -u", "pm list packages -d", "pm list packages -s", "; pm list packages;"):
        assert cmd in shells(adb)[0]


def test_live_home_and_ime_are_protected(make_client):
    # neither is a profile role here: protected only through the live read
    data = yaml.safe_load(EXAMPLE.read_text())
    data["profiles"]["shield"].pop("keyboard")
    data["profiles"]["shield"].pop("launcher")
    client, _adb, name = setup(make_client, yaml.safe_dump(data))
    r = client.get(f"/devices/{name}/packages/live")
    roles = dict(re.findall(r'data-package="([\w.]+)" data-role="(\w+)"', r.text))
    assert roles["com.spocky.projengmenu"] == "protected"
    assert roles["org.liskovsoft.androidtv.rukeyboard"] == "protected"


@pytest.mark.parametrize(
    "query,expected",
    [
        ("q=smart", ["org.smarttube.stable"]),
        ("q=SMARTTUBE", ["org.smarttube.stable"]),  # app name, any case
        ("status=disabled", ["com.google.android.tvrecommendations", "com.nvidia.ota"]),
        ("status=removed", ["com.netflix.ninja"]),
        ("status=system&status=removed", ["com.netflix.ninja"]),
        ("status=user&status=disabled", []),
        ("status=disabled&status=removed&q=ninja", ["com.netflix.ninja"]),
        ("status=user&q=org.", ["org.liskovsoft.androidtv.rukeyboard", "org.smarttube.stable"]),
    ],
)
def test_list_filters(make_client, query, expected):
    client, _adb, name = setup(make_client)
    r = client.get(f"/devices/{name}/packages/live?{query}")
    assert r.status_code == 200
    assert re.findall(r'data-package="([\w.]+)"', r.text) == expected
    assert f"{len(expected)} of 12 packages" in r.text


def test_list_filter_unknown_status_400(make_client):
    client, adb, name = setup(make_client)
    assert client.get(f"/devices/{name}/packages/live?status=evil").status_code == 400
    assert client.get(f"/devices/{name}/packages?status=evil").status_code == 400
    assert adb.calls == []


def test_list_offline_banner(make_client):
    client, adb, name = setup(make_client)
    adb.states = ["offline"]
    r = client.get(f"/devices/{name}/packages/live")
    assert r.status_code == 200
    assert "banner" in r.text and "offline" in r.text


def test_packages_unknown_device_404(make_client):
    client, _adb, _name = setup(make_client)
    for url in ("/devices/nope/packages", "/devices/nope/packages/live", "/devices/nope/packages/a.b"):
        assert client.get(url).status_code == 404
    for action in ("profile", "launch", "force-stop"):
        assert client.post(f"/devices/nope/packages/a.b/{action}", data={"choice": "keep"}).status_code == 404


# -- details ------------------------------------------------------------------------


def test_details_page(make_client):
    client, adb, name = setup(make_client)
    r = client.get(f"/devices/{name}/packages/com.android.vending")
    assert r.status_code == 200
    for text in ("22.0.18-21", "82201810", "2026-09-30 03:12:46", VENDING_DIR, "/data/user/0/com.android.vending"):
        assert text in r.text, text
    assert "TvMainActivity" in r.text and "LEANBACK_LAUNCHER" in r.text
    assert "android.permission.INSTALL_PACKAGES" in r.text
    assert "40 MiB" in r.text  # base.apk and split, summed
    assert "protected package" in r.text  # profile choices locked
    assert shells(adb)[0].count("dumpsys package com.android.vending") == 1
    assert f"stat -c %s {VENDING_DIR}/*.apk" in shells(adb)[1]
    assert len(shells(adb)) == 2


def test_details_not_on_device_404(make_client):
    client, _adb, name = setup(make_client)
    assert client.get(f"/devices/{name}/packages/com.other.pkg").status_code == 404


def test_details_offline_banner(make_client):
    client, adb, name = setup(make_client)
    adb.states = ["offline"]
    r = client.get(f"/devices/{name}/packages/com.android.vending")
    assert r.status_code == 200 and "banner" in r.text and "offline" in r.text


@pytest.mark.parametrize("bad", HOSTILE)
def test_details_404_for_invalid_package(make_client, bad):
    client, adb, name = setup(make_client)
    url = f"/devices/{name}/packages/{quote(bad, safe='')}"
    # a trailing `/` first redirects to the path without it
    assert client.get(url, follow_redirects=True).status_code == 404
    for action in ("profile", "launch", "force-stop"):
        r = client.post(f"{url}/{action}", data={"choice": "disable"}, follow_redirects=True)
        assert r.status_code == 404
    assert adb.calls == []


# -- profile choices -------------------------------------------------------------------


def test_profile_choice_on_base_and_child_profile(make_client):
    client, adb, name = setup(make_client)
    url = f"/devices/{name}/packages/com.example.sideload/profile"
    prof = lambda: client.app.state.sword.config.profiles["shield"]
    r = client.post(url, data={"choice": "disable"})
    assert r.status_code == 303 and r.headers["location"] == f"/devices/{name}/packages/com.example.sideload"
    assert prof().disable[-1] == "com.example.sideload" and "com.example.sideload" not in prof().uninstall
    client.post(url, data={"choice": "uninstall"})
    assert "com.example.sideload" not in prof().disable and prof().uninstall[-1] == "com.example.sideload"
    client.post(url, data={"choice": "keep"})
    assert "com.example.sideload" not in prof().disable + prof().uninstall
    assert adb.calls == []  # profile actions never touch the device

    data = yaml.safe_load(EXAMPLE.read_text())
    data["profiles"]["kid"] = {"extends": "shield"}
    data["devices"][0]["profile"] = "kid"
    client, adb, name = setup(make_client, yaml.safe_dump(data))
    base = list(client.app.state.sword.config.profiles["shield"].disable)
    client.post(f"/devices/{name}/packages/com.example.sideload/profile", data={"choice": "disable"})
    client.post(f"/devices/{name}/packages/com.nvidia.ota/profile", data={"choice": "keep"})
    saved = yaml.safe_load(client.app.state.sword.settings.config_path.read_text())["profiles"]
    assert saved["kid"]["disable"] == {"add": ["com.example.sideload"], "remove": ["com.nvidia.ota"]}
    assert saved["shield"]["disable"] == base
    assert adb.calls == []


def test_profile_choice_protected_400(make_client):
    client, _adb, name = setup(make_client)
    before = client.app.state.sword.settings.config_path.read_text()
    for pkg, reason in (
        ("com.android.providers.tv", "protected package"),
        ("com.google.android.apps.mediashell", "protected package"),
        ("org.liskovsoft.androidtv.rukeyboard", "keyboard of profile shield"),
        ("com.spocky.projengmenu", "launcher of profile shield"),
    ):
        for choice in ("disable", "uninstall"):
            r = client.post(f"/devices/{name}/packages/{pkg}/profile", data={"choice": choice})
            assert r.status_code == 400 and reason in r.json()["detail"], (pkg, choice)
    assert client.post(f"/devices/{name}/packages/a.b/profile", data={"choice": "evil"}).status_code == 400
    assert client.app.state.sword.settings.config_path.read_text() == before
    # keep is always allowed
    assert (
        client.post(f"/devices/{name}/packages/com.android.providers.tv/profile", data={"choice": "keep"}).status_code
        == 303
    )


# -- device actions -------------------------------------------------------------------


def test_launch_leanback_then_launcher_fallback(make_client):
    client, adb, name = setup(make_client)
    r = client.post(f"/devices/{name}/packages/org.smarttube.stable/launch")
    assert r.status_code == 303
    assert [c for c in shells(adb) if c.startswith("monkey")] == [LEANBACK]

    client, adb, name = setup(make_client)
    adb.replies[LEANBACK] = "  bash arg: -p\n** No activities found to run, monkey aborted.\n"
    r = client.post(f"/devices/{name}/packages/org.smarttube.stable/launch")
    assert r.status_code == 303
    assert [c for c in shells(adb) if c.startswith("monkey")] == [LEANBACK, LAUNCHER]
    assert audits(client) == ["audit launch org.smarttube.stable: ok"] * 2  # both clients share the database


def test_launch_without_activity_audited_as_error(make_client):
    client, adb, name = setup(make_client)
    adb.replies["monkey -p"] = "** No activities found to run, monkey aborted.\n"
    r = client.post(f"/devices/{name}/packages/org.smarttube.stable/launch")
    assert r.status_code == 303 and "launch failed" in flash(r)
    assert audits(client) == ["audit launch org.smarttube.stable: no launchable activity"]


def test_force_stop_refuses_home_ime_protected(make_client):
    client, adb, name = setup(make_client)
    r = client.post(f"/devices/{name}/packages/com.example.sideload/force-stop")
    assert r.status_code == 303
    assert "am force-stop com.example.sideload" in shells(adb)
    live = [c for c in shells(adb) if "default_input_method" in c]
    assert len(live) == 1 and "resolve-activity --brief -c android.intent.category.HOME" in live[0]

    # projectivy is the live HOME, leankey the live IME (fixture), providers.tv is protected
    for pkg, reason in (
        ("com.spocky.projengmenu", "current keyboard or launcher"),
        ("org.liskovsoft.androidtv.rukeyboard", "current keyboard or launcher"),
        ("com.android.providers.tv", "protected package"),
    ):
        client, adb, name = setup(make_client)
        r = client.post(f"/devices/{name}/packages/{pkg}/force-stop")
        assert r.status_code == 400 and reason in r.json()["detail"], pkg
        assert not any(c.startswith("am force-stop") for c in shells(adb))


def test_force_stop_refused_when_live_keyboard_and_launcher_unreadable(make_client):
    # no default HOME (the resolver of package `android`) and no IME: the live check has nothing to protect with
    resolver = "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=false\nandroid/com.android.internal.app.ResolverActivity\n"
    for ime in ("", "null\n"):
        client, adb, name = setup(make_client, ime=ime, home=resolver)
        r = client.post(f"/devices/{name}/packages/com.example.sideload/force-stop")
        assert r.status_code == 400
        assert "current keyboard and launcher cannot be read" in r.json()["detail"]
        assert not any(c.startswith("am force-stop") for c in shells(adb))
        assert audits(client) == []
    # one of the two readable is enough
    client, adb, name = setup(make_client, home=resolver)
    assert client.post(f"/devices/{name}/packages/com.example.sideload/force-stop").status_code == 303
    assert "am force-stop com.example.sideload" in shells(adb)


def test_writes_409_when_run_active_and_do_not_block(make_client):
    client, adb, name = setup(make_client)
    with client.app.state.sword.manager.device_lock(name) as held:
        assert held
        for action in ("launch", "force-stop"):
            start = time.monotonic()
            r = client.post(f"/devices/{name}/packages/com.example.sideload/{action}")
            assert time.monotonic() - start < 2
            assert r.status_code == 409 and r.json()["detail"] == f"a run is active on {name}"
    assert adb.calls == []
    assert audits(client) == []


def test_writes_audited(make_client):
    client, adb, name = setup(make_client)
    client.post(f"/devices/{name}/packages/org.smarttube.stable/launch")
    client.post(f"/devices/{name}/packages/com.example.sideload/force-stop")
    adb.fail_on.add("am force-stop org.smarttube.stable")
    r = client.post(f"/devices/{name}/packages/org.smarttube.stable/force-stop")
    assert r.status_code == 303 and "force-stop failed" in flash(r)
    assert audits(client) == [
        "audit launch org.smarttube.stable: ok",
        "audit force-stop com.example.sideload: ok",
        "audit force-stop org.smarttube.stable: failed",
    ]


def test_offline_503_on_write(make_client):
    client, adb, name = setup(make_client)
    adb.states = ["offline"]
    for action in ("launch", "force-stop"):
        r = client.post(f"/devices/{name}/packages/com.example.sideload/{action}")
        assert r.status_code == 503 and "offline" in r.json()["detail"]
    assert not any(c.startswith(("monkey", "am ")) for c in shells(adb))
    assert audits(client) == [
        "audit launch com.example.sideload: offline",
        "audit force-stop com.example.sideload: offline",
    ]
