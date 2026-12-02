"""README screenshots: a sword with two Shields that answer from captured real output, pages saved as PNG.

Runs only when SCREENSHOT_DIR is set (the Screenshots workflow): `SCREENSHOT_DIR=screenshots pytest -m screenshots`.
The devices answer from the anonymized captures in tests/fixtures/devtools/; the sources return made-up but
plausible releases, so Plan shows app updates next to disables, settings, keyboard and launcher steps.
"""

import os
import re
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from playwright.sync_api import Browser, BrowserContext, Page, Playwright, expect

from sword.adb import FakeAdb, serial
from sword.auth import COOKIE
from sword.config import PlaystoreSource
from sword.db import Run
from sword.devtools.dashboard import SECTIONS
from sword.devtools.packages import LIST_SECTIONS
from sword.executor import RunRequest
from sword.runs import RunBusy
from sword.sources import Release, SourceError
from sword.sources.cache import ApkCache
from sword.state import HOME_CMD

SHOTS = os.environ.get("SCREENSHOT_DIR")

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.screenshots,
    pytest.mark.skipif(not SHOTS, reason="set SCREENSHOT_DIR to capture the README screenshots"),
]

ROOT = Path(__file__).parent.parent.parent
FIX = ROOT / "tests/fixtures/devtools"
CONFIG = yaml.safe_load((ROOT / "examples/config.shield.yaml").read_text())
PROFILE = CONFIG["profiles"]["shield"]
DESKTOP = {"width": 1440, "height": 900}

STOCK_IME = "com.google.android.leanback.ime/.LeanbackImeService"
LEANKEY_IME = "org.liskovsoft.androidtv.rukeyboard/com.liskovsoft.leankeyboard.ime.LeanbackImeService"
TV_LAUNCHER = "com.google.android.tvlauncher"
HOME_HEAD = "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\n"

# app id -> (latest version, tag, asset); the asset names match the example config's patterns
RELEASES = {
    "smarttube": ("29.97", "29.97", "SmartTube_stable_29.97_arm64-v8a.apk"),
    "leankey": ("6.1.27", "v6.1.27", "LeanKeyboard_v6.1.27.apk"),
    "tvbro": ("2.1.4", "v2.1.4", "tvbro-2.1.4-generic-geckoExcluded.apk"),
    "plezy": ("1.21.1", "1.21.1", "plezy-android-arm64-v8a.tar.gz"),
}


class ShotSources:
    """Every GitHub app resolves to a fixed release; nothing is downloaded (no Apply runs)."""

    def __init__(self, cache_dir: Path):
        self.cache = ApkCache(cache_dir / "apk")

    def resolve(self, app_id, app, abi):
        if isinstance(app.source, PlaystoreSource):
            return Release(app_id, None, "", None, playstore=True)
        version, tag, asset = RELEASES[app_id]
        url = f"https://github.com/{app.source.github}/releases/download/{tag}/{asset}"
        return Release(app_id, version, url, tag)

    def resolve_unblocked(self, app_id, app, abi):
        return None

    def history(self, app_id, app, abi):
        return []

    def fetch_apk(self, release, extract):
        raise SourceError("no downloads in the screenshot run")

    def apk_info(self, path):
        raise SourceError("no downloads in the screenshot run")


def _names(text: str) -> list[str]:
    return [ln.strip().removeprefix("package:") for ln in text.splitlines() if ln.strip().startswith("package:")]


def _lines(pkgs: list[str]) -> str:
    return "".join(f"package:{p}\n" for p in pkgs)


