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


def test_thermal_reads_the_hal_service():
    # /sys/class/thermal is not readable for the adb shell user on the Shields
    assert d.SECTIONS["thermal"] == "dumpsys hardware_properties"


def test_parse_df():
    # darcy = Deck (SHIELD TV 2017), mdarcy = Terrace (SHIELD TV Pro 2019); captured from the real devices
    assert d.parse_df(sections("darcy")["df"]) == [
        d.Mount("/data", 6333612, 5175736, 11656804),
        d.Mount("/storage/emulated", 538608, 29000568, 29555560),
    ]
    assert d.parse_df(sections("mdarcy")["df"]) == [
        d.Mount("/data", 5672732, 6382812, 12203000),
        d.Mount("/storage/emulated", 460568, 14285648, 14762600),
    ]


def test_parse_df_joins_wrapped_filesystem_line():
    text = "Filesystem 1K-blocks Used Available Use% Mounted on\n/dev/block/platform/soc/very-long-name\n  100 40 60 40% /data\n"
    assert d.parse_df(text) == [d.Mount("/data", 40, 60, 100)]


def test_parse_thermal_hottest_reading_per_kind():
    assert d.parse_thermal(sections("darcy")["thermal"]) == [d.Thermal("CPU", 45.000004), d.Thermal("GPU", 44.500004)]
    assert d.parse_thermal(sections("mdarcy")["thermal"]) == [d.Thermal("CPU", 57.000004), d.Thermal("GPU", 55.000004)]


def test_parse_thermal_skips_empty_kinds_and_throttling_lines():
    text = "CPU temperatures: [40.0, 61.5]\nCPU throttling temperatures: [89.0]\nSkin temperatures: []\n"
    assert d.parse_thermal(text) == [d.Thermal("CPU", 61.5)]


def test_parse_foreground():
    for model in MODELS:
        fg = d.parse_foreground(sections(model)["activity"])
        assert (fg.package, fg.activity, fg.app_name) == ("com.edde746.plezy", ".MainActivity", None)


def test_parse_foreground_other_forms():
    for line in (
        "  topResumedActivity=ActivityRecord{1 u0 a.b/.C t1}",
        "    mResumedActivity: ActivityRecord{1 u0 a.b/.C t1}",
    ):
        fg = d.parse_foreground(line)
        assert (fg.package, fg.activity) == ("a.b", ".C")
    assert d.parse_foreground("    mLastResumedActivity: ActivityRecord{1 u0 a.b/.C t1}") is None


def test_foreground_maps_configured_app_name(make_client):
    cfg: Config = make_client().app.state.sword.config
    app = next(iter(cfg.apps.values()))
    text = f"  ResumedActivity: ActivityRecord{{1 u0 {app.package}/.Main t1}}"
    assert d.parse_foreground(text, cfg).app_name == app.name
    assert d.parse_foreground(text.replace(app.package, "x.y"), cfg).app_name is None


@pytest.mark.parametrize("model,up", [("darcy", 1765685.15), ("mdarcy", 507196.95)])
def test_parse_uptime(model, up):
    assert d.parse_uptime(sections(model)["uptime"]) == up


def test_parse_meminfo():
    assert d.parse_meminfo(sections("darcy")["meminfo"]) == (3020740, 1245336)
    assert d.parse_meminfo(sections("mdarcy")["meminfo"]) == (3020964, 1226772)


def test_parse_ip_hides_loopback_and_ipv6():
    assert d.parse_ip(sections("darcy")["ip"]) == [d.Net("wlan0", "192.0.2.58")]
    assert d.parse_ip(sections("mdarcy")["ip"]) == [d.Net("eth0", "192.0.2.149")]


def test_parse_wifi_connected():
    assert d.parse_wifi(sections("darcy")["wifi"]) == d.Wifi("Home Network 5G", -62)


def test_parse_wifi_quoted_and_comma_ssid():
    line = sections("darcy")["wifi"]
    assert d.parse_wifi(line.replace("Home Network 5G", '"Home Network"')) == d.Wifi("Home Network", -62)
    assert d.parse_wifi(line.replace("Home Network 5G", "Home, Network")) == d.Wifi("Home, Network", -62)
    assert d.parse_wifi(line.replace("Home Network 5G", '"Home, Network"')) == d.Wifi("Home, Network", -62)


