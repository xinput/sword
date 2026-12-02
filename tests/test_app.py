from fastapi.testclient import TestClient

from sword.settings import Settings
from sword.web.app import create_app


def test_healthz(tmp_settings: Settings) -> None:
    response = TestClient(create_app(tmp_settings)).get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_create_app_creates_data_dirs(tmp_settings: Settings) -> None:
    create_app(tmp_settings)
    assert tmp_settings.backups_dir.is_dir()
    assert tmp_settings.cache_dir.is_dir()


def test_settings_paths(tmp_settings: Settings) -> None:
    root = tmp_settings.data_dir
    assert tmp_settings.config_path == root / "config.yaml"
    assert tmp_settings.db_path == root / "sword.db"
    assert tmp_settings.backups_dir == root / "backups"
    assert tmp_settings.cache_dir == root / "cache"


def test_settings_env(monkeypatch) -> None:
    monkeypatch.setenv("SWORD_DATA", "/x")
    monkeypatch.setenv("SWORD_RETENTION_DAYS", "7")
    monkeypatch.setenv("ADB_KEY_FILE", "/k")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    s = Settings()
    assert (str(s.data_dir), s.retention_days, str(s.adb_key_file), s.github_token) == ("/x", 7, "/k", "t")
    assert s.keep_backups == 50


def test_startup_migrates_v1_cache_once(tmp_settings: Settings) -> None:
    import shutil
    from pathlib import Path

    import httpx

    from sword.adb import FakeAdb
    from sword.sources import Sources

    apk = Path(__file__).parent / "fixtures" / "apk" / "test.apk"
    tmp_settings.config_path.write_text(
        "apps:\n  t:\n    name: T\n    package: org.example.test\n    source: {url: 'https://example.org/t.apk'}\n"
    )
    flat = tmp_settings.cache_dir / "apk" / ("a" * 64 + ".apk")
    flat.parent.mkdir(parents=True)
    shutil.copyfile(apk, flat)
    with httpx.Client() as client:
        sources = Sources(tmp_settings.cache_dir, None, client)
        with TestClient(create_app(tmp_settings, adb=FakeAdb(), sources=sources, notifier_factory=lambda c: None)):
            pass
        assert not flat.exists()
        assert [e.version for e in sources.cache.entries("t")] == ["1.2.3"]
        # once only: later flat files are v1 download staging and stay
        shutil.copyfile(apk, flat)
        with TestClient(create_app(tmp_settings, adb=FakeAdb(), sources=sources, notifier_factory=lambda c: None)):
            pass
        assert flat.exists()
        assert len(sources.cache.entries("t")) == 1


def test_shutdown_waits_for_notification_waiters(tmp_settings: Settings, login, monkeypatch) -> None:
    # the lifespan disposes the DB engine right after shutting the manager down: it must join the
    # notification waiters first, or a run finishing during a restart loses its notification
    import threading
    import time
    from datetime import UTC, datetime

    from sword import runs as runs_mod
    from sword.adb import FakeAdb
    from sword.db import Run
    from sword.executor import Event

    tmp_settings.config_path.write_text("devices:\n  - {name: a, host: h, profile: p}\nprofiles:\n  p: {}\n")

    def fake_run(req, config, adb, sources, session_factory, settings, emit, run_id=None, **kw):
        with session_factory() as s:
            run = s.get(Run, run_id)
            run.status, run.finished_at = "failed", datetime.now(UTC)
            s.commit()
        emit(Event(datetime.now(UTC), req.device, "info", "run failed", status="failed"))
        return "failed"

    monkeypatch.setattr(runs_mod, "run_device", fake_run)
    sent: list[tuple] = []
    started = threading.Event()

    class SlowNotifier:
        def summarize(self, results):
            from sword.notify import summarize

            return summarize(results)

        def send(self, title, message, priority):
            started.set()
            time.sleep(0.3)  # still in flight when the lifespan tears the app down
            sent.append((title, priority))
            return True

        def close(self):
            pass

    app = create_app(tmp_settings, adb=FakeAdb(), notifier_factory=lambda c: SlowNotifier())
    with TestClient(app) as client:
        login(client)
        r = client.post("/devices/a/run?kind=apply", follow_redirects=False)
        assert r.status_code == 303, r.text
        assert started.wait(5)
    assert sent, "the lifespan returned before the notification waiter finished"
