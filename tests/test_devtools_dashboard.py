import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sword.adb import FakeAdb, Result
from sword.config import Config
from sword.db import Snapshot
from sword.devtools import dashboard as d

FIX = Path(__file__).parent / "fixtures" / "devtools"
MODELS = ["darcy", "mdarcy"]


def sections(model: str) -> dict[str, str]:
    parts = re.split(r"@@SWORDfixture@@(\w+)@@\n", (FIX / model / "dashboard.txt").read_text())
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def raw(model: str) -> str:
    return (FIX / model / "dashboard.txt").read_text()


class DeviceAdb(FakeAdb):
    """Answers the sectioned dashboard script with a fixture, using the call's own marker."""

    def __init__(self, model: str | None):
        super().__init__()
        self.model = model
        self.timeouts: list = []

    def shell(self, serial, *args, timeout=None):
        self.calls.append(("shell", serial, " ".join(args)))
        self.timeouts.append(timeout)
        mark = re.search(r"echo (@@SWORD\w+?@@)\w+@@", args[0]).group(1)
        return self._ok(raw(self.model).replace("@@SWORDfixture@@", mark))


def test_sections_match_fixture_names():
    for m in MODELS:
        assert list(sections(m)) == list(d.SECTIONS)


def test_thermal_loop_command_verbatim():
    assert d.SECTIONS["thermal"] == "for z in /sys/class/thermal/thermal_zone*; do cat $z/type $z/temp; done"


def test_parse_df():
    assert d.parse_df(sections("darcy")["df"]) == [
        d.Mount("/data", 4521300, 7356568, 11890252),
        d.Mount("/storage/emulated", 4521300, 7356568, 11890252),
    ]
    assert d.parse_df(sections("mdarcy")["df"]) == [
        d.Mount("/data", 2310644, 3510740, 5821384),
        d.Mount("/storage/emulated", 2310644, 3510740, 5821384),
    ]


def test_parse_df_joins_wrapped_filesystem_line():
    text = "Filesystem 1K-blocks Used Available Use% Mounted on\n/dev/block/platform/soc/very-long-name\n  100 40 60 40% /data\n"
    assert d.parse_df(text) == [d.Mount("/data", 40, 60, 100)]


def test_thermal_skips_negative_and_unreadable():
    assert d.parse_thermal(sections("darcy")["thermal"]) == [
        d.Thermal("CPU-therm", 52.0),
        d.Thermal("GPU-therm", 49.5),
        d.Thermal("Tdiode_tegra", 47.25),
        d.Thermal("PLL-therm", 50.0),
    ]  # AO-therm is negative, Tboard_tegra's read failed
    assert d.parse_thermal(sections("mdarcy")["thermal"]) == [
        d.Thermal("CPU-therm", 44.5),
        d.Thermal("GPU-therm", 43.0),
    ]


def test_thermal_missing_temp_line_does_not_shift_pairs():
    assert d.parse_thermal("A\nB\n40000\n") == [d.Thermal("B", 40.0)]


def test_parse_foreground():
    fg = d.parse_foreground(sections("darcy")["activity"])
    assert (fg.package, fg.activity, fg.app_name) == (
        "com.teamsmart.videomanager.tv",
        "com.liskovsoft.smartyoutubetv2.tv.ui.main.SplashActivity",
        None,
    )
    fg = d.parse_foreground(sections("mdarcy")["activity"])
    assert (fg.package, fg.activity) == ("com.google.android.tvlauncher", ".home.HomeActivity")


def test_parse_foreground_top_resumed():
    fg = d.parse_foreground("  topResumedActivity=ActivityRecord{1 u0 a.b/.C t1}")
    assert (fg.package, fg.activity) == ("a.b", ".C")


def test_foreground_maps_configured_app_name(make_client):
    cfg: Config = make_client().app.state.sword.config
    app = next(iter(cfg.apps.values()))
    text = f"mResumedActivity: ActivityRecord{{1 u0 {app.package}/.Main t1}}"
    assert d.parse_foreground(text, cfg).app_name == app.name
    assert d.parse_foreground(text.replace(app.package, "x.y"), cfg).app_name is None


@pytest.mark.parametrize(
    "model,up,load", [("darcy", 284523.41, (0.52, 0.61, 0.58)), ("mdarcy", 93784.05, (1.08, 0.9, 0.77))]
)
def test_parse_uptime_and_load(model, up, load):
    assert d.parse_uptime(sections(model)["uptime"]) == up
    assert d.parse_loadavg(sections(model)["uptime"]) == load


def test_parse_meminfo():
    assert d.parse_meminfo(sections("darcy")["meminfo"]) == (3141208, 1523440)
    assert d.parse_meminfo(sections("mdarcy")["meminfo"]) == (1976760, 812400)


def test_parse_ip_hides_loopback_and_ipv6():
    assert d.parse_ip(sections("darcy")["ip"]) == [d.Net("eth0", "192.0.2.149")]
    assert d.parse_ip(sections("mdarcy")["ip"]) == [d.Net("wlan0", "192.0.2.58")]


