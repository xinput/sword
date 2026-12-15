"""Executor: one device run end to end (connect, read state, plan, back up, apply, re-read, status)."""

import dataclasses
import logging
import re
import shlex
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy.orm import Session, sessionmaker

from sword import drift
from sword.adb import Adb, FakeAdb, Result, serial
from sword.backup import BackupError, list_backups, oldest_values, parse_backup, write_backup
from sword.config import App, Config, Device, PlaystoreSource, Profile, is_protected
from sword.db import BackupRow, Run, Snapshot, StepRow
from sword.planner import OTA_PACKAGE, Plan, Step, plan, restore_from_backup, restore_from_profile
from sword.settings import Settings
from sword.sources import CACHE_SCHEME, Release, SourceError, Sources
from sword.sources.models import tag_version
from sword.state import (
    HOME_CMD,
    DeviceState,
    StateError,
    parse_home,
    parse_packages,
    read_state,
    short_component,
)

CONNECT_TIMEOUT = 120.0
CONNECT_INTERVAL = 2.0
# one `adb connect` / `get-state` call: a host that does not answer must not eat the whole CONNECT_TIMEOUT
CONNECT_CALL_TIMEOUT = 10.0
# a transport `offline` this long is stale (the TV rebooted or changed network): drop it so connect starts afresh
OFFLINE_GRACE = 6.0
IME_POLLS = 10
IME_INTERVAL = 1.0
# Android's answer to `install -r -d` of an older release build; only this one may lead to an uninstall
DOWNGRADE_REFUSED = re.compile(r"\bINSTALL_FAILED_VERSION_DOWNGRADE\b")
# pulling the installed APK to read its signer (rollback with data loss only)
PULL_TIMEOUT = 300.0
DOWNGRADE_MESSAGE = "Android refused the downgrade. Retry with 'allow data loss' (app settings and logins are lost)."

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


# a rollback target naming a GitHub history release by tag: each device matches the asset for its own ABI
TAG_TARGET = "tag:"


@dataclass(frozen=True)
class RollbackSpec:
    app_id: str
    target: str  # a cached versionName, `tag:<tag>` of a GitHub history release, or (older form) an asset URL
    allow_data_loss: bool
    # the uninstall + install path skips Android's same-signer check: a different signer is refused unless allowed
    allow_signer_change: bool = False


@dataclass(frozen=True)
class RunRequest:
    kind: Literal["plan", "check", "apply", "backup", "restore", "rollback"]
    device: str
    trigger: Literal["schedule", "manual"]
    restore: RestoreSpec | None = None
    rollback: RollbackSpec | None = None