def test_wifi_hidden_on_ethernet():
    assert d.parse_wifi(sections("mdarcy")["wifi"]) is None


def test_parse_power():
    for model in MODELS:
        assert d.parse_power(sections(model)["power"]) == "Asleep"
    assert d.parse_power("  mWakefulness=Awake") == "Awake"


def test_unparseable_section_unavailable():
    assert d.parse_df("garbage") == []
    assert d.parse_thermal("") == []
    assert d.parse_foreground("nothing") is None
    assert d.parse_uptime("") is None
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
    r = client.get(f"/devices/{_device(client)}/live")
    assert r.status_code == 200
    assert (
        'hx-get="/devices/' in r.text
        and "hx-trigger=\"load, every 10s [document.visibilityState === 'visible']\"" in r.text
    )
    assert 'aria-current="page"' in r.text
    assert adb.calls == []  # the page never waits for the device


def test_dashboard_live_partial_renders(make_client):
    client = make_client()
    client.app.state.sword.manager.adb = adb = DeviceAdb("mdarcy")
    r = client.get(f"/devices/{_device(client)}/dashboard/live")
    for text in ("eth0", "192.0.2.149", "Asleep", "5d 20h 53m", "CPU", "57.0 °C", "GPU", "55.0 °C", "/data"):
        assert text in r.text, text
    assert "hx-trigger=\"every 10s [document.visibilityState === 'visible']\"" in r.text
    assert "Load" not in r.text and "Wi-Fi" not in r.text
    assert len([c for c in adb.calls if c[0] == "shell"]) == 1
    assert adb.timeouts == [20]


def test_dashboard_unknown_device_404(make_client):
    assert make_client().get("/devices/nope/live").status_code == 404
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
    assert "hx-trigger=\"every 10s [document.visibilityState === 'visible']\"" in live.text  # keeps polling


def test_dashboard_live_partial_one_shell_call(make_client):
    client = make_client()
    client.app.state.sword.manager.adb = adb = DeviceAdb("darcy")
    r = client.get(f"/devices/{_device(client)}/dashboard/live")
    assert r.status_code == 200
    assert "<html" not in r.text
    assert "192.0.2.58" in r.text and "Home Network 5G" in r.text and "-62 dBm" in r.text
    assert [c[0] for c in adb.calls].count("shell") == 1


def test_dashboard_unavailable_section(make_client):
    client = make_client()

    class Partial(DeviceAdb):
        def shell(self, serial, *args, timeout=None):
            r = super().shell(serial, *args)
            return Result(True, re.sub(r"(@@power@@\n).*", r"\1", r.stdout, flags=re.DOTALL), "", 0)

    client.app.state.sword.manager.adb = Partial("darcy")
    r = client.get(f"/devices/{_device(client)}/dashboard/live")
    assert "unavailable" in r.text and "44.5 °C" in r.text


def test_live_tiles_partial(make_client):
    client = make_client()
    client.app.state.sword.manager.adb = DeviceAdb("mdarcy")
    t = client.get(f"/devices/{_device(client)}/live/tiles").text
    for text in ("CPU", "57.0 °C", "GPU", "55.0 °C", "Asleep", "Internal storage", "RAM"):
        assert text in t, text
    assert 'role="img" aria-label="' in t and "percent used" in t


def test_live_tiles_offline(make_client):
    client = make_client()
    adb = FakeAdb()
    adb.states = ["offline"]
    client.app.state.sword.manager.adb = adb
    assert "is offline" in client.get(f"/devices/{_device(client)}/live/tiles").text


def test_device_overview_loads_tiles_lazily(make_client):
    client = make_client()
    client.app.state.sword.manager.adb = adb = DeviceAdb("mdarcy")
    name = _device(client)
    t = client.get(f"/devices/{name}").text
    assert f'hx-get="/devices/{name}/live/tiles"' in t and 'hx-trigger="load, every 30s [' in t
    assert adb.calls == []  # the overview never waits for the device


def test_overview_card_live_partial(make_client):
    client = make_client()
    client.app.state.sword.manager.adb = DeviceAdb("mdarcy")
    t = client.get(f"/devices/{_device(client)}/card/live").text
    assert "57 / 55 °C" in t and "Ethernet" in t and "% used" in t
