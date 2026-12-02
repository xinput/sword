import posixpath
import re
import shlex
import socket
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import yaml

from sword.adb import FakeAdb
from sword.auth import COOKIE, setup_code_path
from sword.devtools.dashboard import SECTIONS
from sword.devtools.packages import LIST_SECTIONS
from sword.settings import Settings
from sword.sources.cache import ApkCache
from sword.web.app import create_app

ROOT = Path(__file__).parent.parent.parent
BLOAT = "com.google.android.tvrecommendations"  # first package of the example shield profile's disable list


@pytest.fixture(scope="session")
def base_url(pytestconfig):
    """Shadow pytest-playwright's `base_url`, which it defines as an instance method.

    pytest 9.2 deprecates session-scoped fixtures defined that way, and CI runs e2e with
    `-W error`, so the plugin's own fixture errors out every test before it starts. Same
    value, as a plain function. Remove once pytest-playwright ships a fixed release
    (0.10.0 is the current one and still has it).
    """
    return pytestconfig.getoption("--base-url") or pytestconfig.getini("base_url") or None


class StubSources:
    def __init__(self, cache_dir: Path):
        self.cache = ApkCache(cache_dir / "apk")

    def resolve(self, app_id, app, abi):
        raise RuntimeError("no network in tests")

    def fetch_apk(self, release, extract):
        raise RuntimeError("no network in tests")

    def apk_info(self, path):
        raise RuntimeError("no network in tests")


REAL = "/storage/emulated/0"
LS_DOT = "drwxrwx--x 2 root sdcard_rw 4096 2026-10-20 12:34:56.000000000 +0200 .\n"
# what the device prints for the sectioned reads of the Dashboard and Packages tabs
READS = {
    SECTIONS["thermal"]: "CPU temperatures: [52.0, 51.0]\nGPU temperatures: [49.5]\n",
    LIST_SECTIONS["full"]: f"package:/system/app/TvRecommendations/TvRecommendations.apk={BLOAT} uid:10012\n",
    LIST_SECTIONS["installed"]: f"package:{BLOAT}\n",
    LIST_SECTIONS["system"]: f"package:{BLOAT}\n",
    LIST_SECTIONS["ime"]: "null\n",
}


class DeviceAdb(FakeAdb):
    """FakeAdb that also answers the sectioned scripts of the device tools, with a small /sdcard that writes change.

    The script of run_sections carries a random marker: each section is answered from the command text. Files are
    flat (name -> size) in the root; `rm`, `mv -n` and `push` update them, so the next listing shows the change.
    """

    def __init__(self) -> None:
        super().__init__()
        self.files: dict[str, int] = {}

    def _real(self, path: str) -> str:
        return REAL + path[len("/sdcard") :] if path.startswith("/sdcard") else path

    def _read(self, cmd: str) -> str:
        if cmd in READS:
            return READS[cmd]
        words = shlex.split(cmd)
        if words[:1] == ["realpath"] and len(words) == 3 and words[2] == "2>/dev/null":
            return self._real(words[1]) + "\n"
        if cmd.startswith("test -d "):
            return "dir\n" if self._real(shlex.split(cmd)[2]) == REAL else ""
        if words[:3] == ["ls", "-la", "--full-time"]:
            rows = "".join(
                f"-rw-rw---- 1 root sdcard_rw {size} 2026-10-20 12:34:56.000000000 +0200 {name}\n"
                for name, size in sorted(self.files.items())
            )
            return LS_DOT + rows
        if words[:2] == ["ls", "-ld"]:
            name = posixpath.basename(words[2])
            return (
                f"-rw-rw---- 1 root sdcard_rw {self.files[name]} 2026-10-20 12:34:56 {name}\n"
                if name in self.files
                else ""
            )
        return ""

    def shell(self, serial, *args, timeout=None):
        m = re.search(r"echo (@@SWORD\w+?@@)\w+@@; ", args[0]) if args else None
        if m is not None:
            script = args[0]
            self.calls.append(("shell", serial, script))
            mark = re.escape(m.group(1))
            found = re.findall(mark + r"(\w+)@@; (.*?)(?=; echo " + mark + r"|\Z)", script, re.DOTALL)
            return self._ok("".join(f"{m.group(1)}{n}@@\n{self._read(c)}" for n, c in found))
        words = shlex.split(" ".join(args))
        if words[:3] == ["rm", "-f", "--"] and words[3].startswith(REAL):
            self.files.pop(posixpath.basename(words[3]), None)
        elif words[:3] == ["mv", "-n", "--"]:
            self.files[posixpath.basename(words[4])] = self.files.pop(posixpath.basename(words[3]))
        return super().shell(serial, *args, timeout=timeout)

    def push(self, serial, local, remote, timeout=None):
        self.files[posixpath.basename(remote)] = local.stat().st_size
        return super().push(serial, local, remote, timeout=timeout)


