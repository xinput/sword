from pathlib import Path

import pytest

from sword.settings import Settings


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, adb_key_file=tmp_path / "adbkey")


class StubSources:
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
        app = create_app(tmp_settings, adb=FakeAdb(), sources=StubSources(), notifier_factory=lambda c: None)
        client = TestClient(app, follow_redirects=False)
        client.__enter__()
        stack.append(client)
        return client

    yield make
    for c in stack:
        c.app.state.sword.manager.shutdown(wait=True)  # let run threads release their DB connections
        c.__exit__(None, None, None)
