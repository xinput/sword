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


ADMIN_USER = "admin"
ADMIN_PASSWORD = "test-password-123"


def claim(client) -> None:
    """Create the admin account (if there is none yet) through the app's AuthStore."""
    auth = client.app.state.sword.auth
    if not auth.claimed():
        auth.create_admin(ADMIN_USER, ADMIN_PASSWORD)


def _login(client) -> str:
    """Claim the install if needed, start a session through AuthStore, set it as the cookie; returns the raw token."""
    from sword.auth import COOKIE

    claim(client)
    token = client.app.state.sword.auth.new_session("pytest", "testclient")
    client.cookies.set(COOKIE, token)
    return token


@pytest.fixture
def make_client(tmp_settings: Settings):
    """Factory: write config text (default: the example config) and build a started TestClient.

    The client is logged in as the admin unless `logged_in=False`.
    """
    from fastapi.testclient import TestClient

    from sword.adb import FakeAdb
    from sword.web.app import create_app

    stack = []

    def make(config_text: str | None = None, *, logged_in: bool = True) -> TestClient:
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
        if logged_in:
            _login(client)
        return client

    yield make
    for c in stack:
        c.app.state.sword.manager.shutdown(wait=True)  # let run threads release their DB connections
        c.__exit__(None, None, None)


@pytest.fixture
def login():
    """`login(client) -> str`: log a client in (claiming the install if needed); returns the raw session token.

    A fixture rather than an import: `from conftest import ...` is ambiguous next to tests/e2e/conftest.py.
    """
    return _login


@pytest.fixture
def anon(make_client):
    """A started client on an unclaimed install, without a session cookie."""
    return make_client(logged_in=False)


@pytest.fixture
def anon_claimed(make_client):
    """A started client on a claimed install (admin created through AuthStore), without a session cookie."""
    client = make_client(logged_in=False)
    claim(client)
    return client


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
