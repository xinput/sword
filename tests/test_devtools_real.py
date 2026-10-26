"""Parsers against output captured from the real Shields (2017 `darcy` = Deck, 2019 `mdarcy` = Terrace)."""

from pathlib import Path

import pytest

from sword.devtools import dashboard as db
from sword.devtools import files as f
from sword.devtools import packages as pk

REAL = Path(__file__).parent / "fixtures" / "devtools" / "real"
MODELS = ["darcy", "mdarcy"]


def read(model: str, name: str) -> str:
    return (REAL / model / f"{name}.txt").read_text()


@pytest.mark.parametrize("model", MODELS)
def test_foreground_android9_resumed_activity(model):
    fg = db.parse_foreground(read(model, "activity"))
    assert fg is not None and (fg.package, fg.activity) == ("com.edde746.plezy", ".MainActivity")


@pytest.mark.parametrize(("model", "cpu", "gpu"), [("darcy", 45.0, 44.5), ("mdarcy", 57.0, 55.0)])
def test_thermal_from_hardware_properties(model, cpu, gpu):
    zones = db.parse_thermal(read(model, "hardware_properties"))
    assert [(z.zone_type, round(z.celsius, 1)) for z in zones] == [("CPU", cpu), ("GPU", gpu)]


@pytest.mark.parametrize("model", MODELS)
def test_uptime_without_loadavg(model):
    assert db.parse_uptime(read(model, "uptime")) > 0


def test_dashboard_has_no_load_and_no_sysfs_thermal():
    assert "loadavg" not in " ".join(db.SECTIONS.values())
    assert "/sys/class/thermal" not in db.SECTIONS["thermal"]
    assert db.SECTIONS["thermal"] == "dumpsys hardware_properties"


@pytest.mark.parametrize("name", ["activity", "wifi", "power"])
def test_large_dumpsys_sections_are_filtered_on_the_device(name):
    assert "| grep -m1 " in db.SECTIONS[name]


@pytest.mark.parametrize(
    ("model", "mounts"),
    [("darcy", ["/data", "/storage/emulated"]), ("mdarcy", ["/data", "/storage/emulated"])],
)
def test_df(model, mounts):
    assert [m.mount for m in db.parse_df(read(model, "df"))] == mounts


@pytest.mark.parametrize(
    ("model", "net"), [("darcy", ("wlan0", "192.0.2.58")), ("mdarcy", ("eth0", "192.0.2.149"))]
)
def test_ip(model, net):
    assert [(n.iface, n.ipv4) for n in db.parse_ip(read(model, "ip"))] == [net]


def test_wifi_endor_and_ethernet_tatooine():
    w = db.parse_wifi(read("darcy", "wifi"))
    assert w is not None and (w.ssid, w.rssi) == ("Home Network 5G", -62)
    assert db.parse_wifi(read("mdarcy", "wifi")) is None


@pytest.mark.parametrize("model", MODELS)
def test_meminfo_and_power(model):
    total, available = db.parse_meminfo(read(model, "meminfo"))
    assert total > available > 0
    assert db.parse_power(read(model, "power")) == "Asleep"


@pytest.mark.parametrize(("model", "count", "disabled"), [("darcy", 161, 31), ("mdarcy", 147, 32)])
def test_package_lists(model, count, disabled):
    rows = pk.parse_package_lists(
        read(model, "pkg-full"), read(model, "pkg-disabled"), read(model, "pkg-system"), read(model, "pkg-installed")
    )
    assert len(rows) == count and sum(r.disabled for r in rows) == disabled
    assert all(r.uid is not None for r in rows)


@pytest.mark.parametrize("model", MODELS)
def test_home_ime_and_size(model):
    assert pk.parse_home(read(model, "pkg-home")) == "com.spocky.projengmenu/.ui.home.MainActivity"
    assert pk.parse_setting(read(model, "pkg-ime")).startswith("org.liskovsoft.androidtv.rukeyboard/")
    assert pk.parse_size(read(model, "pkg-apk-size")) == 28317663


@pytest.mark.parametrize(("model", "first"), [("darcy", "Alarms"), ("mdarcy", ".HhTjqSRo6dybqDAV2ImUSREmnZU=")])
def test_ls_sdcard(model, first):
    entries = f.parse_ls(read(model, "ls_sdcard"))
    assert entries[0].name == first and all(e.kind == "dir" for e in entries)


def test_real_root_from_realpath():
    # realpath /sdcard on both Shields; toybox `readlink -f` prints nothing there
    assert f._real_root("/storage/emulated/0\n") == "/storage/emulated/0"
