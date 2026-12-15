"""Run manager: per-device locks, a worker pool, live event streams and notifications."""

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from sword import drift
from sword.config import Config
from sword.db import LogRow, Run, abort_running
from sword.executor import Event, RestoreSpec, RunRequest, run_device
from sword.notify import BAD_STATUSES, Notifier, Priority
from sword.settings import Settings

log = logging.getLogger(__name__)

SCHEDULE_LOCK_TIMEOUT = 1800.0  # a scheduled run waits this long for a busy device
HISTORY_RUNS = 50  # runs whose event history stays in memory
MAX_WORKERS = 32
NOTIFY_KINDS = ("apply", "restore", "rollback")  # kinds with the v1 summary notification


class RunBusy(Exception):
    pass


class _Bus:
    """Event history of one run plus the queues of its live subscribers."""

    def __init__(self) -> None:
        self.history: list[Event] = []
        self.subs: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[Event | None]]] = []
        self.done = False


class RunManager:
    def __init__(
        self,
        get_config: Callable[[], Config],
        adb: Any,
        sources: Any,
        session_factory: sessionmaker[Session],
        settings: Settings,
        notifier_factory: Callable[[Config], Notifier | None],
    ):
        self.get_config = get_config
        self.adb = adb
        self.sources = sources
        self.session_factory = session_factory
        self.settings = settings
        self.notifier_factory = notifier_factory
        self._pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="sword-run")
        self._stopping = threading.Event()  # set by shutdown: queued runs never start, lock waits give up
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._active: dict[str, int] = {}
        self._buses: OrderedDict[int, _Bus] = OrderedDict()
        # run id -> RestoreSpec of restore plan/apply runs, so the run page can offer "Apply this restore".
        # In memory only (like the event history): lost on restart, then the run page shows no apply form.
        self._restores: OrderedDict[int, RestoreSpec] = OrderedDict()
        # notification waiters; shutdown(wait=True) joins them so none touches the DB after the engine is disposed
        self._waiters: list[threading.Thread] = []
        # (device, status) of the failures the last scheduled apply summary reported, so the same ones are not
        # sent again every night (in memory: after a restart they are reported once more)
        self._last_scheduled_bad: frozenset[tuple[str, str]] = frozenset()
        # (device, status) of the failed or partial scheduled checks already reported, so a device that stays in
        # the same state is not reported again on every drift tick (in memory, like the above)
        self._last_check_bad: frozenset[tuple[str, str]] = frozenset()
        # devices with a scheduled (non-check) run queued, waiting for the lock or running: the next scheduled
        # run skips them instead of piling up behind the device lock
        self._scheduled: set[str] = set()

    # -- lifecycle ------------------------------------------------------------

    def startup(self) -> int:
        """Mark runs left `running` by a previous process as aborted; return how many."""
        with self.session_factory() as session:
            return abort_running(session)

    def shutdown(self, wait: bool = False) -> None:
        """Stop taking runs. Queued runs are cancelled; runs already on a device finish (with `wait`, awaited)."""
        self._stopping.set()
        self._pool.shutdown(wait=wait, cancel_futures=True)
        if wait:
            with self._guard:
                waiters = list(self._waiters)
            for t in waiters:
                t.join()
            # every started run has finished, so a row still `running` belongs to a cancelled one
            try:
                with self.session_factory() as session:
                    abort_running(session)
            except Exception:
                log.exception("cannot mark cancelled runs as aborted")

    def _spawn(self, target: Callable[..., None], *args: Any) -> None:
        t = threading.Thread(target=target, args=args, daemon=True)
        with self._guard:
            self._waiters = [w for w in self._waiters if w.is_alive()]
            self._waiters.append(t)
        t.start()

    # -- starting runs --------------------------------------------------------

    def _lock(self, device: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(device, threading.Lock())

    @contextmanager
    def device_lock(self, device: str) -> Iterator[bool]:
        """Take the device lock without waiting: yield True while held (released on exit), False when busy."""
        lock = self._lock(device)
        if not lock.acquire(blocking=False):
            yield False
            return
        try:
            yield True
        finally:
            lock.release()

    def active(self) -> dict[str, int]:
        with self._guard:
            return dict(self._active)

    def restore_spec(self, run_id: int) -> RestoreSpec | None:
        with self._guard:
            return self._restores.get(run_id)

    def start(self, req: RunRequest) -> int:
        """Start one run and return its id. A manual run on a busy device raises RunBusy."""
        run_id, future = self._submit(req)
        if req.kind in NOTIFY_KINDS:
            self._spawn(self._notify, [future], req.kind)
        if req.kind == "check":
            self._spawn(self._notify_drift, [future], req.trigger == "schedule")
        return run_id

    def start_many(self, reqs: list[RunRequest]) -> tuple[list[int], list[str]]:
        """Start several runs with one notification for the batch.

        Returns (started run ids, names of devices skipped because a run is active on them).
        """
        ids: list[int] = []
        busy: list[str] = []
        futures: list[Future[tuple[str, str]]] = []
        for req in reqs:
            try:
                run_id, future = self._submit(req)
            except RunBusy:
                busy.append(req.device)
                continue
            ids.append(run_id)
            futures.append(future)
        kinds = {r.kind for r in reqs}
        if futures and len(kinds) == 1 and (kind := kinds.pop()) in NOTIFY_KINDS:
            self._spawn(self._notify, futures, kind)
        return ids, busy

    def start_all(self, kind: str, trigger: str, busy: list[str] | None = None) -> list[int]:
        """Start one run per configured device, in parallel; one notification when all are done.

        A check skips a busy device (no run row, a log entry); a scheduled apply waits for it, unless an earlier
        scheduled run of the device is still queued or running (then it is skipped like a check); a manual run
        skips it. Skipped devices are appended to `busy` when given. A device whose run cannot be started never holds back
        the others.
        """
        config = self.get_config()
        ids: list[int] = []
        futures: list[Future[tuple[str, str]]] = []
        for device in config.devices:
            req = RunRequest(kind=kind, device=device.name, trigger=trigger)  # type: ignore[arg-type]
            held = False
            if kind == "check":
                if not self._lock(device.name).acquire(blocking=False):
                    self._note("warn", device.name, f"{trigger} check skipped: a run is active on {device.name}")
                    if busy is not None:
                        busy.append(device.name)
                    continue
                held = True
            elif trigger == "schedule":
                with self._guard:
                    pending = device.name in self._scheduled
                    self._scheduled.add(device.name)
                if pending:
                    self._note("warn", device.name, f"scheduled {kind} skipped: the previous one has not finished")
                    if busy is not None:
                        busy.append(device.name)
                    continue
            try:
                run_id, future = self._submit(req, held)
            except RunBusy as e:
                log.warning("%s", e)
                self._unschedule(req)
                if busy is not None:
                    busy.append(device.name)
                continue
            except Exception:
                log.exception("cannot start the %s run on %s", kind, device.name)
                self._unschedule(req)
                continue
            ids.append(run_id)
            futures.append(future)
        if kind in NOTIFY_KINDS and futures:
            self._spawn(self._notify, futures, kind, trigger == "schedule")
        if (kind == "check" or (kind == "apply" and trigger == "schedule")) and futures:
            self._spawn(self._notify_drift, futures, kind == "check" and trigger == "schedule")
        return ids

    def _unschedule(self, req: RunRequest) -> None:
        if req.trigger == "schedule" and req.kind != "check":
            with self._guard:
                self._scheduled.discard(req.device)

    def _note(self, level: str, device: str, message: str) -> None:
        """A log entry outside any run, shown on the logs page (Python's log alone is easy to miss)."""
        log.warning("%s", message)
        try:
            with self.session_factory() as session:
                session.add(LogRow(ts=datetime.now(UTC), level=level, run_id=None, device=device, message=message))
                session.commit()
        except Exception:
            log.exception("cannot write log row for %s", device)

    def _submit(self, req: RunRequest, held: bool = False) -> tuple[int, Future[tuple[str, str]]]:
        """Create the run row and queue the run. With `held` the caller already holds the device lock."""
        lock = self._lock(req.device)
        if not held and req.trigger == "manual":
            if not lock.acquire(blocking=False):
                raise RunBusy(f"a run is already active on {req.device}")
            held = True
        try:
            with self.session_factory() as session:
                run = Run(trigger=req.trigger, kind=req.kind, device=req.device, status="running")
                session.add(run)
                session.commit()
                run_id = run.id
            config = self.get_config().model_copy(deep=True)
            with self._guard:
                self._buses[run_id] = _Bus()
                while len(self._buses) > HISTORY_RUNS:
                    oldest = next(iter(self._buses))
                    if not self._buses[oldest].done:
                        break
                    del self._buses[oldest]
                    self._restores.pop(oldest, None)
                if req.restore is not None:
                    self._restores[run_id] = req.restore
            return run_id, self._pool.submit(self._work, run_id, req, config, lock, held)
        except BaseException:
            if held:
                lock.release()
            raise

    # -- worker ---------------------------------------------------------------

    def _work(self, run_id: int, req: RunRequest, config: Config, lock: threading.Lock, held: bool) -> tuple[str, str]:
        """Run in a pool thread; never raises. Returns (device, final status)."""
        status = "failed"
        try:
            waited = not held
            if not held:
                held = self._wait_for(lock)
            if not held:
                reason = "sword is shutting down" if self._stopping.is_set() else "lock timeout"
                status = self._fail(run_id, req, reason)
                return req.device, status
            if waited and (changed := self._device_changed(req.device, config)):
                lock.release()
                status = self._fail(run_id, req, f"{changed}: device was renamed or changed while queued")
                return req.device, status
            with self._guard:
                self._active[req.device] = run_id
            try:
                status = run_device(
                    req,
                    config,
                    self.adb,
                    self.sources,
                    self.session_factory,
                    self.settings,
                    lambda ev: self._emit(run_id, ev),
                    run_id=run_id,
                )
            finally:
                with self._guard:
                    self._active.pop(req.device, None)
                lock.release()
        except Exception:
            log.exception("run %s on %s crashed", run_id, req.device)
            status = self._fail(run_id, req, "run crashed")
        finally:
            self._unschedule(req)
            self._finish(run_id)
        return req.device, status

    def _device_changed(self, name: str, config: Config) -> str | None:
        """Why the run's config copy no longer matches the current config for `name`; None when it still does.

        A run that waited for the device lock took its copy at submit time; a rename or a new host or port saved
        meanwhile would otherwise run it under the old name or against the old address.
        """
        try:
            current = self.get_config()
        except Exception:
            log.exception("cannot read the current config for %s", name)
            return None
        if current is None:  # the config became invalid: nothing to compare with
            return None
        try:
            old = config.device(name)
        except KeyError:
            return None  # run_device reports an unknown device itself
        try:
            new = current.device(name)
        except KeyError:
            return f"{name} is no longer configured"
        if (new.host, new.port) != (old.host, old.port):
            return f"{name} is now {new.host}:{new.port}, was {old.host}:{old.port}"
        return None

    def _wait_for(self, lock: threading.Lock) -> bool:
        """Wait up to SCHEDULE_LOCK_TIMEOUT for a busy device; give up at once when shutting down."""
        deadline = time.monotonic() + SCHEDULE_LOCK_TIMEOUT
        while not self._stopping.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            if lock.acquire(timeout=min(1.0, left)):
                if not self._stopping.is_set():
                    return True
                lock.release()  # shutdown began while waiting: do not start on the device now
        return False

    def _fail(self, run_id: int, req: RunRequest, reason: str) -> str:
        try:
            with self.session_factory() as session:
                run = session.get(Run, run_id)
                if run is not None and run.status == "running":
                    run.status = "failed"
                    run.summary = reason
                    run.finished_at = datetime.now(UTC)
                    session.commit()
        except Exception:
            log.exception("cannot record failure of run %s", run_id)
        self._emit(run_id, Event(datetime.now(UTC), req.device, "error", reason, status="failed"))
        return "failed"

    def _notify(self, futures: list[Future[tuple[str, str]]], kind: str, scheduled: bool = False) -> None:
        """Send the summary of a batch.

        A scheduled batch leaves out unreachable devices (the drift notices report those once, when they go away
        and come back) and does not repeat failures the previous scheduled summary already reported.
        """
        try:
            results = dict(_finished(futures))
            summary_priority: Priority | None = None
            if scheduled:
                results = {d: st for d, st in results.items() if st != "unreachable"}
                bad = frozenset((d, st) for d, st in results.items() if st in BAD_STATUSES)
                with self._guard:
                    repeated, self._last_scheduled_bad = bad and bad == self._last_scheduled_bad, bad
                if repeated:
                    if not any(st == "changed" for st in results.values()):
                        return  # nothing new: the same failures as last time, nothing changed
                    summary_priority = "low"  # report the changes; the failures were already reported
            notifier = self.notifier_factory(self.get_config())
            if notifier is None:
                return
            with closing(notifier):
                summary = notifier.summarize(results)
                if summary is not None:
                    title, body, priority = summary
                    notifier.send(title, body, summary_priority or priority)
        except Exception:
            log.exception("notification failed")

    def _notify_drift(self, futures: list[Future[tuple[str, str]]], report_failed: bool = False) -> None:
        """Send the drift notices of each device once the runs are done (check runs, scheduled applies).

        With `report_failed` (scheduled checks) a check that failed is also reported: it records no drift state,
        so the drift notices alone would say nothing, night after night. So is a partial check (a release that
        could not be resolved), whose drift status keeps that app's previous entries. A device is reported when
        it enters such a state, not again while it stays in it; a partial-only report is not high priority.
        """
        try:
            results = _finished(futures)
            devices = [device for device, _ in results]
            # a partial check could not resolve some releases: its drift status is incomplete, so say so
            failed = [(d, st) for d, st in results if st in ("failed", "partial")] if report_failed else []
            if report_failed:
                failed = self._new_check_failures(devices, failed)
            config = self.get_config()
            notifier = self.notifier_factory(config)
        except Exception:
            log.exception("drift notification failed")
            return
        if notifier is None:
            return
        with closing(notifier):
            for device in devices:
                try:
                    with self.session_factory() as session:
                        drift.send_notices(session, device, notifier, config.notify_updates)
                except Exception:  # one device's failure must not hold back the others
                    log.exception("drift notification of %s failed", device)
            if failed:
                any_failed = any(st == "failed" for _, st in failed)
                try:
                    notifier.send(
                        f"S.W.O.R.D.: check {'failed' if any_failed else 'incomplete'} on {len(failed)} device(s)",
                        "\n".join(
                            f"{d}: check failed" if st == "failed" else f"{d}: check incomplete (release unknown)"
                            for d, st in failed
                        )
                        + "\nSee Activity for the reason.",
                        "high" if any_failed else "default",
                    )
                except Exception:
                    log.exception("failed-check notification failed")

    def _new_check_failures(self, devices: list[str], failed: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """The (device, status) pairs of `failed` not reported by an earlier scheduled check; remember them.

        A device without a result this time (skipped while busy) keeps its earlier entry, so it is not reported
        again when its next check fails the same way.
        """
        checked = set(devices)
        with self._guard:
            last = self._last_check_bad
            self._last_check_bad = frozenset(failed) | frozenset(p for p in last if p[0] not in checked)
        return [p for p in failed if p not in last]

    # -- event bus ------------------------------------------------------------

    def _log(self, run_id: int, ev: Event) -> None:
        """Persist the event as a LogRow; a failure here must never break or slow down a run."""
        try:
            with self.session_factory() as session:
                session.add(LogRow(ts=ev.ts, level=ev.level, run_id=run_id, device=ev.device, message=ev.message))
                session.commit()
        except Exception:
            log.exception("cannot write log row of run %s", run_id)

    def _emit(self, run_id: int, ev: Event) -> None:
        self._log(run_id, ev)
        with self._guard:
            bus = self._buses.get(run_id)
            if bus is None:
                return
            bus.history.append(ev)
            subs = list(bus.subs)
        for loop, q in subs:
            self._push(loop, q, ev)

    def _finish(self, run_id: int) -> None:
        with self._guard:
            bus = self._buses.get(run_id)
            if bus is None:
                return
            bus.done = True
            subs, bus.subs = bus.subs, []
        for loop, q in subs:
            self._push(loop, q, None)

    @staticmethod
    def _push(loop: asyncio.AbstractEventLoop, q: asyncio.Queue[Event | None], item: Event | None) -> None:
        try:
            loop.call_soon_threadsafe(q.put_nowait, item)
        except RuntimeError:  # the subscriber's loop is closed
            pass

    async def subscribe(self, run_id: int) -> AsyncIterator[Event]:
        """Replay the run's events so far, then follow it live until it ends."""
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[Event | None] = asyncio.Queue()
        sub = (loop, q)
        with self._guard:
            bus = self._buses.get(run_id)
            if bus is None:
                return
            history = list(bus.history)
            live = not bus.done
            if live:
                bus.subs.append(sub)
        try:
            for ev in history:
                yield ev
            while live:
                item = await q.get()
                if item is None:
                    return
                yield item
        finally:
            with self._guard:
                if sub in bus.subs:
                    bus.subs.remove(sub)


def _finished(futures: list[Future[tuple[str, str]]]) -> list[tuple[str, str]]:
    """Results of the runs that ran; a run cancelled by shutdown has none."""
    out = []
    for f in futures:
        try:
            out.append(f.result())
        except CancelledError:
            continue
    return out
