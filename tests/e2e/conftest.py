import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
import yaml

from sword.adb import FakeAdb
from sword.settings import Settings
from sword.sources.cache import ApkCache
from sword.web.app import create_app

ROOT = Path(__file__).parent.parent.parent
BLOAT = "com.google.android.tvrecommendations"  # first package of the example shield profile's disable list


class StubSources:
    def __init__(self, cache_dir: Path):
        self.cache = ApkCache(cache_dir / "apk")

    def resolve(self, app_id, app, abi):
        raise RuntimeError("no network in tests")

    def fetch_apk(self, release, extract):
        raise RuntimeError("no network in tests")

    def apk_info(self, path):
        raise RuntimeError("no network in tests")


def make_adb() -> FakeAdb:
    adb = FakeAdb()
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


@pytest.fixture
def live_url(tmp_path: Path):
    settings = Settings(data_dir=tmp_path, adb_key_file=tmp_path / "adbkey")
    # The example config minus app installs: no network sources in the e2e run, so only disable/uninstall/settings steps remain.
    cfg = yaml.safe_load((ROOT / "examples/config.shield.yaml").read_text())
    for key in ("apps", "keyboard", "launcher"):
        cfg["profiles"]["shield"].pop(key, None)
    settings.config_path.write_text(yaml.safe_dump(cfg))
    app = create_app(settings, adb=make_adb(), sources=StubSources(settings.cache_dir), notifier_factory=lambda c: None)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10
    while True:
        try:
            if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            server.should_exit = True
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    yield url
    server.should_exit = True
    thread.join(timeout=10)
