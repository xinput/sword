from datetime import UTC, datetime, timedelta

import pytest

from sword.config import Config
from sword.db import Run, init_db
from sword.scheduler import Scheduler


class StubManager:
    def __init__(self, sm, settings):
        self.session_factory = sm
        self.settings = settings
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


def test_invalid_tz_falls_back_to_local(monkeypatch, tmp_settings):
    monkeypatch.setenv("TZ", "Nope/Zone")
    sch = Scheduler(StubManager(None, tmp_settings), lambda: Config(schedule="0 4 * * *"))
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
