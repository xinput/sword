import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from sword.config import App, Config, Device, GithubSource
from sword.db import Run, Snapshot, init_db
from sword.scheduler import Scheduler
from sword.sources import Sources
from sword.sources import cache as cache_mod
from sword.sources.apk import ApkInfo


class StubSources(Sources):
    def __init__(self, cache_dir):
        super().__init__(cache_dir)


class StubManager:
    def __init__(self, sm, settings):
        self.session_factory = sm
        self.settings = settings
        self.sources = StubSources(settings.cache_dir)
        self.calls: list[tuple] = []

    def start_all(self, kind, trigger):
        self.calls.append((kind, trigger))
        return []


@pytest.fixture
def env(tmp_settings):
    sm = init_db(tmp_settings.db_path)
    state = {"config": Config(schedule="0 4 * * *")}
    mgr = StubManager(sm, tmp_settings)
    sch = Scheduler(mgr, lambda: state["config"])
    yield sch, mgr, state, sm
    sch.shutdown()
    sm.kw["bind"].dispose()


def test_reload_sets_and_removes_job(env):
    sch, _mgr, state, _ = env
    sch.reload()
    nxt = sch.next_run()
    assert nxt is not None and nxt.hour == 4 and nxt.minute == 0
    state["config"] = Config(schedule="30 5 * * *")
    sch.reload()
    assert sch.next_run().hour == 5
    for empty in ("", None):
        state["config"] = Config(schedule=empty)
        sch.reload()
        assert sch.next_run() is None
    state["config"] = Config(schedule="0 4 * * *")
    sch.reload()
    assert sch.next_run() is not None


def test_timezone_from_env(monkeypatch, tmp_settings):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    sch = Scheduler(StubManager(None, tmp_settings), lambda: Config(schedule="0 4 * * *"))
    sch.reload()
    assert str(sch.next_run().tzinfo) == "Asia/Tokyo"
    sch.shutdown()


def test_job_starts_apply_for_all(env):
    sch, mgr, *_ = env
    sch.reload()
    sch._scheduler.get_job("apply").func()
    assert mgr.calls == [("apply", "schedule")]


def test_start_registers_retention_at_0330_and_shuts_down(env):
    sch, _mgr, _state, _ = env
    sch.start()
    job = sch._scheduler.get_job("retention")
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert fields["hour"] == "3" and fields["minute"] == "30"
    assert sch.next_run() is not None
    sch.shutdown()
    sch.shutdown()  # idempotent


def test_retention_job_prunes(env, tmp_settings):
    sch, _mgr, _state, sm = env
    old = datetime.now(UTC) - timedelta(days=tmp_settings.retention_days + 5)
    with sm() as s:
        s.add(Run(trigger="manual", kind="plan", device="a", status="ok", started_at=old))
        s.add(Run(trigger="manual", kind="plan", device="a", status="ok"))
        s.commit()
    sch._retention()
    with sm() as s:
        assert s.query(Run).count() == 1


def test_invalid_tz_schedules_in_utc(monkeypatch, tmp_settings):
    import tzlocal

    # tzlocal caches the zone process-wide: without clearing it the test runs on whatever an
    # earlier test cached and never reaches the fallback at all
    monkeypatch.setattr(tzlocal.unix, "_cache_tz", None)
    monkeypatch.setattr(tzlocal.unix, "_cache_tz_name", None)
    monkeypatch.setenv("TZ", "Nope/Zone")
    sch = Scheduler(StubManager(None, tmp_settings), lambda: Config(schedule="0 4 * * *"))
    # tzlocal reads TZ too, so it cannot be the fallback; the C library calls such a TZ UTC and
    # so does every rendered timestamp, so the schedule must agree with them
    assert sch.tz is UTC
    sch.reload()
    assert sch.next_run() is not None
    sch.shutdown()


def test_check_job_follows_drift_schedule(env):
    sch, mgr, state, _ = env
    state["config"] = Config(schedule="0 4 * * *", drift_schedule="15 */6 * * *")
    sch.reload()
    nxt = sch.next_check()
    assert nxt is not None and nxt.minute == 15 and nxt.hour % 6 == 0
    assert sch.next_run().hour == 4
    state["config"] = Config(schedule="0 4 * * *", drift_schedule="45 2 * * *")
    sch.reload()
    assert sch.next_check().hour == 2 and sch.next_check().minute == 45
    sch._scheduler.get_job("check").func()
    assert mgr.calls == [("check", "schedule")]
    for empty in ("", None):
        state["config"] = Config(schedule="0 4 * * *", drift_schedule=empty)
        sch.reload()
        assert sch.next_check() is None
        assert sch.next_run() is not None


def test_retention_prunes_cache_protecting_installed_and_newest_unblocked(env, tmp_settings, tmp_path, monkeypatch):
    sch, mgr, state, sm = env
    monkeypatch.setattr(cache_mod, "apk_info", lambda p: ApkInfo(*p.read_text().split("|")))
    clock = iter(range(1, 100))
    monkeypatch.setattr(cache_mod, "time", type("T", (), {"time": staticmethod(lambda: float(next(clock)))}))
    cache = mgr.sources.cache
    for i in range(1, 7):  # downloaded in version order: 6.0 is the newest download
        src = tmp_path / f"{i}.apk"
        src.write_text(f"org.x|{i}.0")
        cache.store("x", "universal", src, "")
    state["config"] = Config(
        apps={
            "x": App(
                name="X", package="org.x", source=GithubSource(github="a/b", assets=["x"]), skip=["6.0", "5.0", "4.0"]
            )
        },
        devices=[Device(name="a", host="h", profile="p")],
    )
    old = datetime.now(UTC) - timedelta(hours=1)
    with sm() as s:
        s.add(Snapshot(device="a", taken_at=old, app_versions={"x": "2.0"}))  # superseded by the next one
        s.add(Snapshot(device="a", app_versions={"x": "1.0"}))
        s.add(Snapshot(device="gone", app_versions={"x": "2.0"}))  # not a configured device
        s.commit()
    sch._retention()
    # newest 3 downloads (6.0, 5.0, 4.0) + installed 1.0 + newest unblocked 3.0; only 2.0 goes
    assert sorted(e.version for e in cache.entries("x")) == ["1.0", "3.0", "4.0", "5.0", "6.0"]


def test_retention_deletes_stale_apk_download_staging_files(env, tmp_settings, tmp_path):
    sch, mgr, _, _ = env
    apk_dir = mgr.sources.cache_dir / "apk"
    apk_dir.mkdir(parents=True, exist_ok=True)
    stale, fresh = apk_dir / "stale.apk", apk_dir / "fresh.apk"
    for f in (stale, fresh):
        f.write_text("x")
    old = time.time() - 30 * 24 * 3600
    os.utime(stale, (old, old))

    sch._retention()

    assert not stale.exists()
    assert fresh.is_file()


def test_scheduler_never_starts_a_rollback(env):
    sch, mgr, state, _ = env
    state["config"] = Config(schedule="0 4 * * *", drift_schedule="0 */6 * * *")
    sch.reload()
    for job in sch._scheduler.get_jobs():
        if job.id != "retention":
            job.func()
    assert mgr.calls and all(kind in ("apply", "check") for kind, _ in mgr.calls)


def test_late_jobs_still_run_once(env):
    # the 1 s default grace dropped a nightly job whenever it fired a little late
    sch, _mgr, _state, _ = env
    sch.start()
    for job in sch._scheduler.get_jobs():
        assert job.misfire_grace_time == 3600 and job.coalesce is True