def test_parse_wifi_connected():
    assert d.parse_wifi(sections("mdarcy")["wifi"]) == d.Wifi("HomeNet", -55)


def test_parse_wifi_unquoted_and_comma_ssid():
    line = sections("mdarcy")["wifi"]
    assert d.parse_wifi(line.replace('"HomeNet"', "HomeNet")) == d.Wifi("HomeNet", -55)
    assert d.parse_wifi(line.replace('"HomeNet"', '"Home, Net"')) == d.Wifi("Home, Net", -55)
    assert d.parse_wifi(line.replace('"HomeNet"', "Home, Net")) == d.Wifi("Home, Net", -55)


def test_wifi_hidden_on_ethernet():
    assert d.parse_wifi(sections("darcy")["wifi"]) is None


def test_parse_power():
    assert d.parse_power(sections("darcy")["power"]) == "Awake"
    assert d.parse_power(sections("mdarcy")["power"]) == "Asleep"


def test_unparseable_section_unavailable():
    assert d.parse_df("garbage") == []
    assert d.parse_thermal("") == []
    assert d.parse_foreground("nothing") is None
    assert d.parse_uptime("") is None and d.parse_loadavg("") is None
    assert d.parse_meminfo("x") == (None, None)
    assert d.parse_ip("") == [] and d.parse_wifi("") is None and d.parse_power("") is None


def test_formats():
    assert d.fmt_uptime(284523.41) == "3d 7h 2m"
    assert d.fmt_uptime(59) == "0d 0h 0m"
    assert d.fmt_celsius(52.0) == "52.0 °C"
    assert d.fmt_kb(3141208) == "3.0 GiB"
    assert d.fmt_kb(512 * 1024) == "512 MiB"


def _device(client) -> str:
    return client.app.state.sword.config.devices[0].name


def test_dashboard_page_renders(make_client):
    client = make_client()
    client.app.state.sword.manager.adb = adb = DeviceAdb("mdarcy")
    r = client.get(f"/devices/{_device(client)}/dashboard")
    assert r.status_code == 200
    assert 'hx-get="/devices/' in r.text and 'hx-trigger="load, every 10s"' in r.text
    assert 'aria-current="page"' in r.text
    assert adb.calls == []  # the page never waits for the device


def test_dashboard_live_partial_renders(make_client):
    client = make_client()
    client.app.state.sword.manager.adb = adb = DeviceAdb("mdarcy")
    r = client.get(f"/devices/{_device(client)}/dashboard/live")
    for text in ("HomeNet", "-55 dBm", "wlan0", "192.0.2.58", "Asleep", "1d 2h 3m", "CPU-therm", "44.5 °C", "/data"):
        assert text in r.text, text
    assert 'hx-trigger="every 10s"' in r.text
    assert "AO-therm" not in r.text
    assert len([c for c in adb.calls if c[0] == "shell"]) == 1
    assert adb.timeouts == [20]


def test_dashboard_unknown_device_404(make_client):
    assert make_client().get("/devices/nope/dashboard").status_code == 404
    assert make_client().get("/devices/nope/dashboard/live").status_code == 404


def test_dashboard_offline_banner(make_client):
    client = make_client()
    sw = client.app.state.sword
    adb = FakeAdb()
    adb.states = ["offline"]
    sw.manager.adb = adb
    name = _device(client)
    with sw.sessions() as s:
        s.add(Snapshot(device=name, taken_at=datetime.now(UTC) - timedelta(hours=2)))
        s.commit()
    live = client.get(f"/devices/{name}/dashboard/live")
    assert live.status_code == 200
    assert "banner" in live.text and "offline" in live.text
    assert "Latest snapshot" in live.text and "2h" in live.text
    assert 'hx-trigger="every 10s"' in live.text  # keeps polling


def test_dashboard_live_partial_one_shell_call(make_client):
    client = make_client()
    client.app.state.sword.manager.adb = adb = DeviceAdb("darcy")
    r = client.get(f"/devices/{_device(client)}/dashboard/live")
    assert r.status_code == 200
    assert "<html" not in r.text
    assert "192.0.2.149" in r.text and "Awake" in r.text and "Wi-Fi" not in r.text
    assert [c[0] for c in adb.calls].count("shell") == 1


def test_dashboard_unavailable_section(make_client):
    client = make_client()

    class Partial(DeviceAdb):
        def shell(self, serial, *args, timeout=None):
            r = super().shell(serial, *args)
            return Result(True, re.sub(r"(@@power@@\n).*", r"\1", r.stdout, flags=re.DOTALL), "", 0)

    client.app.state.sword.manager.adb = Partial("darcy")
    r = client.get(f"/devices/{_device(client)}/dashboard/live")
    assert "unavailable" in r.text and "CPU-therm" in r.text