def device_replies(model: str, *, tidy: bool, versions: dict[str, str], anim: str, ime: str, home: str) -> dict:
    """Shell command -> output for one Shield, from the captures of `model`.

    `tidy` disables every installed package of the profile's disable list and removes its uninstall list (a device
    that sword already applied to); otherwise the device keeps what was captured, with the stock launcher enabled.
    """
    real = FIX / "real" / model
    full = (real / "pkg-full.txt").read_text()
    known = [m.group(1) for m in re.finditer(r"=([\w.]+)(?:\s+uid:\d+)?$", full, re.MULTILINE)]
    installed = _names((real / "pkg-installed.txt").read_text())
    disabled = _names((real / "pkg-disabled.txt").read_text())
    if tidy:
        disabled += [p for p in PROFILE["disable"] if p in installed and p not in disabled]
        installed = [p for p in installed if p not in PROFILE["uninstall"]]
    elif home.startswith(TV_LAUNCHER):
        disabled = [p for p in disabled if p != TV_LAUNCHER]
    system = [p for p in _names((real / "pkg-system.txt").read_text()) if p in installed]

    dash = (FIX / model / "dashboard.txt").read_text()
    parts = re.split(r"@@SWORDfixture@@(\w+)@@\n", dash)
    replies = {SECTIONS[name]: text for name, text in zip(parts[1::2], parts[2::2], strict=True)}
    replies |= {
        LIST_SECTIONS["full"]: full,
        "pm list packages -u": _lines(known),
        "pm list packages": _lines(installed),
        "pm list packages -d": _lines(disabled),
        LIST_SECTIONS["system"]: _lines(system),
        "settings get secure default_input_method": ime + "\n",
        HOME_CMD: HOME_HEAD + home + "\n",
        "ime list -a -s": f"{STOCK_IME}\n{LEANKEY_IME}\n",
        "getprop ro.product.model": "SHIELD Android TV\n",
        "getprop ro.build.display.id": "8.2.3\n",
        "getprop ro.build.version.release": "9\n",
        "getprop ro.product.cpu.abi": "arm64-v8a\n",
    }
    # the animation scales are what `anim` says, every other profile setting already matches
    values = {(s["ns"], s["key"]): anim if s["key"].endswith("_scale") else s["value"] for s in PROFILE["settings"]}
    for (ns, key), value in values.items():
        replies[f"settings get {ns} {key}"] = value + "\n"
    replies["settings list global"] = "".join(f"{key}={value}\n" for (ns, key), value in values.items())
    for app_id, version in versions.items():
        app = CONFIG["apps"][app_id]
        perms = "".join(f"      {p}: granted=true\n" for p in app.get("permissions", []))
        replies[f"dumpsys package {app['package']}"] = (
            f"Packages:\n  Package [{app['package']}] (1a2b3c):\n    versionName={version}\n"
            + (f"    install permissions:\n{perms}" if perms else "")
        )
    return replies


class ShieldAdb(FakeAdb):
    """Answers each Shield (by serial) from its own replies, plain shell calls and sectioned scripts alike."""

    def __init__(self, devices: dict[str, dict[str, str]]):
        super().__init__()
        self.devices = devices

    def shell(self, serial, *args, timeout=None):
        cmd = " ".join(args)
        self.calls.append(("shell", serial, cmd))
        replies = self.devices.get(serial, {})
        m = re.search(r"echo (@@SWORD\w+?@@)\w+@@; ", cmd)
        if m is None:
            return self._ok(replies.get(cmd, ""))
        mark = re.escape(m.group(1))
        found = re.findall(mark + r"(\w+)@@; (.*?)(?=; echo " + mark + r"|\Z)", cmd, re.DOTALL)
        return self._ok("".join(f"{m.group(1)}{name}@@\n{replies.get(c, '')}" for name, c in found))


def make_shield_adb() -> ShieldAdb:
    hosts = {d["name"]: d["host"] for d in CONFIG["devices"]}
    # the captures' own addresses: the 2019 Shield (mdarcy) is on Ethernet at Lounge's, the 2017 one on Wi-Fi at Study's
    lounge = device_replies(
        "mdarcy",
        tidy=False,
        versions={"smarttube": "29.62", "leankey": "6.1.27", "tvbro": "2.1.4", "plezy": "1.18.0", "projectivy": "4.67"},
        anim="1.0",
        ime=STOCK_IME,
        home=f"{TV_LAUNCHER}/.MainActivity",
    )
    study = device_replies(
        "darcy",
        tidy=True,
        versions={"smarttube": "29.85", "leankey": "6.1.27", "tvbro": "2.1.4", "plezy": "1.21.1", "projectivy": "4.67"},
        anim="0.5",
        ime=LEANKEY_IME,
        home=PROFILE["launcher"]["activity"],
    )
    return ShieldAdb({serial(hosts["Lounge"], 5555): lounge, serial(hosts["Study"], 5555): study})


@pytest.fixture
def shot_server(start_sword) -> Iterator[tuple[str, dict, dict[str, int]]]:
    """A logged-in sword after a Check and a Plan on both devices: yields (URL, cookie, device -> plan run id)."""
    with start_sword(adb=make_shield_adb(), sources=ShotSources) as (app, url):
        st = app.state.sword
        st.auth.create_admin("admin", "screenshot-password-123")
        cookie = {"name": COOKIE, "value": st.auth.new_session("screenshots", "127.0.0.1"), "url": url}
        plans: dict[str, int] = {}
        for kind in ("check", "plan"):
            for device in ("Study", "Lounge"):
                run_id = finish_run(st, RunRequest(kind=kind, device=device, trigger="manual"))
                if kind == "plan":
                    plans[device] = run_id
        yield url, cookie, plans


def finish_run(st, req: RunRequest) -> int:
    """Start a run and wait until it is done and the device is free again; returns the run id."""
    deadline = time.monotonic() + 30
    while True:
        try:
            run_id = st.manager.start(req)
            break
        except RunBusy:  # the previous run on the device still holds its lock for a moment
            assert time.monotonic() < deadline, f"{req.device} stays busy"
            time.sleep(0.05)
    while True:
        with st.sessions() as s:
            status = s.get(Run, run_id).status
        if status != "running" and req.device not in st.manager.active():
            assert status == "ok", f"{req.kind} on {req.device}: {status}"
            return run_id
        assert time.monotonic() < deadline, f"{req.kind} on {req.device} did not finish"
        time.sleep(0.05)


