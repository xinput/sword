"""Executor: one device run end to end (connect, read state, plan, back up, apply, re-read, status)."""

import logging
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy.orm import Session, sessionmaker

from sword import drift
from sword.adb import Adb, FakeAdb, Result, serial
from sword.backup import BackupError, oldest_values, parse_backup, write_backup
from sword.config import Config, Device, Profile
from sword.db import BackupRow, Run, Snapshot, StepRow
from sword.planner import OTA_PACKAGE, Plan, Step, plan, restore_from_backup, restore_from_profile
from sword.settings import Settings
from sword.sources import Release, SourceError, Sources
from sword.state import HOME_CMD, DeviceState, StateError, parse_home, read_state, short_component

CONNECT_TIMEOUT = 120.0
CONNECT_INTERVAL = 2.0
IME_POLLS = 10
IME_INTERVAL = 1.0

log = logging.getLogger(__name__)

Level = Literal["info", "warn", "error"]


@dataclass(frozen=True)
class Event:
    ts: datetime
    device: str
    level: Level
    message: str
    step_id: str | None = None
    status: str | None = None


@dataclass(frozen=True)
class RestoreSpec:
    source: Literal["profile", "backup"]
    backup_path: Path | None
    include_ota: bool = False


@dataclass(frozen=True)
class RunRequest:
    kind: Literal["plan", "check", "apply", "backup", "restore"]
    device: str
    trigger: Literal["schedule", "manual"]
    restore: RestoreSpec | None = None