def make_adb() -> FakeAdb:
    adb = DeviceAdb()
    adb.replies = {
        "getprop ro.product.model": "SHIELD Android TV\n",
        "getprop ro.build.display.id": "9.2.0\n",
        "getprop ro.build.version.release": "11\n",
        "getprop ro.product.cpu.abi": "arm64-v8a\n",
        "pm list packages -u": f"package:{BLOAT}\n",
        "pm list packages -d": "",
        "pm list packages": f"package:{BLOAT}\n",
        "settings get secure default_input_method": "null\n",
        "settings list global": "",
        "settings list secure": "",
        "settings list system": "",
    }
    return adb


@contextmanager
def running_sword(
    tmp_path: Path,
    adb: FakeAdb | None = None,
    sources: Callable[[Path], Any] | None = None,
):
    """Start a sword on a free port with the e2e config; yields (app, base URL). No admin exists yet.

    By default the device is `make_adb()` and the sources fail: the example config's app installs are left out.
    With `sources` (a factory taking the cache directory) the profile keeps its apps, keyboard and launcher.
    """
    settings = Settings(data_dir=tmp_path, adb_key_file=tmp_path / "adbkey")
    cfg = yaml.safe_load((ROOT / "examples/config.shield.yaml").read_text())
    if sources is None:
        # The example config minus app installs: no network sources in the e2e run, so only disable/uninstall/settings
        # steps remain.
        for key in ("apps", "keyboard", "launcher"):
            cfg["profiles"]["shield"].pop(key, None)
        sources = StubSources
    settings.config_path.write_text(yaml.safe_dump(cfg))
    app = create_app(
        settings, adb=adb or make_adb(), sources=sources(settings.cache_dir), notifier_factory=lambda c: None
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.05)
        yield app, url
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def start_sword(tmp_path: Path) -> Callable:
    """`running_sword` bound to the test's tmp_path, for tests that bring their own device and sources."""
    return lambda **kwargs: running_sword(tmp_path, **kwargs)


@pytest.fixture
def live_server(tmp_path: Path):
    """A running sword with an admin account: yields (base URL, session cookie for Playwright's `add_cookies`)."""
    with running_sword(tmp_path) as (app, url):
        auth = app.state.sword.auth
        auth.create_admin("admin", "test-password-123")
        cookie = {"name": COOKIE, "value": auth.new_session("e2e", "127.0.0.1"), "url": url}
        yield url, cookie


@dataclass
class Unclaimed:
    url: str
    setup_code: str


@pytest.fixture
def unclaimed_server(tmp_path: Path):
    """A running sword with no admin yet: the setup code is read from the data directory, like an operator would."""
    with running_sword(tmp_path) as (_app, url):
        yield Unclaimed(url, setup_code_path(tmp_path).read_text().strip())


@pytest.fixture
def live_url(live_server, context) -> str:
    """Base URL of a running sword; the test's browser context is logged in."""
    url, cookie = live_server
    context.add_cookies([cookie])
    return url
