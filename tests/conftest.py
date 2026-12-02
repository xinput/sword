from pathlib import Path

import pytest

from sword.settings import Settings
from sword.sources.cache import ApkCache


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, adb_key_file=tmp_path / "adbkey")


class StubSources:
    def __init__(self, cache_dir: Path):
        self.cache = ApkCache(cache_dir / "apk")

    def resolve(self, app_id, app, abi):
        raise RuntimeError("no network in tests")

    def fetch_apk(self, release, extract):
        raise RuntimeError("no network in tests")

    def apk_info(self, path):
        raise RuntimeError("no network in tests")


@pytest.fixture
def make_client(tmp_settings: Settings):
    """Factory: write config text (default: the example config) and build a started TestClient."""
    from fastapi.testclient import TestClient

    from sword.adb import FakeAdb
    from sword.web.app import create_app

    stack = []

    def make(config_text: str | None = None) -> TestClient:
        text = (
            config_text
            if config_text is not None
            else (Path(__file__).parent.parent / "examples/config.shield.yaml").read_text()
        )
        tmp_settings.config_path.write_text(text)
        app = create_app(
            tmp_settings, adb=FakeAdb(), sources=StubSources(tmp_settings.cache_dir), notifier_factory=lambda c: None
        )
        client = TestClient(app, follow_redirects=False)
        client.__enter__()
        stack.append(client)
        return client

    yield make
    for c in stack:
        c.app.state.sword.manager.shutdown(wait=True)  # let run threads release their DB connections
        c.__exit__(None, None, None)


class FakeClock:
    """Callable returning a float; `advance(seconds)` moves it forward."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