class _RunFailed(Exception):
    """The run cannot go on; the message is the reason (status `failed` or `unreachable`)."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def _output(r: Result) -> str:
    return "\n".join(p for p in (r.stdout.strip(), r.stderr.strip()) if p)


class _Runner:
    def __init__(
        self,
        req: RunRequest,
        config: Config,
        adb: Adb | FakeAdb,
        sources: Sources,
        session: Session,
        settings: Settings,
        emit: Callable[[Event], None],
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ):
        self.req = req
        self.config = config
        self.adb = adb
        self.sources = sources
        self.session = session
        self.settings = settings
        self._emit = emit
        self.sleep = sleep
        self.clock = clock
        self.device: Device
        self.profile: Profile
        self.serial = ""
        self.run: Run | None = None
        self.seq = 0
        self.statuses: dict[str, str] = {}
        self.changed = 0
        self.failed = 0
        self.skipped = 0
        self.releases: dict[str, Release] = {}
        # device status to store once the run went through: (plan, the state it was made from)
        self.final: tuple[Plan, DeviceState] | None = None

    # -- plumbing -------------------------------------------------------------

    def event(self, level: Level, message: str, step_id: str | None = None, status: str | None = None) -> None:
        ev = Event(datetime.now(UTC), self.req.device, level, message, step_id, status)
        try:
            self._emit(ev)
        except Exception:  # a broken listener must never stop or skew a device run
            log.exception("event listener failed for %s: %s", self.req.device, message)

    def add(self, obj: Any) -> None:
        self.session.add(obj)
        self.session.commit()

    def record(self, step: Step, status: str, output: str = "", duration_ms: int = 0) -> None:
        assert self.run is not None
        self.add(
            StepRow(
                run_id=self.run.id,
                seq=self.seq,
                step_id=step.id,
                action=step.action,
                target=step.target,
                before=step.before,
                after=step.after,
                status=status,
                output=output,
                duration_ms=duration_ms,
            )
        )
        self.seq += 1
        self.statuses[step.id] = status
        if status == "failed":
            self.failed += 1
        elif status == "skipped":
            self.skipped += 1

    def sh(self, *args: str) -> Result:
        return self.adb.shell(self.serial, *args)

    def snapshot(self, state: DeviceState) -> None:
        self.add(
            Snapshot(
                device=self.req.device,
                model=state.model,
                firmware=state.firmware,
                android=state.android,
                abi=state.abi,
                packages={
                    "known": sorted(state.known),
                    "installed": sorted(state.installed),
                    "disabled": sorted(state.disabled),
                },
                app_versions=dict(state.versions),
                settings={f"{ns}/{key}": v for (ns, key), v in state.settings.items()},
                ime=state.default_ime,
                home=state.home,
            )
        )

    # -- phases ---------------------------------------------------------------

    def connect(self) -> None:
        self.event("info", f"connecting to {self.serial}")
        self.adb.connect(self.serial)
        start = self.clock()
        first = True
        while True:
            state = self.adb.get_state(self.serial)
            if state == "device":
                self.event("info", f"connected to {self.serial}")
                return
            if first:
                self.event("info", f'waiting for {self.serial}; accept "Allow network debugging?" on the TV')
                first = False
            if self.clock() - start >= CONNECT_TIMEOUT:
                raise _RunFailed(
                    "unreachable",
                    f"{self.serial} not reachable or not authorised after {int(CONNECT_TIMEOUT)} s (state "
                    f'{state or "none"}); turn on network debugging and accept "Allow network debugging?" on the TV',
                )
            self.sleep(CONNECT_INTERVAL)
            self.adb.connect(self.serial)

    def read(self) -> DeviceState:
        try:
            return read_state(self.adb, self.serial, self.config, self.profile)
        except StateError as e:
            raise _RunFailed("failed", f"cannot read the device state: {e}") from e

    def backup(self) -> None:
        assert self.run is not None
        try:
            path = write_backup(self.adb, self.serial, self.device.name, self.settings.backups_dir)
        except BackupError as e:
            raise _RunFailed("failed", f"backup failed, nothing changed: {e}") from e
        self.add(BackupRow(device=self.req.device, run_id=self.run.id, path=str(path)))
        self.event("info", f"backup written to {path}")

    def resolve_releases(self, state: DeviceState) -> None:
        for app_id in self.profile.apps:
            try:
                self.releases[app_id] = self.sources.resolve(app_id, self.config.apps[app_id], state.abi)
            except SourceError as e:
                step = Step(f"install_apk:{app_id}", "install_apk", app_id, state.versions.get(app_id), None)
                self.record(step, "failed", str(e))
                self.event("error", f"{app_id}: {e}", step.id, "failed")

    def make_plan(self, state: DeviceState) -> Plan:
        spec = self.req.restore
        if spec is None:
            if self.req.kind == "restore":
                raise _RunFailed("failed", "a restore run needs a restore source")
            self.resolve_releases(state)
            return plan(state, self.config, self.profile, self.releases)
        if spec.source == "profile":
            keys = [(s.ns, s.key) for s in self.profile.settings]
            values = oldest_values(self.settings.backups_dir, self.device.name, keys)
            return restore_from_profile(state, self.profile, values, spec.include_ota)
        if spec.backup_path is None:
            raise _RunFailed("failed", "restore from a backup needs a backup file")
        path = Path(spec.backup_path).resolve()
        base = (self.settings.backups_dir / self.device.name).resolve()
        if not path.is_relative_to(base) or not path.is_file():
            raise _RunFailed("failed", f"{spec.backup_path} is not a backup of {self.device.name}")
        return restore_from_backup(state, self.config, parse_backup(path), spec.include_ota)

    # -- steps ----------------------------------------------------------------

    def execute(self, step: Step) -> tuple[bool, str]:
        """Run one step; return (ok, output)."""
        a = step.action
        q = shlex.quote
        if a in ("enable_pkg", "reinstall_pkg") and step.target == OTA_PACKAGE:
            # last line of defence, whatever the planner produced
            spec = self.req.restore
            if spec is None or not spec.include_ota:
                return False, f"{OTA_PACKAGE} is never enabled without include_ota"
        if a == "install_apk":
            return self.install(step)
        if a == "open_playstore":
            pkg = self.config.apps[step.target].package
            r = self.sh("am", "start", "-a", "android.intent.action.VIEW", "-d", q(f"market://details?id={pkg}"))
        elif a == "set_ime":
            return self.set_ime(step)
        elif a == "set_home":
            return self.set_home(step)
        elif a == "disable_pkg":
            r = self.sh("pm", "disable-user", "--user", "0", q(step.target))
        elif a == "uninstall_pkg":
            r = self.sh("pm", "uninstall", "-k", "--user", "0", q(step.target))
        elif a == "enable_pkg":
            r = self.sh("pm", "enable", "--user", "0", q(step.target))
        elif a == "reinstall_pkg":
            r = self.sh("cmd", "package", "install-existing", "--user", "0", q(step.target))
        elif a == "put_setting":
            d = step.data
            r = self.sh("settings", "put", q(d["ns"]), q(d["key"]), q(d["value"]))
        elif a == "delete_setting":
            d = step.data
            r = self.sh("settings", "delete", q(d["ns"]), q(d["key"]))
        else:
            raise ValueError(f"unknown step action {a!r}")
        return r.ok, _output(r)

    def install(self, step: Step) -> tuple[bool, str]:
        release = self.releases[step.target]
        expected = step.data["package"]
        try:
            path = self.sources.fetch_apk(release, step.data.get("extract"))
            info = self.sources.apk_info(path)
        except SourceError as e:
            return False, str(e)
        if info.package != expected:
            return False, f"APK package {info.package} does not match {expected}"
        r = self.adb.install(self.serial, path)
        return r.ok, _output(r)

    def set_ime(self, step: Step) -> tuple[bool, str]:
        prefix = f"{step.data['package']}/"
        ime: str | None = None
        for i in range(IME_POLLS + 1):
            if i:
                self.sleep(IME_INTERVAL)
            r = self.sh("ime", "list", "-a", "-s")
            if r.ok:
                ime = next((ln.strip() for ln in r.stdout.splitlines() if ln.strip().startswith(prefix)), None)
                if ime:
                    break
        if not ime:
            return False, f"no input method of {step.data['package']} after {IME_POLLS} s"
        out: list[str] = []
        for verb in ("enable", "set"):
            r = self.sh("ime", verb, shlex.quote(ime))
            if text := _output(r):
                out.append(text)
            if not r.ok:
                return False, "\n".join(out) or f"ime {verb} {ime} failed"
        return True, "\n".join(out)

    def set_home(self, step: Step) -> tuple[bool, str]:
        activity = step.data["activity"]
        r = self.sh("cmd", "package", "set-home-activity", shlex.quote(activity))
        if not r.ok:
            return False, _output(r)
        back = self.sh(*HOME_CMD.split())
        if not back.ok:
            return False, f"cannot read the launcher back: {_output(back)}"
        home = parse_home(back.stdout)
        if short_component(home) != short_component(activity):
            return False, f"launcher is still {home or 'unknown'}"
        return True, _output(r)

    def apply(self, p: Plan) -> None:
        for step in p.steps:
            blocked = [d for d in step.depends_on if self.statuses.get(d) in ("failed", "skipped")]
            if blocked:
                out = ", ".join(f"depends on {d} ({self.statuses[d]})" for d in blocked)
                self.record(step, "skipped", out)
                self.event("warn", f"{step.id}: skipped, {out}", step.id, "skipped")
                continue
            if step.action == "open_playstore" and self.req.trigger == "schedule":
                # nobody is at the TV for a scheduled run: never pop up the Play Store
                self.record(step, "skipped", "only on manual runs")
                self.event("info", f"{step.id}: skipped, only on manual runs", step.id, "skipped")
                continue
            self.event("info", f"{step.id}: start", step.id)
            t0 = self.clock()
            ok, out = self.execute(step)
            ms = max(0, int((self.clock() - t0) * 1000))
            status = "ok" if ok else "failed"
            self.record(step, status, out, ms)
            if ok and step.action != "open_playstore":
                self.changed += 1
            msg = f"{step.id}: {status}" + (f": {out}" if out and not ok else "")
            self.event("info" if ok else "error", msg, step.id, status)

    # -- run ------------------------------------------------------------------

    def go(self) -> tuple[str, str]:
        try:
            self.device = self.config.device(self.req.device)
        except KeyError as e:
            raise _RunFailed("failed", f"unknown device {self.req.device!r}") from e
        self.profile = self.config.profile_for(self.device)
        self.serial = serial(self.device.host, self.device.port)
        self.connect()
        state = self.read()
        self.snapshot(state)
        if self.req.kind == "backup":
            self.backup()
            return "ok", "backup written"
        p = self.make_plan(state)
        for w in p.warnings:
            self.event("warn", w)
        if self.req.kind in ("plan", "check"):
            # read only: no backup, no step runs; a restore plan is not drift, so it stores no status
            for step in p.steps:
                self.record(step, "planned")
            if self.req.restore is None:
                self.final = (p, state)
            summary = f"{len(p.steps)} planned" + (f", {self.failed} failed" if self.failed else "")
            return ("partial" if self.failed else "ok"), summary
        if self.req.kind not in ("apply", "restore"):
            raise _RunFailed("failed", f"unknown run kind {self.req.kind!r}")
        self.backup()
        self.apply(p)
        try:
            after = self.read()
            self.snapshot(after)
        except _RunFailed as e:
            self.failed += 1
            self.event("error", f"after the run: {e}")
        else:
            if self.req.kind == "apply":
                # re-plan from the state just read: what is still left to do is the device's drift now
                self.final = (plan(after, self.config, self.profile, self.releases), after)
        parts = [f"{self.changed} changed"]
        if self.failed:
            parts.append(f"{self.failed} failed")
        if self.skipped:
            parts.append(f"{self.skipped} skipped")
        status = "partial" if self.failed else "changed" if self.changed else "ok"
        return status, ", ".join(parts)


def _write_status(session_factory: sessionmaker[Session], device: str, write: Callable[[Session], Any]) -> None:
    """Store the device status in its own session; a failure is logged and never changes the run."""
    try:
        with session_factory() as session:
            write(session)
    except Exception:
        log.exception("cannot write the device status of %s", device)


def run_device(
    req: RunRequest,
    config: Config,
    adb: Adb | FakeAdb,
    sources: Sources,
    session_factory: sessionmaker[Session],
    settings: Settings,
    emit: Callable[[Event], None],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    run_id: int | None = None,
) -> str:
    """Run one device end to end and return the final status.

    With `run_id` the existing Run row (already `running`) is reused instead of creating one.
    """
    # the run works on its own copy, so config edits during the run cannot reach it
    config = config.model_copy(deep=True)
    with session_factory() as session:
        run = session.get(Run, run_id) if run_id is not None else None
        if run is None:
            run = Run(trigger=req.trigger, kind=req.kind, device=req.device, status="running")
            session.add(run)
            session.commit()
        runner = _Runner(req, config, adb, sources, session, settings, emit, sleep, clock)
        runner.run = run
        try:
            status, summary = runner.go()
            reason = None
        except _RunFailed as e:
            status, summary = e.status, str(e)
            reason = summary
        except Exception as e:  # noqa: BLE001 -- any crash ends the run as failed, with the reason stored
            session.rollback()
            status, summary = "failed", f"{type(e).__name__}: {e}"
            reason = f"run failed: {summary}"
        rid = run.id
        if status == "unreachable":
            _write_status(session_factory, req.device, lambda s: drift.record_unreachable(s, req.device, rid))
        elif reason is None and runner.final is not None:
            p, state = runner.final
            _write_status(session_factory, req.device, lambda s: drift.record(s, req.device, p, state, rid))
        # finalize the row first; events (guarded in runner.event) come after
        run.status = status
        run.summary = summary
        run.finished_at = datetime.now(UTC)
        session.commit()
        if reason is not None:
            runner.event("error", reason)
        runner.event("info" if status in ("ok", "changed") else "error", f"run {status}: {summary}", status=status)
        return status
