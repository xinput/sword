"""The connect phase against the real Adb.get_state parsing a real-looking `adb get-state` (stderr, exit code 1)."""

import os
from pathlib import Path

import pytest
from test_executor import default_sources, go, up_to_date_adb

from sword.adb import Adb
from sword.db import init_db
from sword.settings import Settings

FAKE_BIN = str(Path(__file__).parent / "fixtures" / "bin" / "adb")


@pytest.fixture
def env(tmp_path: Path):
    settings = Settings(data_dir=tmp_path, adb_key_file=tmp_path / "adbkey")
    sm = init_db(tmp_path / "sword.db")
    yield settings, sm
    sm.kw["bind"].dispose()


def _real_states(fake, modes: list[str], tmp_path: Path) -> None:
    """Answer `fake.get_state` through Adb.get_state running the fake adb binary in each of `modes` in turn."""
    real = Adb(tmp_path / "adbkey", binary=FAKE_BIN, timeout=10)
    orig = fake.get_state

    def get_state(serial: str, timeout: float | None = None) -> str:
        orig(serial, timeout)  # keeps the ("get_state", serial) call record
        mode = modes.pop(0) if len(modes) > 1 else modes[0]
        old = os.environ.get("FAKE_ADB_MODE")
        os.environ["FAKE_ADB_MODE"] = mode
        try:
            return real.get_state(serial, timeout)
        finally:
            if old is None:
                os.environ.pop("FAKE_ADB_MODE")
            else:
                os.environ["FAKE_ADB_MODE"] = old

    fake.get_state = get_state


def test_connect_drops_a_transport_adb_reports_offline_on_stderr(env, tmp_path):
    adb = up_to_date_adb()
    _real_states(adb, ["offline"] * 5 + ["state_device"], tmp_path)
    status, events = go(env, adb, default_sources(tmp_path))
    assert status == "ok"
    calls = [c[0] for c in adb.calls if c[0] in ("connect", "disconnect", "get_state")]
    assert calls.count("disconnect") == 1
    assert calls[calls.index("disconnect") + 1] == "connect"
    assert any("dropping the stale connection" in e.message for e in events)


def test_connect_keeps_an_unauthorised_transport_adb_reports_on_stderr(env, tmp_path):
    adb = up_to_date_adb()
    _real_states(adb, ["unauthorized"] * 10 + ["state_device"], tmp_path)
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status == "ok"
    assert not any(c[0] == "disconnect" for c in adb.calls)
