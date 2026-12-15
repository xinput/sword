import asyncio
import json
import threading
import time
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from sword import runs as runs_mod
from sword.config import Config, Device, Profile
from sword.db import DeviceStatus, Run, init_db
from sword.executor import Event, RunRequest
from sword.runs import RunBusy, RunManager


class Fake:
    """Replacement for run_device: blocks on a per-device gate, records, finishes the row."""

    def __init__(self, sm):
        self.sm = sm
        self.gates: dict[str, threading.Event] = {}
        self.started: dict[str, threading.Event] = {}
        self.status: dict[str, str] = {}
        self.order: list[str] = []
        self.configs: list[Config] = []
        self.lock = threading.Lock()

    def gate(self, device: str) -> threading.Event:
        self.gates.setdefault(device, threading.Event())
        self.started.setdefault(device, threading.Event())
        return self.gates[device]

    def __call__(self, req, config, adb, sources, session_factory, settings, emit, run_id=None, **kw):
        g = self.gate(req.device)
        with self.lock:
            self.configs.append(config)
        emit(Event(datetime.now(UTC), req.device, "info", "start"))
        self.started[req.device].set()
        self.order.append(req.device)
        assert g.wait(5)
        status = self.status.get(req.device, "ok")
        with session_factory() as s:
            run = s.get(Run, run_id)
            run.status = status
            run.finished_at = datetime.now(UTC)
            s.commit()
        emit(Event(datetime.now(UTC), req.device, "info", f"run {status}", status=status))
        return status


class Spy:
    def __init__(self):
        self.sent: list[tuple] = []
        self.done = threading.Event()
        self.summarized = threading.Event()  # set once the notify waiter has evaluated the results
        self.closed = 0

    def send(self, title, message, priority):
        self.sent.append((title, message, priority))
        self.done.set()
        return True

    def close(self):
        self.closed += 1

    def summarize(self, results):
        from sword.notify import summarize

        try:
            return summarize(results)
        finally:
            self.summarized.set()


def cfg(*names: str) -> Config:
    return Config(
        profiles={"p": Profile()},
        devices=[Device(name=n, host=f"10.0.0.{i}", profile="p") for i, n in enumerate(names, 1)],
    )


@pytest.fixture
def mk(tmp_settings, monkeypatch):
    sm = init_db(tmp_settings.db_path)
    fake = Fake(sm)
    monkeypatch.setattr(runs_mod, "run_device", fake)
    spy = Spy()
    state = {"config": cfg("a", "b")}
    managers = []

    def make(notifier=True):
        m = RunManager(
            lambda: state["config"], object(), object(), sm, tmp_settings, lambda c: spy if notifier else None
        )
        managers.append(m)
        return m

    yield make, fake, spy, sm, state
    for g in list(fake.gates.values()):
        g.set()
    for m in managers:
        m.shutdown(wait=True)
    sm.kw["bind"].dispose()


def row(sm, rid) -> Run:
    with sm() as s:
        return s.get(Run, rid)