def out(name: str) -> Path:
    assert SHOTS
    d = Path(SHOTS)
    d.mkdir(parents=True, exist_ok=True)
    return d / name


def settle(page: Page) -> None:
    page.wait_for_load_state("networkidle")
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.evaluate("document.fonts.ready")


def shoot(page: Page, name: str, *, max_height: int | None = None, mouse: bool = True) -> None:
    """Save the page; the full page when it is no taller than `max_height`, else the viewport."""
    settle(page)
    if mouse:
        vp = page.viewport_size or DESKTOP
        page.mouse.move(vp["width"] - 1, vp["height"] - 1)  # no hover state on links or buttons
    full = max_height is not None and page.evaluate("document.documentElement.scrollHeight") <= max_height
    page.screenshot(path=out(name), full_page=full, animations="disabled", caret="hide")


def new_context(browser: Browser, cookie: dict | None, **kwargs) -> BrowserContext:
    # no service worker: it would cache pages between the shots
    ctx = browser.new_context(service_workers="block", color_scheme="dark", **kwargs)
    if cookie is not None:
        ctx.add_cookies([cookie])
    return ctx


def wait_run_done(page: Page) -> None:
    expect(page.locator("#run-status")).not_to_contain_text("running", timeout=15000)
    expect(page.locator("#run-status")).to_contain_text("ok")


def test_desktop_screenshots(browser: Browser, shot_server) -> None:
    url, cookie, plans = shot_server
    ctx = new_context(browser, cookie, viewport=DESKTOP, device_scale_factor=1)
    page = ctx.new_page()

    page.goto(f"{url}/")
    expect(page.locator(".device-card .live-facts dl.mini")).to_have_count(2, timeout=15000)
    expect(page.locator(".device-card .head .pill")).to_have_count(2)
    shoot(page, "overview.png", max_height=1400)

    page.goto(f"{url}/devices/Lounge")
    expect(page.get_by_role("heading", name="What Apply would change")).to_be_visible()
    expect(page.locator("#tiles .tile-grid")).to_be_visible(timeout=15000)
    shoot(page, "device.png", max_height=1400)

    page.goto(f"{url}/runs/{plans['Lounge']}")
    wait_run_done(page)
    expect(page.locator("table tbody tr").first).to_be_visible()
    shoot(page, "run.png")

    page.goto(f"{url}/devices/Lounge/live")
    expect(page.locator("#live dl.facts")).to_be_visible(timeout=15000)
    shoot(page, "live.png", max_height=1400)

    page.goto(f"{url}/devices/Lounge/packages")
    expect(page.locator("#packages table tbody tr").first).to_be_visible(timeout=15000)
    shoot(page, "packages.png")

    page.goto(f"{url}/profiles/shield/debloat")
    expect(page.locator("form#debloat tbody tr").first).to_be_visible(timeout=15000)
    shoot(page, "debloat.png")

    page.goto(f"{url}/apps")
    expect(page.get_by_text(RELEASES["smarttube"][0]).first).to_be_visible()
    shoot(page, "apps.png", max_height=1400)

    page.goto(f"{url}/activity")
    expect(page.get_by_role("link", name=re.compile(r"^#\d+$"))).to_have_count(4)
    shoot(page, "activity.png", max_height=1400)

    page.goto(f"{url}/system")
    shoot(page, "system.png", max_height=1400)
    ctx.close()


def test_setup_screenshot(browser: Browser, unclaimed_server) -> None:
    ctx = new_context(browser, None, viewport=DESKTOP, device_scale_factor=1)
    page = ctx.new_page()
    page.goto(f"{unclaimed_server.url}/setup")
    expect(page.get_by_role("heading", name="Set up S.W.O.R.D.")).to_be_visible()
    shoot(page, "setup.png", max_height=DESKTOP["height"])
    ctx.close()


def test_mobile_screenshots(playwright: Playwright, browser: Browser, shot_server) -> None:
    url, cookie, plans = shot_server
    # the profile names WebKit as its browser; the shots use the Chromium of the e2e job
    phone = {k: v for k, v in playwright.devices["iPhone 13"].items() if k != "default_browser_type"}
    phone["device_scale_factor"] = 2
    ctx = new_context(browser, cookie, **phone)
    page = ctx.new_page()

    page.goto(f"{url}/")
    expect(page.locator(".device-card .live-facts dl.mini")).to_have_count(2, timeout=15000)
    shoot(page, "mobile-overview.png", mouse=False)

    page.goto(f"{url}/devices/Lounge")
    expect(page.get_by_role("heading", name="What Apply would change")).to_be_visible()
    expect(page.locator("#tiles .tile-grid")).to_be_visible(timeout=15000)
    shoot(page, "mobile-device.png", mouse=False)

    page.goto(f"{url}/runs/{plans['Lounge']}")
    wait_run_done(page)
    shoot(page, "mobile-run.png", mouse=False)
    ctx.close()
