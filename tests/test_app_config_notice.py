"""An invalid config.yaml at startup is reported to ntfy: scheduled runs stop until it is fixed."""

import threading

from fastapi.testclient import TestClient

from sword.adb import FakeAdb
from sword.settings import Settings
from sword.web.app import create_app

INVALID = """\
ntfy:
  url: https://ntfy.example.org/sword
devices:
  - name: tv
    host: 10.0.0.1
    profile: missing
"""


class Spy:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.done = threading.Event()
        self.configs: list = []

    def factory(self, config):
        self.configs.append(config)
        return self

    def send(self, title, message, priority) -> bool:
        self.sent.append((title, message, priority))
        self.done.set()
        return True

    def close(self) -> None:
        pass


class _Cache:
    @staticmethod
    def migrate_v1(cache_dir, app_for_package) -> int:
        return 0


class _Sources:
    cache = _Cache()


def _start(settings: Settings, spy: Spy) -> None:
    with TestClient(create_app(settings, adb=FakeAdb(), sources=_Sources(), notifier_factory=spy.factory)):
        pass


def test_invalid_config_at_startup_is_notified(tmp_settings: Settings) -> None:
    tmp_settings.config_path.write_text(INVALID)
    spy = Spy()
    _start(tmp_settings, spy)
    assert spy.done.wait(5)
    [(title, body, priority)] = spy.sent
    assert title == "S.W.O.R.D.: config.yaml is invalid"
    assert priority == "high"
    assert "unknown profile 'missing'" in body
    assert str(spy.configs[0].ntfy.url) == "https://ntfy.example.org/sword"


def test_invalid_config_without_ntfy_sends_nothing(tmp_settings: Settings) -> None:
    tmp_settings.config_path.write_text("devices: 3\n")
    spy = Spy()
    _start(tmp_settings, spy)
    assert not spy.done.wait(0.3)


def test_valid_config_sends_no_config_notice(tmp_settings: Settings) -> None:
    tmp_settings.config_path.write_text("ntfy:\n  url: https://ntfy.example.org/sword\n")
    spy = Spy()
    _start(tmp_settings, spy)
    assert not spy.done.wait(0.3)