class _RunFailed(Exception):
    """The run cannot go on; the message is the reason (status `failed` or `unreachable`)."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def _output(r: Result) -> str:
    return "\n".join(p for p in (r.stdout.strip(), r.stderr.strip()) if p)


def _is_url(target: str) -> bool:
    return target.startswith(("https://", "http://"))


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
        self.abi = ""
        # a rollback step changed the device (enable, uninstall): a failure after it still re-reads the device
        self.touched = False
        self.run: Run | None = None
        self.seq = 0
        self.statuses: dict[str, str] = {}
        self.changed = 0
        self.failed = 0
        self.skipped = 0
        self.releases: dict[str, Release] = {}
        # app ids whose release could not be resolved: the drift status keeps their previous install entries
        self.unresolved: set[str] = set()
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
        self.adb.connect(self.serial, timeout=CONNECT_CALL_TIMEOUT)
        start = self.clock()
        first = True
        offline_since: float | None = None
        while True:
            state = self.adb.get_state(self.serial, timeout=CONNECT_CALL_TIMEOUT)
            if state == "device":
                self.event("info", f"connected to {self.serial}")
                return
            if state != "offline":
                offline_since = None
            elif offline_since is None:
                offline_since = self.clock()
            elif self.clock() - offline_since >= OFFLINE_GRACE:
                # `adb connect` answers "already connected" for a stale offline transport and never reconnects
                self.event("info", f"{self.serial} stays offline; dropping the stale connection")
                self.adb.disconnect(self.serial, timeout=CONNECT_CALL_TIMEOUT)
                offline_since = None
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
            self.adb.connect(self.serial, timeout=CONNECT_CALL_TIMEOUT)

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

    def resolve_releases(self, state: DeviceState, record_failures: bool = True) -> None:
        for app_id in self.profile.apps:
            app = self.config.apps[app_id]
            try:
                release = self.sources.resolve(app_id, app, state.abi)
                if not isinstance(app.source, PlaystoreSource) and release.version in app.skip:
                    # blocked: the newest unblocked version instead, for a missing app and an installed one alike
                    # (an installed blocked version moves on to a newer unblocked build); the planner never
                    # installs it over a newer installed version. With none it warns and adds no step
                    blocked = dataclasses.replace(release, blocked=True)
                    release = self.sources.resolve_unblocked(app_id, app, state.abi) or blocked
                self.releases[app_id] = release
            except (SourceError, OSError) as e:
                self.unresolved.add(app_id)
                if not record_failures:
                    self.event("warn", f"{app_id}: {e}")
                    continue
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
            if self.profile.settings and not list_backups(self.settings.backups_dir, self.device.name):
                # with no backup the original values are unknown, and a missing value means "delete it":
                # restoring would wipe every profile setting off the device
                raise _RunFailed("failed", f"no backup of {self.device.name} to restore profile defaults from")
            keys = [(s.ns, s.key) for s in self.profile.settings]
            ime_key = ("secure", "default_input_method")
            values = oldest_values(self.settings.backups_dir, self.device.name, [*keys, ime_key])
            ime = values[ime_key] if ime_key in keys else values.pop(ime_key)
            # HOME and keyboard as they were before sword: from the oldest backup, like the settings
            backups = list_backups(self.settings.backups_dir, self.device.name)
            home = parse_backup(backups[-1]).home if backups else None
            return restore_from_profile(state, self.profile, values, spec.include_ota, home=home, ime=ime)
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
        elif a == "grant_perm":
            d = step.data
            r = self.sh("pm", "grant", q(d["package"]), q(d["permission"]))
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
        except (SourceError, OSError) as e:
            return False, str(e)
        if info.package != expected:
            return False, f"APK package {info.package} does not match {expected}"
        # the downloaded file is checked, not the resolved release: a URL that now serves another version, or a
        # staging file replaced meanwhile, must not install something the plan never chose
        if release.version is not None and info.version_name != release.version:
            return False, f"APK version {info.version_name} does not match the resolved release {release.version}"
        if (
            release.version_code is not None
            and info.version_code is not None
            and info.version_code != release.version_code
        ):
            # a rebuild under the same versionName: an older build would be "updated" again on every apply
            return False, (
                f"APK versionCode {info.version_code} does not match the resolved release "
                f"{release.version} ({release.version_code})"
            )
        app = self.config.apps.get(step.target)
        if app is not None and info.version_name in app.skip:
            return False, f"{info.version_name} is blocked; not installing it"
        notes = []
        if step.before is not None:
            # an update kills the running app mid-write; SmartTube and others lose their settings that way
            stop = self.sh("am", "force-stop", shlex.quote(expected))
            if not stop.ok:
                notes.append(f"force-stop {expected} failed: {_output(stop) or 'no output'}")
        r = self.adb.install(self.serial, path)
        if r.ok:
            # only an APK Android accepted goes into the cache: a rejected one (another signer, ...) must never
            # become a rollback target or the recorded signer of the app
            self.store(step.target, path, release.url)
        return r.ok, "\n".join([*notes, _output(r)]).strip()

    def stored(self, app_id: str, path: Path, url: str | None) -> None:
        """`store` for a rollback target that came from a download (a cached target has no URL)."""
        if url is not None:
            self.store(app_id, path, url)

    def store(self, app_id: str, path: Path, url: str) -> None:
        """Keep a checked APK in the cache; best effort, a failure never fails the step."""
        if url.startswith(CACHE_SCHEME):
            return  # already a cache file: storing it again would drop the real source URL
        try:
            self.sources.store(app_id, self.abi, path, url)
        except Exception:
            log.exception("cannot store the APK of %s in the cache", app_id)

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

    # -- rollback -------------------------------------------------------------

    def rollback_app(self) -> tuple[RollbackSpec, App]:
        """The app to roll back; refused (before connecting) for Play Store apps and protected packages."""
        spec = self.req.rollback
        if spec is None:
            raise _RunFailed("failed", "a rollback run needs a rollback target")
        if self.req.trigger != "manual":
            raise _RunFailed("failed", "a rollback run is manual only")
        app = self.config.apps.get(spec.app_id)
        if app is None:
            raise _RunFailed("failed", f"unknown app {spec.app_id!r}")
        if isinstance(app.source, PlaystoreSource):
            raise _RunFailed("failed", f"{app.name} is a Play Store app and cannot be rolled back")
        if app.package == OTA_PACKAGE or is_protected(app.package, self.config):
            raise _RunFailed("failed", f"{app.name} ({app.package}) is protected and cannot be rolled back")
        return spec, app

    def rollback_url(self, spec: RollbackSpec, app: App) -> str | None:
        """Asset URL of a history target for this device's ABI (`tag:`, or a URL as is); None for a cached version."""
        if _is_url(spec.target):
            return spec.target
        if not spec.target.startswith(TAG_TARGET):
            return None
        tag = spec.target.removeprefix(TAG_TARGET)
        entry = next((h for h in self.sources.history(spec.app_id, app, self.abi) if h.tag == tag), None)
        if entry is None:
            raise SourceError(f"{app.name} release {tag} has no asset for {self.abi}")
        return entry.url

    def rollback_apk(self, spec: RollbackSpec, app: App) -> tuple[Path, str | None]:
        """Fetch the target APK and its source URL: a cached version, else the history release asset for this
        device's ABI (downloaded with `extract`)."""
        extract = getattr(app.source, "extract", None)
        url = self.rollback_url(spec, app)
        if url is not None:
            return self.sources.fetch_apk(Release(spec.app_id, None, url, None, abi=self.abi), extract), url
        entry = self.sources.cache.get(spec.app_id, spec.target, self.abi)
        if entry is None:
            # cached for another ABI only (the form lists the first device's cache): the GitHub release of that
            # version, with the asset for this device's ABI
            url = self.history_url(spec, app)
            if url is None:
                raise SourceError(f"{app.name} {spec.target} is not in the APK cache for {self.abi}")
            return self.sources.fetch_apk(Release(spec.app_id, spec.target, url, None, abi=self.abi), extract), url
        cache_url = f"{CACHE_SCHEME}{spec.app_id}/{entry.version}/{entry.abi}"
        release = Release(spec.app_id, entry.version, cache_url, None, abi=self.abi)
        return self.sources.fetch_apk(release, extract), None

    def history_url(self, spec: RollbackSpec, app: App) -> str | None:
        """Asset URL for this device's ABI of the GitHub history release of versionName `spec.target`, if any."""
        if isinstance(app.source, PlaystoreSource) or not hasattr(app.source, "github"):
            return None
        try:
            history = self.sources.history(spec.app_id, app, self.abi)
        except SourceError as e:
            log.warning("no release history of %s: %s", spec.app_id, e)
            return None
        # the asset's versionName when known, else the tag as one (v1.2.3 -> 1.2.3)
        for h in history:
            if (h.version or h.cached_version) == spec.target:
                return h.url
        for h in history:
            if h.version is None and h.cached_version is None and tag_version(h.tag) == spec.target:
                return h.url
        return None

    def signer_change(self, spec: RollbackSpec, app: App, current: str | None, signer: str | None) -> str | None:
        """Why the uninstall + install may not go on: the target is signed by someone else than the installed app.

        Android's same-signer check only guards an install over the app; after an uninstall nothing does. The
        installed app's signer is the one recorded in the APK cache for exactly the installed version, else the
        one read from the installed APK on the device. Unknown either way: refused unless a signer change is
        allowed.
        """
        if spec.allow_signer_change or signer is None:
            return None
        cache = getattr(self.sources, "cache", None)
        try:
            known = cache.signer(spec.app_id, current) if hasattr(cache, "signer") and current is not None else None
        except Exception:
            log.exception("cannot read the recorded signer of %s", spec.app_id)
            known = None
        if known is None:
            known = self.installed_signer(app.package)
        if known is None:
            return (
                f"cannot tell who signed the installed {app.name} {current or ''}".rstrip()
                + " (not in the APK cache, and its APK cannot be read from the device); refusing to uninstall it "
                "for an APK that may come from another signer. Allow a signer change to go on anyway."
            )
        if known == signer:
            return None
        return (
            f"the APK is signed by a different certificate ({signer[:16]}…) than the installed app ({known[:16]}…); "
            "refusing to uninstall it for an APK from another signer. Allow a signer change to go on anyway."
        )

    def installed_signer(self, pkg: str) -> str | None:
        """Signer of the APK of `pkg` installed on the device (pulled and read); None when that fails."""
        r = self.sh("pm", "path", shlex.quote(pkg))
        if not r.ok:
            return None
        paths = [
            ln.strip().removeprefix("package:") for ln in r.stdout.splitlines() if ln.strip().startswith("package:")
        ]
        remote = next((p for p in paths if p.endswith("/base.apk")), paths[0] if paths else None)
        if not remote:
            return None
        try:
            with tempfile.TemporaryDirectory(prefix="sword-signer-") as tmp:
                local = Path(tmp) / "base.apk"
                pulled = self.adb.pull(self.serial, remote, local, timeout=PULL_TIMEOUT)
                if not pulled.ok or not local.is_file():
                    return None
                return self.sources.apk_info(local).signer
        except (SourceError, OSError) as e:
            log.warning("cannot read the signer of the installed %s: %s", pkg, e)
            return None

    def rollback_checks(self, spec: RollbackSpec, app: App, state: DeviceState) -> None:
        """Refusals that need the device state; they run before the backup, so nothing is written or changed."""
        pkg = app.package
        r = self.sh("pm", "list", "packages", "-s", shlex.quote(pkg))
        if not r.ok:
            raise _RunFailed("failed", f"cannot check whether {pkg} is a system package: {_output(r)}")
        if pkg in parse_packages(r.stdout):
            raise _RunFailed("failed", f"{app.name} ({pkg}) is a system package and cannot be rolled back")
        current = state.versions.get(spec.app_id) if pkg in state.installed else None
        if current is not None and spec.target == current:
            raise _RunFailed("failed", f"{app.name} {current} is already installed")
        if current is None:
            raise _RunFailed("failed", f"{app.name} is not installed; an apply installs it")

    def still_installed(self, pkg: str) -> bool | None:
        """Whether `pkg` is installed according to `pm list packages`; None when that cannot be read."""
        r = self.sh("pm", "list", "packages", shlex.quote(pkg))
        return pkg in parse_packages(r.stdout) if r.ok else None

    def keep_home(self, spec: RollbackSpec, state: DeviceState) -> None:
        """Re-enable the stock launcher before the profile's launcher app is uninstalled: the TV keeps a HOME.

        It is not disabled again here; the next apply does that after the HOME readback.
        """
        launcher = self.profile.launcher
        if launcher is None or launcher.app != spec.app_id or not launcher.replaces:
            return
        stock = launcher.replaces
        if stock not in state.disabled:
            return
        step = Step(f"enable_pkg:{stock}", "enable_pkg", stock, "disabled", "enabled")
        self.event("info", f"{step.id}: start", step.id)
        t0 = self.clock()
        r = self.sh("pm", "enable", "--user", "0", shlex.quote(stock))
        if not r.ok:
            # without a HOME to fall back to, the launcher app is never uninstalled
            raise self.fail_step(step, _output(r) or f"pm enable {stock} failed", self.ms_since(t0))
        self.touched = True
        self.ok_step(step, _output(r), self.ms_since(t0))

    def fail_step(self, step: Step, out: str, ms: int = 0, summary: str | None = None) -> _RunFailed:
        """Record `step` as failed; the returned error ends the run with `summary` (default: the output)."""
        self.record(step, "failed", out, ms)
        self.event("error", f"{step.id}: failed: {out}", step.id, "failed")
        return _RunFailed("failed", summary or out)

    def ok_step(self, step: Step, out: str, ms: int = 0) -> None:
        self.record(step, "ok", out, ms)
        self.changed += 1
        self.event("info", f"{step.id}: ok", step.id, "ok")

    def ms_since(self, t0: float) -> int:
        return max(0, int((self.clock() - t0) * 1000))

    def rollback(self, spec: RollbackSpec, app: App, state: DeviceState) -> None:
        """Install the target over the app (`-d`); uninstall first only if Android refuses and the user allowed it."""
        pkg = app.package
        current = state.versions.get(spec.app_id) if pkg in state.installed else None
        step = Step(f"install_apk:{spec.app_id}", "install_apk", spec.app_id, current, None)
        try:
            path, url = self.rollback_apk(spec, app)
            info = self.sources.apk_info(path)
        except (SourceError, OSError) as e:
            raise self.fail_step(step, str(e)) from e
        step = dataclasses.replace(step, after=info.version_name)
        if info.package != pkg:
            raise self.fail_step(step, f"APK package {info.package} does not match {pkg}")
        if current is not None and info.version_name == current:
            raise self.fail_step(step, f"{app.name} {current} is already installed")
        if info.version_name in app.skip:
            # a history URL names its version only now; a blocked version is never installed, not even here
            msg = f"{app.name} {info.version_name} is blocked; remove it from the blocked versions to roll back to it"
            raise self.fail_step(step, msg)
        self.event("info", f"{step.id}: start", step.id)
        t0 = self.clock()
        # as for an update: a running app killed mid-write by the install loses its settings
        stop = self.sh("am", "force-stop", shlex.quote(pkg))
        note = "" if stop.ok else f"force-stop {pkg} failed: {_output(stop) or 'no output'}"
        r = self.adb.install(self.serial, path, downgrade=True)
        if r.ok:
            self.stored(spec.app_id, path, url)
            self.ok_step(step, "\n".join(p for p in (note, _output(r)) if p), self.ms_since(t0))
            return
        out = _output(r) or "install failed"
        if not DOWNGRADE_REFUSED.search(out):
            # any other failure (signature, storage, offline ...): nothing is uninstalled
            raise self.fail_step(step, out, self.ms_since(t0))
        if not spec.allow_data_loss:
            raise self.fail_step(step, f"{DOWNGRADE_MESSAGE}\n{out}", self.ms_since(t0), DOWNGRADE_MESSAGE)
        refused = self.signer_change(spec, app, current, info.signer)
        if refused is not None:
            raise self.fail_step(step, f"{refused}\n{out}", self.ms_since(t0), refused)
        # the data-losing path the user allowed: full uninstall, then a plain install
        self.keep_home(spec, state)
        first = out
        un = Step(f"uninstall_pkg:{pkg}", "uninstall_pkg", pkg, current, None)
        self.event("info", f"{un.id}: start", un.id)
        t1 = self.clock()
        u = self.sh("pm", "uninstall", shlex.quote(pkg))
        un_ms = self.ms_since(t1)
        un_out = _output(u) or ("" if u.ok else f"pm uninstall {pkg} failed")
        still = None if u.ok else self.still_installed(pkg)
        if still:
            raise self.fail_step(un, un_out, un_ms)  # the app and its data are still there
        self.touched = True
        if still is None and not u.ok:
            un_out += f"\ncannot tell whether {pkg} is still installed; installing anyway"
        elif not u.ok:
            un_out += f"\n{pkg} is no longer installed"
        # reinstall right away: nothing (not even a DB write) may stand between the uninstall and the install
        t2 = self.clock()
        r = self.adb.install(self.serial, path)
        ms = self.ms_since(t2)
        if u.ok or still is False:
            self.ok_step(un, un_out, un_ms)
        else:
            self.record(un, "failed", un_out, un_ms)
            self.event("error", f"{un.id}: failed: {un_out}", un.id, "failed")
        out = "\n".join(p for p in (f"install -d: {first}", _output(r)) if p)
        if not r.ok:
            gone = "is now" if u.ok or still is False else "may now be"
            msg = f"{app.name} {gone} uninstalled; the next apply reinstalls the newest unblocked version"
            raise self.fail_step(step, out, ms, msg)
        self.stored(spec.app_id, path, url)
        self.ok_step(step, out, ms)

    def reset_roles(self, app_id: str, state: DeviceState) -> None:
        """Set the keyboard / launcher again when the rolled back app is one of them (HOME is read back)."""
        pkg = self.config.apps[app_id].package
        steps: list[Step] = []
        if self.profile.keyboard == app_id:
            steps.append(Step(f"set_ime:{app_id}", "set_ime", app_id, state.default_ime, pkg, data={"package": pkg}))
        launcher = self.profile.launcher
        if launcher is not None and launcher.app == app_id:
            activity = launcher.activity
            steps.append(
                Step(f"set_home:{app_id}", "set_home", app_id, state.home, activity, data={"activity": activity})
            )
        for step in steps:
            self.event("info", f"{step.id}: start", step.id)
            t0 = self.clock()
            ok, out = self.execute(step)
            if ok:
                self.ok_step(step, out, self.ms_since(t0))
            else:
                self.record(step, "failed", out, self.ms_since(t0))
                self.event("error", f"{step.id}: failed: {out}", step.id, "failed")

    # -- run ------------------------------------------------------------------

    def go(self) -> tuple[str, str]:
        try:
            self.device = self.config.device(self.req.device)
        except KeyError as e:
            raise _RunFailed("failed", f"unknown device {self.req.device!r}") from e
        self.profile = self.config.profile_for(self.device)
        self.serial = serial(self.device.host, self.device.port)
        # a rollback is refused before the device is even contacted
        target = self.rollback_app() if self.req.kind == "rollback" else None
        self.connect()
        state = self.read()
        self.abi = state.abi
        self.snapshot(state)
        if self.req.kind == "backup":
            self.backup()
            return "ok", "backup written"
        if target is not None:
            spec, app = target
            self.rollback_checks(spec, app, state)
            self.backup()
            try:
                self.rollback(spec, app, state)
            except _RunFailed:
                if self.touched:
                    # the device changed before the failure: store what it looks like now (best effort)
                    try:
                        self.wrap_up()
                    except Exception:
                        log.exception("cannot re-read %s after the failed rollback", self.req.device)
                        # a DB error leaves the session unusable: the run row must still be finalized
                        self.session.rollback()
                raise
            self.reset_roles(spec.app_id, state)
            return self.wrap_up()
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
        return self.wrap_up()

    def wrap_up(self) -> tuple[str, str]:
        """Re-read and snapshot the device after a changing run; return (status, summary)."""
        try:
            after = self.read()
            self.snapshot(after)
        except _RunFailed as e:
            self.failed += 1
            self.event("error", f"after the run: {e}")
        else:
            resolved = True
            if self.req.kind == "rollback":
                # the releases were never resolved in this run; the device status is best effort and never
                # turns a done rollback into a failed run
                try:
                    self.resolve_releases(after, record_failures=False)
                except Exception:
                    log.exception("cannot resolve releases for the status of %s", self.req.device)
                    resolved = False
            if resolved and self.req.kind in ("apply", "rollback"):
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
            runner.final = None  # a crash stores no device status
            status, summary = "failed", f"{type(e).__name__}: {e}"
            reason = f"run failed: {summary}"
        rid = run.id
        if status == "unreachable":
            _write_status(session_factory, req.device, lambda s: drift.record_unreachable(s, req.device, rid))
        elif runner.final is not None:
            # set by a run that went through, or by a rollback that failed after changing the device
            p, state = runner.final
            _write_status(
                session_factory,
                req.device,
                lambda s: drift.record(s, req.device, p, state, rid, config.temporary_imes, runner.unresolved),
            )
        # finalize the row first; events (guarded in runner.event) come after
        run.status = status
        run.summary = summary
        run.finished_at = datetime.now(UTC)
        session.commit()
        if reason is not None:
            runner.event("error", reason)
        runner.event("info" if status in ("ok", "changed") else "error", f"run {status}: {summary}", status=status)
        return status