def drain(sm, ids, timeout=5.0):
    """Wait until the runs finished; shutdown() no longer waits for queued or lock-waiting runs."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if all(row(sm, i).status != "running" for i in ids):
            return
        time.sleep(0.01)
    raise AssertionError("runs did not finish")


def req(device="a", kind="apply", trigger="manual"):
    return RunRequest(kind=kind, device=device, trigger=trigger)


def test_startup_aborts_running(mk):
    make, _fake, _spy, sm, _ = mk
    with sm() as s:
        s.add(Run(trigger="manual", kind="apply", device="a", status="running"))
        s.commit()
    assert make().startup() == 1
    with sm() as s:
        assert s.scalars(select(Run)).one().status == "aborted"


def test_manual_busy_raises(mk):
    make, fake, _spy, _sm, _ = mk
    m = make()
    fake.gate("a")
    rid = m.start(req())
    assert fake.started["a"].wait(5)
    assert m.active() == {"a": rid}
    with pytest.raises(RunBusy, match="a run is already active on a"):
        m.start(req())
    # another device is fine
    fake.gate("b").set()
    m.start(req("b", "plan"))
    fake.gates["a"].set()


def test_lock_released_after_run(mk):
    make, fake, _spy, sm, _ = mk
    m = make()
    fake.gate("a").set()
    rid = m.start(req(kind="plan"))
    for _ in range(100):
        if not m.active():
            break
        threading.Event().wait(0.01)
    assert m.active() == {}
    fake.gates["a"] = threading.Event()
    fake.gates["a"].set()
    m.start(req(kind="plan"))
    assert row(sm, rid).status == "ok"


def test_start_uses_config_copy_and_running_row(mk):
    make, fake, _spy, sm, state = mk
    m = make()
    fake.gate("a")
    rid = m.start(req())
    assert row(sm, rid).status == "running"
    assert fake.started["a"].wait(5)
    assert fake.configs[0] is not state["config"] and fake.configs[0] == state["config"]
    fake.gates["a"].set()


def test_scheduled_waits_then_runs(mk):
    make, fake, _spy, sm, _ = mk
    m = make()
    fake.gate("a")
    first = m.start(req())
    assert fake.started["a"].wait(5)
    second = m.start(req(trigger="schedule", kind="plan"))
    assert second != first
    assert row(sm, second).status == "running"
    fake.started["a"].clear()
    fake.gates["a"].set()  # first finishes, then second takes the lock
    assert fake.started["a"].wait(5) or fake.order.count("a") == 2
    for _ in range(100):
        if row(sm, second).status == "ok" and not m.active():
            break
        threading.Event().wait(0.01)
    assert fake.order == ["a", "a"]
    assert row(sm, second).status == "ok"


def test_scheduled_lock_timeout_fails_run(mk, monkeypatch):
    make, fake, _spy, sm, _ = mk
    monkeypatch.setattr(runs_mod, "SCHEDULE_LOCK_TIMEOUT", 0.05)
    m = make()
    fake.gate("a")
    m.start(req())
    assert fake.started["a"].wait(5)
    second = m.start(req(trigger="schedule", kind="plan"))
    for _ in range(200):
        if row(sm, second).status != "running":
            break
        threading.Event().wait(0.01)
    r = row(sm, second)
    assert r.status == "failed" and r.summary == "lock timeout" and r.finished_at is not None
    assert fake.order == ["a"]
    fake.gates["a"].set()


def test_start_all_parallel_and_notifies_once(mk):
    make, fake, spy, sm, _ = mk
    m = make()
    fake.gate("a")
    fake.gate("b")
    fake.status = {"a": "changed", "b": "failed"}
    ids = m.start_all("apply", "schedule")
    assert len(ids) == 2
    # both start before either finishes: parallel
    assert fake.started["a"].wait(5) and fake.started["b"].wait(5)
    assert spy.sent == []
    fake.gates["a"].set()
    fake.gates["b"].set()
    assert spy.done.wait(5)
    assert len(spy.sent) == 1
    _title, body, prio = spy.sent[0]
    assert prio == "high" and "a: changed" in body and "b: failed" in body
    assert [row(sm, i).trigger for i in ids] == ["schedule", "schedule"]


def test_start_many_notifies_once_and_reports_busy(mk):
    make, fake, spy, _, _ = mk
    m = make()
    fake.gate("a")
    fake.gate("b")
    fake.status = {"a": "changed", "b": "changed"}
    held = m.start(RunRequest(kind="plan", device="b", trigger="manual"))
    assert fake.started["b"].wait(5) and held
    reqs = [RunRequest(kind="rollback", device=d, trigger="manual") for d in ("a", "b")]
    ids, busy = m.start_many(reqs)
    assert len(ids) == 1 and busy == ["b"]
    assert fake.started["a"].wait(5)
    fake.gates["a"].set()
    fake.gates["b"].set()
    assert spy.done.wait(5)
    assert len(spy.sent) == 1 and "a: changed" in spy.sent[0][1]


def test_start_many_all_busy_no_notification(mk):
    make, fake, spy, _, _ = mk
    m = make()
    fake.gate("a")
    fake.gate("b")
    fake.status = {"a": "changed", "b": "changed"}
    m.start(RunRequest(kind="plan", device="a", trigger="manual"))
    m.start(RunRequest(kind="plan", device="b", trigger="manual"))
    assert fake.started["a"].wait(5) and fake.started["b"].wait(5)
    ids, busy = m.start_many([RunRequest(kind="rollback", device=d, trigger="manual") for d in ("a", "b")])
    assert ids == [] and busy == ["a", "b"]
    fake.gates["a"].set()
    fake.gates["b"].set()
    m.shutdown(wait=True)
    assert spy.sent == []


def test_start_many_two_devices_one_summary(mk):
    make, fake, spy, _, _ = mk
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    fake.status = {"a": "changed", "b": "changed"}
    ids, busy = m.start_many([RunRequest(kind="rollback", device=d, trigger="manual") for d in ("a", "b")])
    assert len(ids) == 2 and busy == []
    assert spy.done.wait(5)
    assert len(spy.sent) == 1
    assert "a: changed" in spy.sent[0][1] and "b: changed" in spy.sent[0][1]


def test_start_all_plan_does_not_notify(mk):
    make, fake, spy, sm, _ = mk
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    fake.status = {"a": "failed"}
    ids = m.start_all("plan", "schedule")
    drain(sm, ids)
    m.shutdown(wait=True)
    assert [row(sm, i).status for i in ids] == ["failed", "ok"]
    assert spy.sent == []


def test_single_apply_notifies_but_plan_and_backup_do_not(mk):
    make, fake, spy, _sm, _ = mk
    m = make()
    fake.status = {"a": "failed"}
    fake.gate("a").set()
    m.start(req(kind="plan"))
    m.shutdown(wait=True)
    assert spy.sent == []
    m = make()
    m.start(req(kind="backup"))
    m.shutdown(wait=True)
    assert spy.sent == []
    m = make()
    m.start(req(kind="apply"))
    assert spy.done.wait(5)
    assert spy.sent[0][1] == "a: failed"


def test_all_ok_no_notification(mk):
    make, fake, spy, _sm, _ = mk
    m = make()
    fake.gate("a").set()
    m.start(req(kind="restore"))
    assert spy.summarized.wait(5)
    m.shutdown(wait=True)
    assert spy.sent == []


def test_notifier_client_is_closed_after_notifying(mk, tmp_settings):
    # a new httpx.Client per notification batch, never closed, leaks a connection pool
    # on every scheduled run and every drift check
    import httpx

    from sword.notify import Notifier

    sent = threading.Event()
    created: list[Notifier] = []

    class StubSend(Notifier):
        def send(self, title, message, priority):
            sent.set()
            return True

    def factory(config):
        n = StubSend("https://ntfy.example/sword", None, httpx.Client())
        created.append(n)
        return n

    _make, fake, _spy, sm, state = mk
    m = RunManager(lambda: state["config"], object(), object(), sm, tmp_settings, factory)
    try:
        fake.status = {"a": "failed"}
        fake.gate("a").set()
        m.start(req())
        assert sent.wait(5)
    finally:
        m.shutdown(wait=True)
    assert created and all(n.client.is_closed for n in created)


def test_no_notifier_is_fine(mk):
    make, fake, spy, _sm, _ = mk
    m = make(notifier=False)
    fake.status = {"a": "failed"}
    fake.gate("a").set()
    m.start(req())
    m.shutdown(wait=True)
    assert spy.sent == []


async def collect(m, rid):
    return [e async for e in m.subscribe(rid)]


async def test_subscribe_replays_history_then_live_then_ends(mk):
    make, fake, _spy, _sm, _ = mk
    m = make()
    fake.gate("a")
    rid = m.start(req())
    assert await asyncio.to_thread(fake.started["a"].wait, 5)
    task = asyncio.create_task(collect(m, rid))
    await asyncio.sleep(0)
    fake.gates["a"].set()
    events = await asyncio.wait_for(task, 5)
    assert [e.message for e in events] == ["start", "run ok"]


async def test_subscribe_finished_run_replays_and_ends(mk):
    make, fake, _spy, _sm, _ = mk
    m = make()
    fake.gate("a").set()
    rid = m.start(req(kind="plan"))
    first = await asyncio.wait_for(collect(m, rid), 5)
    again = await asyncio.wait_for(collect(m, rid), 5)
    assert [e.message for e in again] == ["start", "run ok"] == [e.message for e in first]


async def test_subscribe_unknown_run_ends(mk):
    make, *_ = mk
    assert await asyncio.wait_for(collect(make(), 999), 5) == []


def test_history_kept_for_last_50_runs(mk):
    make, fake, _spy, _sm, _ = mk
    m = make()
    fake.gate("a").set()
    ids = []
    for _ in range(55):
        rid = m.start(req(kind="plan"))
        ids.append(rid)
        for _ in range(500):
            with m._guard:
                if m._buses[rid].done:
                    break
            threading.Event().wait(0.005)
        else:
            pytest.fail("run did not finish")
    assert len(m._buses) == 50
    assert set(m._buses) == set(ids[5:])
    assert asyncio.run(collect(m, ids[0])) == []
    assert [e.message for e in asyncio.run(collect(m, ids[-1]))] == ["start", "run ok"]


# -- drift checks --------------------------------------------------------------


def seed_drift(sm, device="a"):
    with sm() as s:
        s.add(
            DeviceStatus(
                device=device,
                drift=json.dumps([{"step_id": "disable_pkg:x", "action": "disable_pkg", "target": "x"}]),
                drift_fp="f" * 64,
            )
        )
        s.commit()


@pytest.fixture
def noticed(monkeypatch):
    """Counts finished drift notice passes, so a test can wait for the notice thread."""
    calls = threading.Semaphore(0)
    real = runs_mod.drift.send_notices

    def wrapped(*a, **k):
        try:
            return real(*a, **k)
        finally:
            calls.release()

    monkeypatch.setattr(runs_mod.drift, "send_notices", wrapped)
    return calls


def test_scheduled_check_skips_busy_device(mk):
    make, fake, _spy, sm, _ = mk
    m = make()
    fake.gate("a")
    busy = m.start(req())
    assert fake.started["a"].wait(5)
    fake.gate("b").set()
    skipped: list[str] = []
    ids = m.start_all("check", "schedule", skipped)
    assert len(ids) == 1 and row(sm, ids[0]).device == "b" and row(sm, ids[0]).kind == "check"
    assert skipped == ["a"]
    with sm() as s:
        assert [r.id for r in s.scalars(select(Run).where(Run.device == "a"))] == [busy]
    fake.gates["a"].set()


def test_scheduled_apply_still_waits_for_busy_device(mk):
    make, fake, _spy, sm, _ = mk
    m = make()
    fake.gate("a")
    m.start(req())
    assert fake.started["a"].wait(5)
    fake.gate("b").set()
    ids = m.start_all("apply", "schedule")
    assert len(ids) == 2 and row(sm, ids[0]).device == "a"
    fake.gates["a"].set()
    drain(sm, ids)
    m.shutdown(wait=True)
    assert fake.order.count("a") == 2 and row(sm, ids[0]).status == "ok"


def test_check_sends_drift_notice_once(mk, noticed):
    make, fake, spy, sm, _ = mk
    seed_drift(sm)
    m = make()
    fake.gate("a").set()
    m.start(req(kind="check"))
    assert noticed.acquire(timeout=5)
    m.start(req(kind="check"))
    assert noticed.acquire(timeout=5)
    assert spy.sent == [("a: 1 drifted", "disable_pkg x", "default")]


def test_shutdown_waits_for_drift_notices(mk, noticed, monkeypatch):
    # a notice thread still using the DB after shutdown would race the engine's dispose()
    make, fake, _spy, sm, _ = mk
    seed_drift(sm)
    m = make()
    slow = runs_mod.drift.send_notices

    def delayed(*a, **k):
        time.sleep(0.3)
        return slow(*a, **k)

    monkeypatch.setattr(runs_mod.drift, "send_notices", delayed)
    fake.gate("a").set()
    m.start(req(kind="check"))
    m.shutdown(wait=True)
    assert noticed.acquire(timeout=0)


def test_scheduled_apply_sends_drift_notice(mk, noticed):
    make, fake, spy, sm, _ = mk
    seed_drift(sm)
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    m.start_all("apply", "schedule")
    assert noticed.acquire(timeout=5) and noticed.acquire(timeout=5)
    assert ("a: 1 drifted", "disable_pkg x", "default") in spy.sent


def test_manual_plan_sends_no_notice(mk, noticed):
    make, fake, spy, sm, _ = mk
    seed_drift(sm)
    m = make()
    fake.gate("a").set()
    m.start(req(kind="plan"))
    m.start_all("plan", "schedule")
    m.shutdown(wait=True)
    assert not noticed.acquire(timeout=0.2)
    assert spy.sent == []


def test_manual_apply_sends_no_drift_notice(mk, noticed):
    make, fake, spy, sm, _ = mk
    seed_drift(sm)
    m = make()
    fake.gate("a").set()
    m.start(req(kind="apply"))
    assert spy.summarized.wait(5)
    m.shutdown(wait=True)
    assert not noticed.acquire(timeout=0.2)
    assert spy.sent == []


def test_check_without_notifier_is_fine(mk, noticed):
    make, fake, spy, sm, _ = mk
    seed_drift(sm)
    m = make(notifier=False)
    fake.gate("a").set()
    m.start(req(kind="check"))
    m.shutdown(wait=True)
    assert not noticed.acquire(timeout=0.2)
    assert spy.sent == []


def test_rollback_sends_summary_notification(mk):
    from sword.executor import RollbackSpec

    assert "rollback" in runs_mod.NOTIFY_KINDS
    make, fake, spy, sm, _ = mk
    m = make()
    fake.status = {"a": "failed"}
    fake.gate("a").set()
    rid = m.start(RunRequest(kind="rollback", device="a", trigger="manual", rollback=RollbackSpec("x", "1.0", True)))
    assert spy.done.wait(5)
    assert spy.sent[0][1] == "a: failed"
    assert row(sm, rid).kind == "rollback"


def test_scheduled_check_failure_is_notified(mk, noticed):
    # a failed check records no drift state, so without this a device can fail every night unnoticed
    make, fake, spy, _sm, _ = mk
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    fake.status = {"a": "failed"}
    m.start_all("check", "schedule")
    m.shutdown(wait=True)
    assert spy.sent == [
        ("S.W.O.R.D.: check failed on 1 device(s)", "a: check failed\nSee Activity for the reason.", "high")
    ]


def test_manual_check_failure_is_not_notified(mk, noticed):
    make, fake, spy, _sm, _ = mk
    m = make()
    fake.gate("a").set()
    fake.status = {"a": "failed"}
    m.start(req(kind="check"))
    m.shutdown(wait=True)
    assert spy.sent == []


def test_skipped_scheduled_check_is_logged(mk):
    from sword.db import LogRow

    make, fake, _spy, sm, _ = mk
    m = make()
    fake.gate("a")
    m.start(req())
    assert fake.started["a"].wait(5)
    fake.gate("b").set()
    m.start_all("check", "schedule")
    fake.gates["a"].set()
    m.shutdown(wait=True)
    with sm() as s:
        notes = [r for r in s.scalars(select(LogRow).where(LogRow.run_id.is_(None)))]
    assert [(r.device, r.level) for r in notes] == [("a", "warn")]
    assert "check skipped" in notes[0].message


def test_start_all_survives_one_device_failing_to_start(mk, monkeypatch):
    make, fake, _spy, sm, _ = mk
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    real = m._submit

    def flaky(r, held=False):
        if r.device == "a":
            raise RuntimeError("database is locked")
        return real(r, held)

    monkeypatch.setattr(m, "_submit", flaky)
    ids = m.start_all("apply", "schedule")
    assert [row(sm, i).device for i in ids] == ["b"]


def test_shutdown_cancels_queued_runs_and_marks_them_aborted(mk, monkeypatch):
    make, fake, _spy, sm, _ = mk
    monkeypatch.setattr(runs_mod, "MAX_WORKERS", 1)
    m = make()
    fake.gate("a")
    first = m.start(req("a"))
    assert fake.started["a"].wait(5)
    queued = m.start(req("b"))  # waits for the only worker
    threading.Timer(0.2, fake.gates["a"].set).start()
    m.shutdown(wait=True)
    assert row(sm, first).status == "ok"
    assert row(sm, queued).status == "aborted"
    assert "b" not in fake.order


def test_shutdown_ends_a_scheduled_lock_wait(mk):
    make, fake, _spy, sm, _ = mk
    m = make()
    fake.gate("a")
    m.start(req("a"))
    assert fake.started["a"].wait(5)
    waiting = m.start(req("a", trigger="schedule"))  # would wait up to 30 min for the device
    time.sleep(0.2)
    threading.Timer(0.3, fake.gates["a"].set).start()
    t0 = time.monotonic()
    m.shutdown(wait=True)
    assert time.monotonic() - t0 < 5
    r = row(sm, waiting)
    assert r.status == "failed" and r.summary == "sword is shutting down"


def test_scheduled_partial_check_is_notified(mk, noticed):
    # a partial check could not resolve a release: its drift status is incomplete
    make, fake, spy, _sm, _ = mk
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    fake.status = {"a": "partial"}
    m.start_all("check", "schedule")
    m.shutdown(wait=True)
    assert len(spy.sent) == 1
    assert "a: check incomplete" in spy.sent[0][1]


def _summaries(spy) -> list[tuple]:
    return [s for s in spy.sent if s[0].startswith("S.W.O.R.D.:")]


def _settle(m, sm, ids):
    drain(sm, ids)
    with m._guard:
        waiters = list(m._waiters)
    for t in waiters:
        t.join(5)


def test_scheduled_summary_leaves_out_unreachable(mk):
    make, fake, spy, sm, _ = mk
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    fake.status = {"a": "unreachable", "b": "ok"}
    _settle(m, sm, m.start_all("apply", "schedule"))
    assert _summaries(spy) == []
    fake.status = {"a": "unreachable", "b": "changed"}
    _settle(m, sm, m.start_all("apply", "schedule"))
    assert _summaries(spy) == [("S.W.O.R.D.: 1 changed, 0 failed", "b: changed", "low")]


def test_scheduled_summary_does_not_repeat_the_same_failure(mk):
    make, fake, spy, sm, _ = mk
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    fake.status = {"a": "partial", "b": "ok"}
    _settle(m, sm, m.start_all("apply", "schedule"))
    assert [s[2] for s in _summaries(spy)] == ["high"]
    _settle(m, sm, m.start_all("apply", "schedule"))
    assert len(_summaries(spy)) == 1  # same failure, nothing changed: no repeat
    fake.status = {"a": "partial", "b": "changed"}
    _settle(m, sm, m.start_all("apply", "schedule"))
    assert _summaries(spy)[-1][2] == "low"  # the change is reported, the old failure not as high again
    fake.status = {"a": "ok", "b": "ok"}
    _settle(m, sm, m.start_all("apply", "schedule"))
    fake.status = {"a": "partial", "b": "ok"}
    _settle(m, sm, m.start_all("apply", "schedule"))
    assert _summaries(spy)[-1][2] == "high"  # it came back after a clean run: reported again
    assert len(_summaries(spy)) == 3


def test_manual_apply_summary_always_sent(mk):
    make, fake, spy, sm, _ = mk
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    fake.status = {"a": "failed", "b": "ok"}
    _settle(m, sm, m.start_all("apply", "manual"))
    _settle(m, sm, m.start_all("apply", "manual"))
    assert len(_summaries(spy)) == 2


def test_scheduled_apply_skips_device_with_scheduled_run_pending(mk):
    from sword.db import LogRow

    make, fake, _spy, sm, _ = mk
    m = make()
    fake.gate("a")
    fake.gate("b").set()
    first = m.start_all("apply", "schedule")
    assert fake.started["a"].wait(5)
    drain(sm, [first[1]])
    skipped: list[str] = []
    second = m.start_all("apply", "schedule", busy=skipped)
    assert skipped == ["a"] and len(second) == 1 and row(sm, second[0]).device == "b"
    with sm() as s:
        assert any("previous one has not finished" in r.message for r in s.scalars(select(LogRow)))
    fake.gates["a"].set()
    drain(sm, first + second)
    for _ in range(200):  # the worker drops the mark after the run row is final
        if "a" not in m._scheduled:
            break
        time.sleep(0.01)
    third = m.start_all("apply", "schedule")
    assert len(third) == 2
    drain(sm, third)


def _check_notices(spy) -> list[tuple]:
    return [s for s in spy.sent if s[0].startswith("S.W.O.R.D.: check")]


def test_scheduled_check_does_not_repeat_the_same_failure(mk):
    # the drift check runs every tick: a device stuck partial (release unknown) must not page every time
    make, fake, spy, sm, _ = mk
    m = make()
    fake.gate("a").set()
    fake.gate("b").set()
    fake.status = {"a": "partial", "b": "ok"}
    _settle(m, sm, m.start_all("check", "schedule"))
    assert _check_notices(spy) == [
        (
            "S.W.O.R.D.: check incomplete on 1 device(s)",
            "a: check incomplete (release unknown)\nSee Activity for the reason.",
            "default",
        )
    ]
    _settle(m, sm, m.start_all("check", "schedule"))
    assert len(_check_notices(spy)) == 1  # same state: no repeat
    fake.status = {"a": "partial", "b": "failed"}
    _settle(m, sm, m.start_all("check", "schedule"))
    assert _check_notices(spy)[-1] == (
        "S.W.O.R.D.: check failed on 1 device(s)",
        "b: check failed\nSee Activity for the reason.",
        "high",
    )  # only the new failure, at high priority
    fake.status = {"a": "ok", "b": "failed"}
    _settle(m, sm, m.start_all("check", "schedule"))
    fake.status = {"a": "partial", "b": "failed"}
    _settle(m, sm, m.start_all("check", "schedule"))
    assert _check_notices(spy)[-1][1].startswith("a: check incomplete")  # back after a clean check: reported
    assert len(_check_notices(spy)) == 3


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        (lambda: cfg("c", "b"), "a is no longer configured"),
        (
            lambda: Config(
                profiles={"p": Profile()},
                devices=[
                    Device(name="a", host="10.0.0.9", profile="p"),
                    Device(name="b", host="10.0.0.2", profile="p"),
                ],
            ),
            "a is now 10.0.0.9:5555, was 10.0.0.1:5555",
        ),
    ],
)
def test_queued_run_fails_when_its_device_changed_meanwhile(mk, changed, why):
    make, fake, _spy, sm, state = mk
    m = make()
    fake.gate("a")
    m.start(req())
    assert fake.started["a"].wait(5)
    queued = m.start(req(trigger="schedule"))  # took its config copy now, waits for the lock
    state["config"] = changed()  # renamed (or moved) while queued
    fake.gates["a"].set()
    drain(sm, [queued])
    r = row(sm, queued)
    assert r.status == "failed"
    assert r.summary == f"{why}: device was renamed or changed while queued"
    assert fake.order == ["a"]
    assert not m._lock("a").locked()


def test_queued_run_still_runs_when_other_devices_changed(mk):
    make, fake, _spy, sm, state = mk
    m = make()
    fake.gate("a")
    m.start(req())
    assert fake.started["a"].wait(5)
    queued = m.start(req(trigger="schedule"))
    state["config"] = cfg("a", "z")
    fake.gates["a"].set()
    drain(sm, [queued])
    assert row(sm, queued).status == "ok"
