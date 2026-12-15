import dataclasses
import json
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from sword import executor as ex
from sword.adb import FakeAdb, Result
from sword.backup import write_backup
from sword.config import App, Config, Device, Launcher, Profile, Setting
from sword.db import BackupRow, DeviceStatus, Run, Snapshot, StepRow, init_db
from sword.executor import Event, RestoreSpec, RollbackSpec, RunRequest, run_device
from sword.settings import Settings
from sword.sources import ApkInfo, Release, SourceError
from sword.sources.cache import CacheEntry
from sword.state import HOME_CMD

SER = "10.0.0.5:5555"
ST = "org.smarttube.stable"
LK = "com.leankey"
PROJ = "com.spocky.projengmenu"
PROJ_HOME = f"{PROJ}/.ui.home.MainActivity"
STOCK = "com.google.android.tvlauncher"
STOCK_HOME = f"{STOCK}/.MainActivity"
GBOARD_IME = "com.google.android.inputmethod.latin/.LatinIME"
LK_IME = f"{LK}/.LeanbackIme"
BLOAT = "com.bloat.a"

MUTATING = (
    "am force-stop",
    "pm grant",
    "pm disable-user",
    "pm uninstall",
    "pm enable",
    "cmd package install-existing",
    "cmd package set-home-activity",
    "settings put",
    "settings delete",
    "ime enable",
    "ime set",
    "am start",
)


# -- helpers -----------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


class FakeCache:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], CacheEntry] = {}

    def add(self, app_id: str, version: str, abi: str = "arm64-v8a", url: str = "") -> None:
        self.items[(app_id, version)] = CacheEntry(app_id, version, abi, url, "0" * 64, 3, 0.0, Path("/nowhere"))

    def get(self, app_id: str, version: str, abi: str) -> CacheEntry | None:
        e = self.items.get((app_id, version))
        return e if e is not None and e.abi in (abi, "universal") else None


class StubSources:
    def __init__(self, tmp: Path, releases: dict[str, Release | Exception], packages: dict[str, str]):
        self.tmp = tmp
        self.releases = releases
        self.packages = packages
        self.fetch_errors: dict[str, Exception] = {}
        self.resolved: list[tuple[str, str]] = []
        self.fetched: list[tuple[str, str | None]] = []
        self.fetched_urls: list[str] = []
        self.unblocked: dict[str, Release | None] = {}
        self.unblocked_calls: list[str] = []
        self.apk_versions: dict[str, str] = {}  # versionName of the fetched APK, else the release's
        self.stored: list[tuple[str, str, Path, str]] = []
        self.store_error: Exception | None = None
        self.cache = FakeCache()

    def resolve_unblocked(self, app_id: str, app: App, abi: str) -> Release | None:
        self.unblocked_calls.append(app_id)
        return self.unblocked.get(app_id)

    def history(self, app_id: str, app: App, abi: str) -> list:
        return []

    def store(self, app_id: str, abi: str, path: Path, url: str) -> None:
        if self.store_error is not None:
            raise self.store_error
        self.stored.append((app_id, abi, path, url))

    def resolve(self, app_id: str, app: App, abi: str) -> Release:
        self.resolved.append((app_id, abi))
        r = self.releases.get(app_id)
        if isinstance(r, Exception):
            raise r
        if r is None:
            return Release(app_id, None, "", None, playstore=True)
        return r

    def fetch_apk(self, release: Release, extract: str | None) -> Path:
        self.fetched.append((release.app_id, extract))
        self.fetched_urls.append(release.url)
        if release.app_id in self.fetch_errors:
            raise self.fetch_errors[release.app_id]
        p = self.tmp / f"{release.app_id}.apk"
        p.write_text("apk")
        return p

    def apk_info(self, path: Path) -> ApkInfo:
        if path.stem in self.apk_versions:
            return ApkInfo(self.packages[path.stem], self.apk_versions[path.stem])
        return ApkInfo(self.packages[path.stem], self.releases[path.stem].version or "")  # type: ignore[union-attr]


def rel(app_id: str, version: str) -> Release:
    return Release(app_id, version, f"https://example.com/{app_id}.apk", f"v{version}")


def make_config(**profile_kw) -> Config:
    profile: dict = {
        "apps": ["smarttube", "leankey", "projectivy"],
        "keyboard": "leankey",
        "launcher": Launcher(app="projectivy", activity=PROJ_HOME, replaces=STOCK),
        "disable": [BLOAT],
        "settings": [Setting(ns="global", key="anim", value="0.5")],
    }
    profile.update(profile_kw)
    return Config(
        apps={
            "smarttube": App(name="SmartTube", package=ST, source={"github": "yuliskov/SmartTube", "assets": ["x"]}),
            "leankey": App(name="LeanKey", package=LK, source={"url": "https://example.com/lk.apk"}),
            "projectivy": App(name="Projectivy", package=PROJ, source={"playstore": True}),
        },
        profiles={"p": Profile(**profile)},
        devices=[Device(name="tv", host="10.0.0.5", profile="p")],
    )


def pkgs(*names: str) -> str:
    return "".join(f"package:{n}\n" for n in names)


def make_adb(
    installed: set[str] | None = None,
    disabled: set[str] | None = None,
    versions: dict[str, str] | None = None,
    anim: str = "1.0",
    imes: list[str] | str = f"{GBOARD_IME}\n",
    default_ime: str = GBOARD_IME,
    home: list[str] | str = STOCK_HOME,
) -> FakeAdb:
    installed = {PROJ, STOCK, BLOAT} if installed is None else installed
    disabled = disabled or set()
    versions = versions or {}
    adb = FakeAdb()
    adb.replies = {
        "getprop ro.product.model": "SHIELD Android TV\n",
        "getprop ro.build.display.id": "9.2.0\n",
        "getprop ro.build.version.release": "11\n",
        "getprop ro.product.cpu.abi": "arm64-v8a\n",
        "pm list packages -u": pkgs(*sorted(installed | disabled | {"com.known.only"})),
        "pm list packages -d": pkgs(*sorted(disabled)),
        "pm list packages -s": "",  # no system packages among the apps
        "pm list packages": pkgs(*sorted(installed | disabled)),
        f"dumpsys package {ST}": f"versionName={versions[ST]}\n" if ST in versions else "",
        f"dumpsys package {LK}": f"versionName={versions[LK]}\n" if LK in versions else "",
        f"dumpsys package {PROJ}": "versionName=4.0\n",
        "settings get global anim": f"{anim}\n",
        "settings get secure default_input_method": f"{default_ime}\n",
        "ime list -a -s": imes,
        HOME_CMD: [f"priority=0\n{h}\n" for h in home] if isinstance(home, list) else f"priority=0\n{home}\n",
        "settings list global": "anim=1.0\n",
        "settings list secure": "",
        "settings list system": "",
    }
    return adb


def mutating(adb: FakeAdb) -> list[str]:
    out = []
    for c in adb.calls:
        if c[0] == "install":
            out.append(" ".join(("install", *c[2:])))
        elif c[0] == "shell" and c[2].startswith(MUTATING):
            out.append(c[2])
    return out


@pytest.fixture
def env(tmp_path: Path):
    settings = Settings(data_dir=tmp_path, adb_key_file=tmp_path / "adbkey")
    sm = init_db(tmp_path / "sword.db")
    yield settings, sm
    sm.kw["bind"].dispose()


def default_sources(tmp_path: Path) -> StubSources:
    return StubSources(
        tmp_path,
        {"smarttube": rel("smarttube", "29.0"), "leankey": rel("leankey", "6.1")},
        {"smarttube": ST, "leankey": LK},
    )


def go(
    env, adb, sources, kind="apply", config=None, restore=None, emit=None, clock=None, trigger="manual", rollback=None
):
    settings, sm = env
    events: list[Event] = []
    clock = clock or Clock()
    status = run_device(
        RunRequest(kind=kind, device="tv", trigger=trigger, restore=restore, rollback=rollback),
        config or make_config(),
        adb,
        sources,
        sm,
        settings,
        emit or events.append,
        sleep=clock.sleep,
        clock=clock,
    )
    return status, events


def seed_backup(env, adb=None, **kw) -> Path:
    """A prior backup for `tv`, the precondition of a restore to profile defaults."""
    settings, _ = env
    return write_backup(adb or make_adb(), SER, "tv", settings.backups_dir, now=datetime(2026, 1, 1), **kw)


def steps(sm) -> dict[str, StepRow]:
    with sm() as s:
        return {r.step_id: r for r in s.scalars(select(StepRow).order_by(StepRow.seq))}


def runs(sm) -> list[Run]:
    with sm() as s:
        return list(s.scalars(select(Run)))


def up_to_date_adb() -> FakeAdb:
    return make_adb(
        installed={PROJ, STOCK, ST, LK},
        disabled={BLOAT, STOCK},
        versions={ST: "29.0", LK: "6.1"},
        anim="0.5",
        imes=f"{GBOARD_IME}\n{LK_IME}\n",
        default_ime=LK_IME,
        home=PROJ_HOME,
    )


# -- brief tests -------------------------------------------------------------


def test_unreachable_after_timeout(env, tmp_path):
    adb = make_adb()
    adb.states = ["unauthorized"] * 61
    clock = Clock()
    status, events = go(env, adb, default_sources(tmp_path), clock=clock)
    assert status == "unreachable"
    assert any("Allow network debugging?" in e.message and e.level == "error" for e in events)
    assert sum(1 for c in adb.calls if c[0] == "get_state") == 61
    assert set(clock.sleeps) == {2}
    assert clock.t == 120
    assert mutating(adb) == []
    assert runs(env[1])[0].status == "unreachable"


def test_connect_retries_until_device(env, tmp_path):
    adb = up_to_date_adb()
    adb.states = ["offline", "unauthorized", "device"]
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status == "ok"
    assert [c for c in adb.calls if c[0] == "connect"] == [("connect", SER)] * 3


def test_plan_stores_planned_steps_and_changes_nothing(env, tmp_path):
    adb = make_adb()
    status, _ = go(env, adb, default_sources(tmp_path), kind="plan")
    assert status == "ok"
    assert mutating(adb) == []
    rows = steps(env[1])
    assert rows and all(r.status == "planned" for r in rows.values())
    assert "install_apk:smarttube" in rows and "disable_pkg:com.bloat.a" in rows
    run = runs(env[1])[0]
    assert run.status == "ok" and f"{len(rows)} planned" in run.summary
    with env[1]() as s:
        assert s.scalars(select(BackupRow)).all() == []


def test_backup_failure_aborts(env, tmp_path):
    adb = make_adb()
    adb.fail_on = {"settings list global"}
    status, events = go(env, adb, default_sources(tmp_path))
    assert status == "failed"
    assert mutating(adb) == []
    assert steps(env[1]) == {}
    assert any(e.level == "error" and "backup" in e.message.lower() for e in events)
    run = runs(env[1])[0]
    assert run.status == "failed" and run.finished_at is not None


def test_launcher_readback(env, tmp_path):
    adb = make_adb(installed={PROJ, STOCK, ST, LK}, versions={ST: "29.0", LK: "6.1"}, anim="0.5", disabled={BLOAT})
    adb.replies["ime list -a -s"] = f"{LK_IME}\n"
    adb.replies["settings get secure default_input_method"] = f"{LK_IME}\n"
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status == "partial"
    rows = steps(env[1])
    assert rows["set_home:projectivy"].status == "failed"
    assert f"launcher is still {STOCK_HOME}" in rows["set_home:projectivy"].output
    assert rows[f"disable_pkg:{STOCK}"].status == "skipped"
    assert "set_home:projectivy" in rows[f"disable_pkg:{STOCK}"].output
    assert f"cmd package set-home-activity {PROJ_HOME}" in mutating(adb)
    assert not any(STOCK in m and "disable" in m for m in mutating(adb))


def test_dependent_skipped(env, tmp_path):
    adb = make_adb(home=[STOCK_HOME, STOCK_HOME, PROJ_HOME, PROJ_HOME])
    sources = default_sources(tmp_path)
    sources.fetch_errors["leankey"] = SourceError("download of lk.apk failed: 503")
    adb.fail_on = {f"install {SER} {tmp_path / 'smarttube.apk'}"}
    status, _ = go(env, adb, sources)
    assert status == "partial"
    rows = steps(env[1])
    assert rows["install_apk:smarttube"].status == "failed"
    assert rows["install_apk:leankey"].status == "failed"
    assert "503" in rows["install_apk:leankey"].output
    assert rows["set_ime:leankey"].status == "skipped"
    assert "install_apk:leankey" in rows["set_ime:leankey"].output
    assert rows[f"disable_pkg:{BLOAT}"].status == "ok"
    assert rows["set_home:projectivy"].status == "ok"
    assert rows[f"disable_pkg:{STOCK}"].status == "ok"
    assert rows["put_setting:global/anim"].status == "ok"
    assert not any(m.startswith("ime ") for m in mutating(adb))


def test_disk_error_fails_only_that_step(env, tmp_path):
    # a full disk while downloading one app must not end the run before the other steps
    adb = make_adb(home=[STOCK_HOME, STOCK_HOME, PROJ_HOME, PROJ_HOME])
    sources = default_sources(tmp_path)
    sources.fetch_errors["leankey"] = OSError(28, "No space left on device")
    status, _ = go(env, adb, sources)
    assert status == "partial"
    rows = steps(env[1])
    assert rows["install_apk:leankey"].status == "failed"
    assert "No space left" in rows["install_apk:leankey"].output
    assert rows["install_apk:smarttube"].status == "ok"
    assert rows["put_setting:global/anim"].status == "ok"


def test_apk_package_mismatch(env, tmp_path):
    adb = make_adb(home=[STOCK_HOME, STOCK_HOME, PROJ_HOME, PROJ_HOME])
    sources = default_sources(tmp_path)
    sources.packages["smarttube"] = "org.evil"
    status, _ = go(env, adb, sources)
    assert status == "partial"
    row = steps(env[1])["install_apk:smarttube"]
    assert row.status == "failed"
    assert row.output == f"APK package org.evil does not match {ST}"
    assert ("install", SER, str(tmp_path / "smarttube.apk")) not in adb.calls
    assert ("install", SER, str(tmp_path / "leankey.apk")) in adb.calls


def test_snapshot_before_and_after_apply(env, tmp_path):
    adb = make_adb(home=[STOCK_HOME, STOCK_HOME, PROJ_HOME, PROJ_HOME])
    go(env, adb, default_sources(tmp_path))
    with env[1]() as s:
        snaps = list(s.scalars(select(Snapshot).order_by(Snapshot.id)))
    assert len(snaps) == 2
    first, second = snaps
    assert first.device == "tv" and first.model == "SHIELD Android TV" and first.firmware == "9.2.0"
    assert first.android == "11" and first.abi == "arm64-v8a"
    assert first.packages["installed"] == sorted({PROJ, STOCK, BLOAT})
    assert first.packages["disabled"] == []
    assert "com.known.only" in first.packages["known"]
    assert first.app_versions == {"smarttube": None, "leankey": None, "projectivy": "4.0"}
    assert first.settings == {"global/anim": "1.0"}
    assert first.ime == GBOARD_IME and first.home == STOCK_HOME
    assert second.home == PROJ_HOME


def test_status_ok_vs_changed(env, tmp_path):
    adb = up_to_date_adb()
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status == "ok"
    assert mutating(adb) == []
    assert steps(env[1]) == {}

    adb2 = up_to_date_adb()
    adb2.replies["settings get global anim"] = "1.0\n"
    status, _ = go(env, adb2, default_sources(tmp_path))
    assert status == "changed"
    assert mutating(adb2) == ["settings put global anim 0.5"]


def test_uses_config_snapshot(env, tmp_path):
    cfg = make_config()
    adb = up_to_date_adb()
    adb.replies["pm list packages -d"] = ""  # BLOAT enabled -> disable step planned

    def emit(e: Event) -> None:
        # the run is already going: changing the caller's config must not reach it
        cfg.profiles["p"].disable.clear()
        cfg.profiles["p"].disable.append("com.other")
        cfg.devices[0].host = "10.9.9.9"

    status, _ = go(env, adb, default_sources(tmp_path), config=cfg, emit=emit)
    assert status == "changed"
    assert f"pm disable-user --user 0 {BLOAT}" in mutating(adb)
    assert not any("com.other" in m for m in mutating(adb))
    assert all(c[1] == SER for c in adb.calls)


def test_leankey_ime_waits(env, tmp_path):
    adb = make_adb(
        installed={PROJ, STOCK, ST},
        disabled={BLOAT, STOCK},
        versions={ST: "29.0"},
        anim="0.5",
        home=PROJ_HOME,
        imes=[f"{GBOARD_IME}\n", f"{GBOARD_IME}\n", f"{GBOARD_IME}\n", f"{GBOARD_IME}\n{LK_IME}\n"],
    )
    clock = Clock()
    status, _ = go(env, adb, default_sources(tmp_path), clock=clock)
    assert status == "changed"
    rows = steps(env[1])
    assert rows["set_ime:leankey"].status == "ok"
    assert mutating(adb)[-2:] == [f"ime enable {LK_IME}", f"ime set {LK_IME}"]
    assert clock.sleeps == [1, 1]


# -- rulings -----------------------------------------------------------------


def test_ime_never_appears_fails(env, tmp_path):
    adb = make_adb(
        installed={PROJ, STOCK, ST}, disabled={BLOAT, STOCK}, versions={ST: "29.0"}, anim="0.5", home=PROJ_HOME
    )
    clock = Clock()
    status, _ = go(env, adb, default_sources(tmp_path), clock=clock)
    assert status == "partial"
    assert steps(env[1])["set_ime:leankey"].status == "failed"
    assert clock.sleeps == [1] * 10
    assert not any(m.startswith("ime ") for m in mutating(adb))


def test_run_and_step_rows(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies["pm list packages -d"] = pkgs(STOCK)
    status, events = go(env, adb, default_sources(tmp_path))
    assert status == "changed"
    run = runs(env[1])[0]
    assert (run.trigger, run.kind, run.device, run.status) == ("manual", "apply", "tv", "changed")
    assert run.finished_at is not None and run.summary
    rows = list(steps(env[1]).values())
    assert len(rows) == 1
    r = rows[0]
    assert (r.seq, r.step_id, r.action, r.target, r.before, r.after, r.status) == (
        0,
        f"disable_pkg:{BLOAT}",
        "disable_pkg",
        BLOAT,
        "enabled",
        "disabled",
        "ok",
    )
    assert r.duration_ms >= 0 and r.run_id == run.id
    assert any(e.step_id == f"disable_pkg:{BLOAT}" and e.status == "ok" for e in events)
    assert events[-1].status == "changed"
    assert all(e.device == "tv" for e in events)


def test_backup_row_written_before_changes(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies["pm list packages -d"] = ""
    go(env, adb, default_sources(tmp_path))
    with env[1]() as s:
        b = s.scalars(select(BackupRow)).one()
        run = s.scalars(select(Run)).one()
    assert b.device == "tv" and b.run_id == run.id
    assert Path(b.path).is_file() and Path(b.path).parent == env[0].backups_dir / "tv"
    first_backup = next(i for i, c in enumerate(adb.calls) if c[0] == "shell" and c[2] == "settings list system")
    first_change = next(i for i, c in enumerate(adb.calls) if c[0] == "shell" and c[2].startswith("pm disable-user"))
    assert first_backup < first_change


def test_source_error_records_failed_step(env, tmp_path):
    adb = make_adb(home=[STOCK_HOME, STOCK_HOME, PROJ_HOME, PROJ_HOME])
    sources = default_sources(tmp_path)
    sources.releases["smarttube"] = SourceError("no asset matches `x` in yuliskov/SmartTube v29")
    status, events = go(env, adb, sources)
    assert status == "partial"
    row = steps(env[1])["install_apk:smarttube"]
    assert row.status == "failed" and row.action == "install_apk"
    assert row.output == "no asset matches `x` in yuliskov/SmartTube v29"
    assert any(e.level == "error" and "no asset matches" in e.message for e in events)
    assert ("smarttube", "arm64-v8a") in sources.resolved
    assert steps(env[1])["install_apk:leankey"].status == "ok"


def test_source_error_in_plan_is_partial(env, tmp_path):
    adb = make_adb()
    sources = default_sources(tmp_path)
    sources.releases["smarttube"] = SourceError("rate limited")
    status, _ = go(env, adb, sources, kind="plan")
    assert status == "partial"
    assert steps(env[1])["install_apk:smarttube"].status == "failed"
    assert mutating(adb) == []


def test_state_error_fails(env, tmp_path):
    adb = make_adb()
    adb.fail_on = {"pm list packages -u"}
    status, events = go(env, adb, default_sources(tmp_path))
    assert status == "failed"
    assert mutating(adb) == []
    assert any(e.level == "error" and "pm list packages -u" in e.message for e in events)
    assert runs(env[1])[0].status == "failed"


def test_unexpected_exception_marks_failed(env, tmp_path):
    adb = make_adb()

    class Boom(StubSources):
        def resolve(self, app_id, app, abi):
            raise RuntimeError("kaboom")

    status, events = go(env, adb, Boom(tmp_path, {}, {}))
    assert status == "failed"
    assert "kaboom" in runs(env[1])[0].summary
    assert events[-1].level == "error" and "kaboom" in events[-1].message
    assert mutating(adb) == []


def test_backup_kind(env, tmp_path):
    adb = make_adb()
    sources = default_sources(tmp_path)
    status, _ = go(env, adb, sources, kind="backup")
    assert status == "ok"
    assert mutating(adb) == []
    assert sources.resolved == []
    with env[1]() as s:
        assert len(s.scalars(select(BackupRow)).all()) == 1
    assert steps(env[1]) == {}


def test_backup_kind_failure(env, tmp_path):
    adb = make_adb()
    adb.fail_on = {"settings list secure"}
    status, _ = go(env, adb, default_sources(tmp_path), kind="backup")
    assert status == "failed"


def test_restore_from_profile(env, tmp_path):
    settings, _ = env
    old = make_adb()
    old.replies["settings list global"] = "anim=1.0\n"
    write_backup(old, SER, "tv", settings.backups_dir, now=datetime(2026, 1, 1))
    cfg = make_config(disable=[BLOAT, "com.nvidia.ota"], uninstall=["com.known.only"])
    adb = make_adb(installed={PROJ, STOCK}, disabled={BLOAT, "com.nvidia.ota"}, anim="0.5")
    adb.replies["pm list packages"] = pkgs(PROJ, STOCK, BLOAT, "com.nvidia.ota")
    adb.replies["pm list packages -u"] = pkgs(PROJ, STOCK, BLOAT, "com.nvidia.ota", "com.known.only")
    sources = default_sources(tmp_path)
    status, events = go(env, adb, sources, kind="restore", config=cfg, restore=RestoreSpec("profile", None))
    assert status == "changed"
    assert mutating(adb) == [
        f"pm enable --user 0 {BLOAT}",
        "cmd package install-existing --user 0 com.known.only",
        "settings put global anim 1.0",
    ]
    assert sources.resolved == []
    assert any(e.level == "warn" and "com.nvidia.ota" in e.message for e in events)
    with env[1]() as s:
        assert len(s.scalars(select(BackupRow)).all()) == 1  # only the run's own backup has a row


def test_restore_plan_changes_nothing(env, tmp_path):
    seed_backup(env)
    cfg = make_config(disable=[BLOAT])
    adb = make_adb(disabled={BLOAT})
    status, _ = go(env, adb, default_sources(tmp_path), kind="plan", config=cfg, restore=RestoreSpec("profile", None))
    assert status == "ok"
    assert mutating(adb) == []
    assert steps(env[1])[f"enable_pkg:{BLOAT}"].status == "planned"


def test_restore_from_backup(env, tmp_path):
    settings, _ = env
    old = make_adb(installed={PROJ, STOCK, BLOAT, "com.gone"})
    path = write_backup(old, SER, "tv", settings.backups_dir, now=datetime(2026, 1, 1))
    adb = make_adb(
        installed={PROJ, STOCK, BLOAT}, disabled={STOCK}, home=[PROJ_HOME, PROJ_HOME, STOCK_HOME, STOCK_HOME]
    )
    adb.replies["pm list packages -u"] = pkgs(PROJ, STOCK, BLOAT, "com.gone")
    status, _ = go(env, adb, default_sources(tmp_path), kind="restore", restore=RestoreSpec("backup", path))
    assert status == "changed"
    assert mutating(adb) == [
        "cmd package install-existing --user 0 com.gone",
        f"pm enable --user 0 {STOCK}",
        f"cmd package set-home-activity {STOCK_HOME}",
    ]


def test_restore_backup_outside_backups_dir_fails(env, tmp_path):
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("## pm list packages -u\n")
    adb = make_adb()
    status, _ = go(env, adb, default_sources(tmp_path), kind="restore", restore=RestoreSpec("backup", outside))
    assert status == "failed"
    assert mutating(adb) == []


def test_open_playstore_is_not_a_change(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies["pm list packages"] = pkgs(STOCK, ST, LK, BLOAT)
    adb.replies[HOME_CMD] = f"priority=0\n{STOCK_HOME}\n"
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status == "ok"
    assert mutating(adb) == [f"am start -a android.intent.action.VIEW -d 'market://details?id={PROJ}'"]
    assert steps(env[1])["open_playstore:projectivy"].status == "ok"


def test_failed_command_output_stored(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies["pm list packages -d"] = ""
    adb.replies[f"pm disable-user --user 0 {BLOAT}"] = Result(False, "", "Exception occurred: boom", 255)
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status == "partial"
    row = steps(env[1])[f"disable_pkg:{BLOAT}"]
    assert row.status == "failed" and "Exception occurred: boom" in row.output


def test_setting_value_is_shell_quoted(env, tmp_path):
    cfg = make_config(settings=[Setting(ns="global", key="anim", value="a b;c")])
    adb = up_to_date_adb()
    status, _ = go(env, adb, default_sources(tmp_path), config=cfg)
    assert status == "changed"
    assert mutating(adb) == ["settings put global anim 'a b;c'"]


def test_unknown_device_fails(env, tmp_path):
    settings, sm = env
    adb = make_adb()
    status = run_device(
        RunRequest(kind="apply", device="nope", trigger="schedule"),
        make_config(),
        adb,
        default_sources(tmp_path),
        sm,
        settings,
        lambda e: None,
    )
    assert status == "failed"
    assert adb.calls == []
    assert runs(sm)[0].status == "failed"


def _raise(e: Event) -> None:
    raise RuntimeError("emit broke")


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("ok", "ok"),
        ("changed", "changed"),
        ("unreachable", "unreachable"),
        ("crash", "failed"),
    ],
)
def test_raising_emit_still_finalizes_run(env, tmp_path, setup, expected):
    adb = up_to_date_adb()
    sources = default_sources(tmp_path)
    if setup == "changed":
        adb.replies["settings get global anim"] = "1.0\n"
    elif setup == "unreachable":
        adb.states = ["offline"]
    elif setup == "crash":

        def resolve(app_id, app, abi):
            raise RuntimeError("kaboom")

        sources.resolve = resolve  # type: ignore[method-assign]
    status, _ = go(env, adb, sources, emit=_raise)
    assert status == expected
    run = runs(env[1])[0]
    assert run.status == expected
    assert run.finished_at is not None


def test_run_id_reuses_existing_row(env, tmp_path):
    settings, sm = env
    with sm() as s:
        row = Run(trigger="manual", kind="plan", device="tv", status="running")
        s.add(row)
        s.commit()
        rid = row.id
    status = run_device(
        RunRequest(kind="plan", device="tv", trigger="manual"),
        make_config(),
        make_adb(),
        default_sources(tmp_path),
        sm,
        settings,
        lambda e: None,
        sleep=Clock().sleep,
        run_id=rid,
    )
    rows = runs(sm)
    assert status == "ok" and [r.id for r in rows] == [rid]
    assert rows[0].status == "ok" and rows[0].finished_at is not None


# -- C1: last-line guard against enabling com.nvidia.ota ---------------------

OTA = "com.nvidia.ota"
OTA_MSG = "com.nvidia.ota is never enabled without include_ota"


@pytest.mark.parametrize("action", ["enable_pkg", "reinstall_pkg"])
@pytest.mark.parametrize(
    ("kind", "restore"),
    [
        ("apply", None),
        ("restore", RestoreSpec("profile", None)),
    ],
)
def test_executor_refuses_to_enable_ota(env, tmp_path, monkeypatch, action, kind, restore):
    import sword.executor as ex
    from sword.planner import Plan, Step

    bad = Plan([Step(f"{action}:{OTA}", action, OTA, "disabled", "enabled")])
    monkeypatch.setattr(ex, "plan", lambda *a, **k: bad)
    monkeypatch.setattr(ex, "restore_from_profile", lambda *a, **k: bad)
    seed_backup(env)
    adb = make_adb()
    status, _ = go(env, adb, default_sources(tmp_path), kind=kind, restore=restore)
    assert status == "partial"
    row = steps(env[1])[f"{action}:{OTA}"]
    assert (row.status, row.output) == ("failed", OTA_MSG)
    assert mutating(adb) == []


def test_executor_enables_ota_with_include_ota(env, tmp_path, monkeypatch):
    import sword.executor as ex
    from sword.planner import Plan, Step

    monkeypatch.setattr(
        ex, "restore_from_profile", lambda *a, **k: Plan([Step(f"enable_pkg:{OTA}", "enable_pkg", OTA, None, None)])
    )
    seed_backup(env)
    adb = make_adb()
    status, _ = go(env, adb, default_sources(tmp_path), kind="restore", restore=RestoreSpec("profile", None, True))
    assert status == "changed"
    assert mutating(adb) == [f"pm enable --user 0 {OTA}"]


def test_set_home_readback_accepts_short_form(env, tmp_path):
    long_home = f"{PROJ}/{PROJ}.ui.home.MainActivity"
    cfg = make_config(launcher=Launcher(app="projectivy", activity=long_home, replaces=STOCK))
    adb = make_adb(
        installed={PROJ, STOCK, ST, LK},
        versions={ST: "29.0", LK: "6.1"},
        anim="0.5",
        disabled={BLOAT},
        home=[STOCK_HOME, STOCK_HOME, PROJ_HOME, PROJ_HOME],
    )
    adb.replies["ime list -a -s"] = f"{LK_IME}\n"
    adb.replies["settings get secure default_input_method"] = f"{LK_IME}\n"
    status, _ = go(env, adb, default_sources(tmp_path), config=cfg)
    assert status == "changed"
    rows = steps(env[1])
    assert rows["set_home:projectivy"].status == "ok"
    assert rows[f"disable_pkg:{STOCK}"].status == "ok"


def test_scheduled_run_never_opens_the_play_store(env, tmp_path):
    adb = make_adb(installed={STOCK, BLOAT}, home=[STOCK_HOME] * 4)
    go(env, adb, default_sources(tmp_path), trigger="schedule")
    row = steps(env[1])["open_playstore:projectivy"]
    assert (row.status, row.output) == ("skipped", "only on manual runs")
    assert not any(c.startswith("am start") for c in mutating(adb))

    adb2 = make_adb(installed={STOCK, BLOAT}, home=[STOCK_HOME] * 4)
    go(env, adb2, default_sources(tmp_path), trigger="manual")
    assert any(c.startswith("am start") for c in mutating(adb2))


# -- drift status --------------------------------------------------------------


def status_row(sm, device="tv") -> DeviceStatus | None:
    with sm() as s:
        return s.get(DeviceStatus, device)


def test_check_run_records_status_and_writes_nothing(env, tmp_path):
    settings, sm = env
    adb = make_adb()
    status, _ = go(env, adb, default_sources(tmp_path), kind="check")
    assert status == "ok"
    assert mutating(adb) == []
    assert not any(c[0] in ("install", "pull") for c in adb.calls)
    assert not settings.backups_dir.exists() or list(settings.backups_dir.rglob("*")) == []
    with sm() as s:
        assert s.scalars(select(BackupRow)).all() == []
    rows = steps(sm)
    assert rows and all(r.status == "planned" for r in rows.values())
    row = status_row(sm)
    assert row is not None and row.reachable and row.drift_fp
    run = runs(sm)[0]
    assert run.kind == "check" and row.last_run_id == run.id
    drift = [e["step_id"] for e in json.loads(row.drift)]
    assert set(drift) | {e["step_id"] for e in json.loads(row.updates)} == set(rows)
    assert "install_apk:smarttube" in drift and f"disable_pkg:{BLOAT}" in drift


def test_plan_run_records_status(env, tmp_path):
    go(env, make_adb(), default_sources(tmp_path), kind="plan")
    row = status_row(env[1])
    assert row is not None and row.drift_fp


def test_apply_rewrites_status_from_replan(env, tmp_path, monkeypatch):
    adb = make_adb()
    done = up_to_date_adb()
    apply = ex._Runner.apply

    def apply_all(self, p):
        apply(self, p)
        adb.replies = done.replies  # the device now looks fully applied

    monkeypatch.setattr(ex._Runner, "apply", apply_all)
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status in ("changed", "partial")
    row = status_row(env[1])
    assert row is not None
    assert row.drift_fp == "" and json.loads(row.drift) == []
    assert row.last_run_id == runs(env[1])[0].id


def test_unreachable_run_marks_status(env, tmp_path):
    sm = env[1]
    go(env, make_adb(), default_sources(tmp_path), kind="check")
    before = status_row(sm)
    adb = make_adb()
    adb.states = ["unauthorized"]
    status, _ = go(env, adb, default_sources(tmp_path), kind="check")
    assert status == "unreachable"
    row = status_row(sm)
    assert row.reachable is False
    assert row.drift == before.drift and row.drift_fp == before.drift_fp
    assert row.last_run_id == max(r.id for r in runs(sm))


def test_restore_does_not_write_status(env, tmp_path):
    cfg = make_config(disable=[BLOAT])
    adb = make_adb(disabled={BLOAT})
    go(env, adb, default_sources(tmp_path), kind="plan", config=cfg, restore=RestoreSpec("profile", None))
    go(env, adb, default_sources(tmp_path), kind="restore", config=cfg, restore=RestoreSpec("profile", None))
    assert status_row(env[1]) is None


def test_status_write_failure_keeps_run_status(env, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(ex.drift, "record", boom)
    status, _ = go(env, make_adb(), default_sources(tmp_path), kind="check")
    assert status == "ok"
    run = runs(env[1])[0]
    assert run.status == "ok" and "planned" in run.summary


# -- skip handling and the APK cache --------------------------------------------


def skip_config(*versions: str) -> Config:
    cfg = make_config()
    cfg.apps["smarttube"].skip = list(versions)
    return cfg


def test_apply_keeps_installed_when_latest_blocked(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = "versionName=28.5\n"
    sources = default_sources(tmp_path)
    status, events = go(env, adb, sources, config=skip_config("29.0"))
    assert status == "ok"
    assert "install_apk:smarttube" not in steps(env[1])
    assert mutating(adb) == []
    # no unblocked version known: it stays where it is
    assert sources.unblocked_calls == ["smarttube"]
    assert any(e.level == "warn" and e.message == "SmartTube 29.0 skipped (blocked), staying on 28.5" for e in events)


def test_apply_installs_newest_unblocked_when_missing(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies["pm list packages -u"] = pkgs(PROJ, STOCK, LK, BLOAT, "com.known.only")
    adb.replies["pm list packages"] = pkgs(PROJ, STOCK, LK, BLOAT)
    sources = default_sources(tmp_path)
    sources.unblocked["smarttube"] = Release("smarttube", "28.5", "cache://smarttube/28.5/arm64-v8a", None)
    sources.apk_versions["smarttube"] = "28.5"
    status, _ = go(env, adb, sources, config=skip_config("29.0"))
    assert status == "changed"
    row = steps(env[1])["install_apk:smarttube"]
    assert (row.status, row.after) == ("ok", "28.5")
    assert sources.unblocked_calls == ["smarttube"]
    assert sources.fetched_urls == ["cache://smarttube/28.5/arm64-v8a"]
    assert mutating(adb) == [f"install {tmp_path / 'smarttube.apk'}"]
    # a cache hit is not stored again (its index entry keeps the real source URL)
    assert sources.stored == []

    # every known version blocked: the planner warns and installs nothing
    adb2 = up_to_date_adb()
    adb2.replies = {**adb.replies}
    sources2 = default_sources(tmp_path)
    status, events = go(env, adb2, sources2, config=skip_config("29.0"))
    assert status == "ok"
    assert mutating(adb2) == []
    assert any(e.message == "SmartTube: every known version is blocked" for e in events)


def test_skip_never_applies_to_playstore_apps(env, tmp_path):
    cfg = make_config()
    adb = make_adb(installed={STOCK, BLOAT}, home=[STOCK_HOME] * 4)
    sources = default_sources(tmp_path)
    go(env, adb, sources, config=cfg)
    assert "projectivy" not in sources.unblocked_calls
    assert steps(env[1])["open_playstore:projectivy"].status == "ok"


def test_install_stores_apk_in_cache(env, tmp_path, caplog):
    adb = make_adb(home=[STOCK_HOME, STOCK_HOME, PROJ_HOME, PROJ_HOME])
    sources = default_sources(tmp_path)
    go(env, adb, sources)
    assert sources.stored == [
        ("smarttube", "arm64-v8a", tmp_path / "smarttube.apk", "https://example.com/smarttube.apk"),
        ("leankey", "arm64-v8a", tmp_path / "leankey.apk", "https://example.com/leankey.apk"),
    ]

    # a mismatching package is never stored
    sources = default_sources(tmp_path)
    sources.packages["smarttube"] = "org.evil"
    go(env, make_adb(home=[STOCK_HOME, STOCK_HOME, PROJ_HOME, PROJ_HOME]), sources)
    assert [s[0] for s in sources.stored] == ["leankey"]

    # a store failure is logged and never fails the step
    sources = default_sources(tmp_path)
    sources.store_error = OSError("disk full")
    adb = make_adb(home=[STOCK_HOME, STOCK_HOME, PROJ_HOME, PROJ_HOME])
    _sm = env[1]
    with _sm() as s:
        before = len(s.scalars(select(StepRow)).all())
    go(env, adb, sources)
    with _sm() as s:
        new = list(s.scalars(select(StepRow).order_by(StepRow.id)))[before:]
    statuses = {r.step_id: r.status for r in new}
    assert statuses["install_apk:smarttube"] == statuses["install_apk:leankey"] == "ok"
    assert "disk full" in caplog.text


# -- rollback ---------------------------------------------------------------------

DOWNGRADE = "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]\n"
REFUSED = "Android refused the downgrade. Retry with 'allow data loss' (app settings and logins are lost)."
APK = "smarttube.apk"


def rb_sources(tmp_path: Path, app_id: str = "smarttube", version: str = "28.5") -> StubSources:
    sources = default_sources(tmp_path)
    sources.cache.add(app_id, version)
    sources.apk_versions[app_id] = version
    return sources


def rollback(env, adb, sources, app_id="smarttube", target="28.5", allow_data_loss=False, config=None):
    return go(env, adb, sources, kind="rollback", config=config, rollback=RollbackSpec(app_id, target, allow_data_loss))


def test_rollback_with_d_succeeds(env, tmp_path):
    adb = up_to_date_adb()
    sources = rb_sources(tmp_path)
    status, _ = rollback(env, adb, sources)
    assert status == "changed"
    apk = tmp_path / APK
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d"]
    assert sources.fetched_urls == ["cache://smarttube/28.5/arm64-v8a"]
    rows = steps(env[1])
    assert list(rows) == ["install_apk:smarttube"]
    r = rows["install_apk:smarttube"]
    assert (r.action, r.target, r.before, r.after, r.status) == ("install_apk", "smarttube", "29.0", "28.5", "ok")
    run = runs(env[1])[0]
    assert (run.kind, run.status, run.summary) == ("rollback", "changed", "1 changed")
    with env[1]() as s:
        assert len(s.scalars(select(BackupRow)).all()) == 1
        assert len(s.scalars(select(Snapshot)).all()) == 2
    row = status_row(env[1])
    assert row is not None and row.last_run_id == run.id


def test_rollback_downloads_history_url_and_stores_it(env, tmp_path):
    adb = up_to_date_adb()
    sources = default_sources(tmp_path)
    sources.apk_versions["smarttube"] = "28.1"
    url = "https://github.com/yuliskov/SmartTube/releases/download/v28.1/st.apk"
    status, _ = rollback(env, adb, sources, target=url)
    assert status == "changed"
    assert sources.fetched_urls[0] == url
    assert sources.stored == [("smarttube", "arm64-v8a", tmp_path / APK, url)]
    assert steps(env[1])["install_apk:smarttube"].after == "28.1"


def test_rollback_downgrade_refused_without_consent_no_uninstall(env, tmp_path):
    adb = up_to_date_adb()
    apk = tmp_path / APK
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    status, _ = rollback(env, adb, rb_sources(tmp_path))
    assert status == "failed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d"]
    assert not any(c[0] == "shell" and c[2].startswith("pm uninstall") for c in adb.calls)
    run = runs(env[1])[0]
    assert run.summary == REFUSED
    row = steps(env[1])["install_apk:smarttube"]
    assert row.status == "failed" and REFUSED in row.output and "INSTALL_FAILED_VERSION_DOWNGRADE" in row.output


def test_rollback_downgrade_with_consent_uninstalls_then_installs(env, tmp_path):
    adb = up_to_date_adb()
    apk = tmp_path / APK
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "changed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"pm uninstall {ST}", f"install {apk}"]
    rows = steps(env[1])
    assert list(rows) == [f"uninstall_pkg:{ST}", "install_apk:smarttube"]
    assert rows[f"uninstall_pkg:{ST}"].status == "ok" and rows["install_apk:smarttube"].status == "ok"
    assert runs(env[1])[0].summary == "2 changed"


@pytest.mark.parametrize(
    "reply",
    [
        "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures do not match]\n",
        "Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]\n",
        Result(False, "", "error: device offline", 1),
    ],
)
def test_rollback_other_install_error_never_uninstalls(env, tmp_path, reply):
    adb = up_to_date_adb()
    apk = tmp_path / APK
    adb.replies[f"install {SER} {apk} -d"] = reply
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d"]
    assert not any(c[0] == "shell" and c[2].startswith("pm uninstall") for c in adb.calls)
    text = reply if isinstance(reply, str) else reply.stderr
    assert runs(env[1])[0].summary == text.strip()
    assert steps(env[1])["install_apk:smarttube"].output == text.strip()


def test_rollback_package_mismatch_refused_before_change(env, tmp_path):
    adb = up_to_date_adb()
    sources = rb_sources(tmp_path)
    sources.packages["smarttube"] = "org.evil"
    status, _ = rollback(env, adb, sources, allow_data_loss=True)
    assert status == "failed"
    assert mutating(adb) == []
    assert not any(c[0] == "install" for c in adb.calls)
    assert runs(env[1])[0].summary == f"APK package org.evil does not match {ST}"
    assert sources.stored == []
    with env[1]() as s:
        assert len(s.scalars(select(BackupRow)).all()) == 1

    # a fetch failure also ends the run after the backup with no change
    sources = rb_sources(tmp_path)
    sources.fetch_errors["smarttube"] = SourceError("cached APK of smarttube 28.5 (arm64-v8a) is missing or corrupt")
    adb = up_to_date_adb()
    status, _ = rollback(env, adb, sources)
    assert status == "failed" and mutating(adb) == []

    # a version that is not cached cannot be the target
    adb = up_to_date_adb()
    status, _ = rollback(env, adb, default_sources(tmp_path), target="27.0")
    assert status == "failed" and mutating(adb) == []
    assert runs(env[1])[-1].summary == "SmartTube 27.0 is not in the APK cache for arm64-v8a"


def test_rollback_backup_before_any_change(env, tmp_path):
    adb = up_to_date_adb()
    apk = tmp_path / APK
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    backup_done = max(i for i, c in enumerate(adb.calls) if c[0] == "shell" and c[2] == "settings list system")
    first_change = next(
        i for i, c in enumerate(adb.calls) if c[0] == "install" or (c[0] == "shell" and c[2].startswith(MUTATING))
    )
    assert backup_done < first_change

    # no backup, no change
    adb = up_to_date_adb()
    adb.fail_on = {"settings list global"}
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    assert mutating(adb) == [] and not any(c[0] == "install" for c in adb.calls)
    assert runs(env[1])[-1].summary.startswith("backup failed, nothing changed")


def test_rollback_reinstall_failure_message(env, tmp_path):
    adb = up_to_date_adb()
    apk = tmp_path / APK
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    adb.fail_on = {f"install {SER} {apk}"}
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"pm uninstall {ST}", f"install {apk}"]
    msg = "SmartTube is now uninstalled; the next apply reinstalls the newest unblocked version"
    assert runs(env[1])[0].summary == msg
    rows = steps(env[1])
    assert rows[f"uninstall_pkg:{ST}"].status == "ok" and rows["install_apk:smarttube"].status == "failed"

    # a failed uninstall leaves the app installed: no second install
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    adb.fail_on = {f"pm uninstall {ST}"}
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"pm uninstall {ST}"]


def test_rollback_keyboard_app_resets_ime(env, tmp_path):
    adb = up_to_date_adb()
    apk = tmp_path / "leankey.apk"
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    status, _ = rollback(env, adb, rb_sources(tmp_path, "leankey", "6.0"), "leankey", "6.0", allow_data_loss=True)
    assert status == "changed"
    assert mutating(adb) == [
        f"am force-stop {LK}",
        f"install {apk} -d",
        f"pm uninstall {LK}",
        f"install {apk}",
        f"ime enable {LK_IME}",
        f"ime set {LK_IME}",
    ]
    rows = steps(env[1])
    assert list(rows) == [f"uninstall_pkg:{LK}", "install_apk:leankey", "set_ime:leankey"]
    assert rows["set_ime:leankey"].status == "ok"


def launcher_config() -> Config:
    return make_config(launcher=Launcher(app="smarttube", activity=f"{ST}/.Home", replaces=STOCK))


def test_rollback_launcher_app_resets_home_with_readback(env, tmp_path):
    home = f"{ST}/.Home"
    adb = up_to_date_adb()
    adb.replies[HOME_CMD] = [f"priority=0\n{h}\n" for h in (home, home, home, home)]
    status, _ = rollback(env, adb, rb_sources(tmp_path), config=launcher_config())
    assert status == "changed"
    assert mutating(adb) == [
        f"am force-stop {ST}",
        f"install {tmp_path / APK} -d",
        f"cmd package set-home-activity {home}",
    ]
    set_at = next(i for i, c in enumerate(adb.calls) if c[0] == "shell" and c[2].startswith("cmd package set-home"))
    assert any(c[0] == "shell" and c[2] == HOME_CMD for c in adb.calls[set_at + 1 :])
    rows = steps(env[1])
    assert list(rows) == ["install_apk:smarttube", "set_home:smarttube"]
    assert rows["set_home:smarttube"].status == "ok"

    # readback still shows the stock launcher: the step fails, the run is partial
    adb = up_to_date_adb()
    adb.replies[HOME_CMD] = [f"priority=0\n{h}\n" for h in (home, home, STOCK_HOME, STOCK_HOME)]
    status, _ = rollback(env, adb, rb_sources(tmp_path), config=launcher_config())
    assert status == "partial"
    run = runs(env[1])[-1]
    assert run.summary == "1 changed, 1 failed"
    with env[1]() as s:
        r = s.scalars(select(StepRow).where(StepRow.run_id == run.id, StepRow.action == "set_home")).one()
    assert r.status == "failed" and f"launcher is still {STOCK_HOME}" in r.output


def refusal_config(case: str) -> Config:
    cfg = make_config()
    if case == "protected":
        cfg.protected.append(ST)
    elif case == "ota":
        cfg.apps["smarttube"].package = "com.nvidia.ota"
    elif case == "floor":
        cfg.apps["smarttube"].package = "com.android.vending"
    return cfg


@pytest.mark.parametrize(
    ("case", "app_id", "message"),
    [
        ("playstore", "projectivy", "Projectivy is a Play Store app and cannot be rolled back"),
        ("protected", "smarttube", f"SmartTube ({ST}) is protected and cannot be rolled back"),
        ("floor", "smarttube", "SmartTube (com.android.vending) is protected and cannot be rolled back"),
        ("ota", "smarttube", "SmartTube (com.nvidia.ota) is protected and cannot be rolled back"),
        ("unknown", "nope", "unknown app 'nope'"),
    ],
)
def test_rollback_refuses_playstore_protected_and_ota(env, tmp_path, case, app_id, message):
    adb = up_to_date_adb()
    sources = rb_sources(tmp_path)
    status, _ = rollback(env, adb, sources, app_id=app_id, allow_data_loss=True, config=refusal_config(case))
    assert status == "failed"
    assert adb.calls == []  # refused before connecting: no connect, no install, no pm uninstall
    assert sources.fetched == [] and sources.stored == []
    assert runs(env[1])[0].summary == message
    assert steps(env[1]) == {}
    with env[1]() as s:
        assert s.scalars(select(BackupRow)).all() == []


def test_rollback_needs_spec_and_manual_trigger(env, tmp_path):
    adb = up_to_date_adb()
    status, _ = go(env, adb, rb_sources(tmp_path), kind="rollback")
    assert status == "failed" and adb.calls == []
    assert runs(env[1])[0].summary == "a rollback run needs a rollback target"
    status, _ = go(
        env,
        adb,
        rb_sources(tmp_path),
        kind="rollback",
        trigger="schedule",
        rollback=RollbackSpec("smarttube", "28.5", True),
    )
    assert status == "failed" and adb.calls == []
    assert runs(env[1])[-1].summary == "a rollback run is manual only"


def test_rollback_status_resolve_failure_keeps_run(env, tmp_path):
    sources = rb_sources(tmp_path)
    sources.releases["smarttube"] = SourceError("GitHub unreachable")
    status, events = rollback(env, up_to_date_adb(), sources)
    assert status == "changed"
    assert any(e.level == "warn" and "GitHub unreachable" in e.message for e in events)
    assert "install_apk:smarttube" in steps(env[1]) and len(steps(env[1])) == 1

    sources = rb_sources(tmp_path)
    sources.releases["leankey"] = RuntimeError("boom")
    status, _ = rollback(env, up_to_date_adb(), sources)
    assert status == "changed"


# -- rollback fix round 1 ---------------------------------------------------------

REAL_DOWNGRADE = Result(
    False,
    "",
    "adb: failed to install /x.apk: Failure [INSTALL_FAILED_VERSION_DOWNGRADE: Downgrade detected: Update version "
    "code 2850 is older than current 2900]",
    1,
)


def test_rollback_real_adb_failure_format(env, tmp_path):
    apk = tmp_path / APK
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = REAL_DOWNGRADE
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "changed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"pm uninstall {ST}", f"install {apk}"]

    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = Result(
        False, "", "adb: failed to install /x.apk: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures differ]", 1
    )
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d"]
    assert not any(c[0] == "shell" and c[2].startswith("pm uninstall") for c in adb.calls)


def test_rollback_failure_after_uninstall_writes_status(env, tmp_path):
    apk = tmp_path / APK
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    adb.fail_on = {f"install {SER} {apk}"}
    gone = pkgs(PROJ, STOCK, LK)
    full = pkgs(PROJ, STOCK, ST, LK)
    adb.replies["pm list packages"] = [full, full, gone]  # read, backup, read after the failure
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    run = runs(env[1])[0]
    assert run.summary == "SmartTube is now uninstalled; the next apply reinstalls the newest unblocked version"
    with env[1]() as s:
        snaps = list(s.scalars(select(Snapshot).order_by(Snapshot.id)))
    assert len(snaps) == 2 and ST not in snaps[-1].packages["installed"]
    row = status_row(env[1])
    assert row is not None and row.last_run_id == run.id
    assert "install_apk:smarttube" in [e["step_id"] for e in json.loads(row.drift)]

    # a failure before any device change stores no status
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    status, _ = rollback(env, adb, rb_sources(tmp_path))
    assert status == "failed"
    assert status_row(env[1]).last_run_id == run.id


def test_rollback_refuses_system_package(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies[f"pm list packages -s {ST}"] = pkgs(ST)
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    assert runs(env[1])[0].summary == f"SmartTube ({ST}) is a system package and cannot be rolled back"
    assert mutating(adb) == [] and not any(c[0] == "install" for c in adb.calls)
    assert not any(c[0] == "shell" and c[2].startswith("pm uninstall") for c in adb.calls)
    assert steps(env[1]) == {}
    with env[1]() as s:
        assert s.scalars(select(BackupRow)).all() == []

    # the check cannot run: refused too
    adb = up_to_date_adb()
    adb.fail_on = {f"pm list packages -s {ST}"}
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed" and mutating(adb) == []
    assert runs(env[1])[-1].summary.startswith(f"cannot check whether {ST} is a system package")


def test_rollback_launcher_reenables_stock_before_uninstall(env, tmp_path):
    home = f"{ST}/.Home"
    apk = tmp_path / APK
    adb = up_to_date_adb()  # STOCK is disabled
    adb.replies[HOME_CMD] = [f"priority=0\n{h}\n" for h in (home, home, home, home)]
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True, config=launcher_config())
    assert status == "changed"
    assert mutating(adb) == [
        f"am force-stop {ST}",
        f"install {apk} -d",
        f"pm enable --user 0 {STOCK}",
        f"pm uninstall {ST}",
        f"install {apk}",
        f"cmd package set-home-activity {home}",
    ]
    rows = steps(env[1])
    assert list(rows) == [f"enable_pkg:{STOCK}", f"uninstall_pkg:{ST}", "install_apk:smarttube", "set_home:smarttube"]
    assert rows[f"enable_pkg:{STOCK}"].action == "enable_pkg" and rows[f"enable_pkg:{STOCK}"].status == "ok"

    # the stock launcher cannot be enabled: the launcher app is never uninstalled
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    adb.fail_on = {f"pm enable --user 0 {STOCK}"}
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True, config=launcher_config())
    assert status == "failed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"pm enable --user 0 {STOCK}"]

    # -d works: nothing is uninstalled, the stock launcher stays disabled
    adb = up_to_date_adb()
    adb.replies[HOME_CMD] = [f"priority=0\n{h}\n" for h in (home, home, home, home)]
    rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True, config=launcher_config())
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"cmd package set-home-activity {home}"]


def test_rollback_uninstall_failure_checks_package(env, tmp_path):
    apk = tmp_path / APK
    # pm uninstall reports a failure but the package is gone: reinstall
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    adb.fail_on = {f"pm uninstall {ST}"}
    adb.replies[f"pm list packages {ST}"] = ""
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "changed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"pm uninstall {ST}", f"install {apk}"]
    assert f"{ST} is no longer installed" in steps(env[1])[f"uninstall_pkg:{ST}"].output

    # gone, and the reinstall fails: the "now uninstalled" message
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    adb.fail_on = {f"pm uninstall {ST}", f"install {SER} {apk}"}
    adb.replies[f"pm list packages {ST}"] = ""
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    assert runs(env[1])[-1].summary.startswith("SmartTube is now uninstalled")

    # cannot tell: the reinstall is tried (harmless if the app is still there)
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    adb.fail_on = {f"pm uninstall {ST}", f"pm list packages {ST}"}
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "partial"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"pm uninstall {ST}", f"install {apk}"]


def test_rollback_installs_before_recording_uninstall(env, tmp_path, monkeypatch):
    apk = tmp_path / APK
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    seen: dict[str, int] = {}
    record = ex._Runner.record

    def spy(self, step, status, output="", duration_ms=0):
        seen[step.id] = sum(1 for c in adb.calls if c[0] == "install")
        record(self, step, status, output, duration_ms)

    monkeypatch.setattr(ex._Runner, "record", spy)
    rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert seen[f"uninstall_pkg:{ST}"] == 2  # the reinstall already ran when the uninstall row is written


def test_rollback_refuses_installed_version(env, tmp_path):
    adb = up_to_date_adb()
    status, _ = rollback(env, adb, rb_sources(tmp_path, version="29.0"), target="29.0", allow_data_loss=True)
    assert status == "failed"
    assert runs(env[1])[0].summary == "SmartTube 29.0 is already installed"
    assert mutating(adb) == [] and not any(c[0] == "install" for c in adb.calls)
    with env[1]() as s:
        assert s.scalars(select(BackupRow)).all() == []

    # a history URL is only known after the download: refused before any install
    adb = up_to_date_adb()
    sources = default_sources(tmp_path)
    sources.apk_versions["smarttube"] = "29.0"
    status, _ = rollback(env, adb, sources, target="https://example.com/st-29.apk", allow_data_loss=True)
    assert status == "failed"
    assert runs(env[1])[-1].summary == "SmartTube 29.0 is already installed"
    assert not any(c[0] == "install" for c in adb.calls)


def test_rollback_refuses_app_not_installed(env, tmp_path):
    adb = make_adb(
        installed={PROJ, STOCK, LK},
        disabled={BLOAT, STOCK},
        versions={LK: "6.1"},
        anim="0.5",
        imes=f"{GBOARD_IME}\n{LK_IME}\n",
        default_ime=LK_IME,
        home=PROJ_HOME,
    )
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    assert runs(env[1])[0].summary == "SmartTube is not installed; an apply installs it"
    assert mutating(adb) == [] and not any(c[0] == "install" for c in adb.calls)
    assert steps(env[1]) == {}
    with env[1]() as s:
        assert s.scalars(select(BackupRow)).all() == []


def test_rollback_refuses_blocked_version(env, tmp_path):
    # a history URL names its version only after the download: refused after the package check, before any install
    adb = up_to_date_adb()
    sources = default_sources(tmp_path)
    sources.apk_versions["smarttube"] = "28.1"
    url = "https://github.com/yuliskov/SmartTube/releases/download/v28.1/st.apk"
    status, _ = rollback(env, adb, sources, target=url, allow_data_loss=True, config=skip_config("28.1"))
    assert status == "failed"
    msg = "SmartTube 28.1 is blocked; remove it from the blocked versions to roll back to it"
    assert runs(env[1])[0].summary == msg
    assert steps(env[1])["install_apk:smarttube"].status == "failed"
    assert mutating(adb) == [] and not any(c[0] == "install" for c in adb.calls)
    assert sources.stored == []

    # the package check still comes first
    adb = up_to_date_adb()
    sources = default_sources(tmp_path)
    sources.apk_versions["smarttube"] = "28.1"
    sources.packages["smarttube"] = "org.evil"
    status, _ = rollback(env, adb, sources, target=url, config=skip_config("28.1"))
    assert status == "failed"
    assert runs(env[1])[-1].summary == f"APK package org.evil does not match {ST}"


def test_rollback_unknown_uninstall_then_reinstall_failure_says_may(env, tmp_path):
    apk = tmp_path / APK
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    adb.fail_on = {f"pm uninstall {ST}", f"pm list packages {ST}", f"install {SER} {apk}"}
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    msg = "SmartTube may now be uninstalled; the next apply reinstalls the newest unblocked version"
    assert runs(env[1])[0].summary == msg


def test_rollback_wrap_up_db_error_keeps_message(env, tmp_path, monkeypatch, caplog):
    apk = tmp_path / APK
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    adb.fail_on = {f"install {SER} {apk}"}
    snapshot = ex._Runner.snapshot
    calls = {"n": 0}

    def broken(self, state):
        calls["n"] += 1
        if calls["n"] == 1:
            return snapshot(self, state)
        self.add(Snapshot(device=None))  # NOT NULL: the commit fails and the session needs a rollback

    monkeypatch.setattr(ex._Runner, "snapshot", broken)
    status, _ = rollback(env, adb, rb_sources(tmp_path), allow_data_loss=True)
    assert status == "failed"
    run = runs(env[1])[0]
    assert run.status == "failed"
    assert run.summary == "SmartTube is now uninstalled; the next apply reinstalls the newest unblocked version"
    assert "cannot re-read tv after the failed rollback" in caplog.text


def test_check_with_temporary_ime_active_is_in_sync(env, tmp_path):
    # Someone typed from a phone: the remote's IME bridge is active, everything else matches the profile.
    bridge = "com.google.android.tv.remote.service/.ImeBridgeService"
    adb = up_to_date_adb()
    adb.replies["settings get secure default_input_method"] = f"{bridge}\n"
    status, _ = go(env, adb, default_sources(tmp_path), kind="check")
    assert status == "ok"
    assert [r.action for r in steps(env[1]).values()] == ["set_ime"]
    row = status_row(env[1])
    assert json.loads(row.drift) == [] and row.drift_fp == ""
    assert any("temporary keyboard" in w for w in json.loads(row.warnings))


def test_restore_from_profile_without_backup_is_refused(env, tmp_path):
    # no backup was ever written for this device, so the original setting values are unknown:
    # the run must refuse rather than plan a delete_setting for every profile setting
    adb = make_adb(anim="1.0")
    status, events = go(env, adb, default_sources(tmp_path), kind="plan", restore=RestoreSpec("profile", None))
    assert status == "failed"
    assert any("backup" in e.message for e in events if e.level == "error")
    assert "delete_setting:global/anim" not in steps(env[1])


# -- safe updates: force-stop and permission grants ---------------------------

PERM_W = "android.permission.WRITE_EXTERNAL_STORAGE"
PERM_R = "android.permission.READ_EXTERNAL_STORAGE"


def perms_config(permissions: list[str]) -> Config:
    cfg = make_config()
    old = cfg.apps["smarttube"]
    cfg.apps["smarttube"] = App(name=old.name, package=old.package, source=old.source, permissions=permissions)
    return cfg


def dumpsys_with(version: str, granted: list[str]) -> str:
    lines = [f"Package [{ST}] (abc):", f"    versionName={version}", "    runtime permissions:"]
    lines += [f"      {p}: granted={'true' if p in granted else 'false'}, flags=[ USER_SET ]" for p in (PERM_W, PERM_R)]
    return "\n".join(lines) + "\n"


def test_update_force_stops_the_app_before_installing(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = "versionName=28.0\n"
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status == "changed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {tmp_path}/smarttube.apk"]
    assert steps(env[1])["install_apk:smarttube"].status == "ok"


def test_fresh_install_does_not_force_stop(env, tmp_path):
    adb = make_adb(installed={PROJ, STOCK, LK}, versions={LK: "6.1"})
    go(env, adb, default_sources(tmp_path))
    assert steps(env[1])["install_apk:smarttube"].status == "ok"
    assert f"am force-stop {ST}" not in mutating(adb)


def test_force_stop_failure_does_not_fail_the_install(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = "versionName=28.0\n"
    adb.fail_on = {f"am force-stop {ST}"}
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status == "changed"
    row = steps(env[1])["install_apk:smarttube"]
    assert row.status == "ok" and "force-stop" in row.output


def test_missing_permission_is_granted(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = dumpsys_with("29.0", [PERM_R])
    status, _ = go(env, adb, default_sources(tmp_path), config=perms_config([PERM_W, PERM_R]))
    assert status == "changed"
    assert mutating(adb) == [f"pm grant {ST} {PERM_W}"]
    row = steps(env[1])[f"grant_perm:smarttube:{PERM_W}"]
    assert (row.status, row.action, row.target, row.after) == ("ok", "grant_perm", "smarttube", PERM_W)


def test_granted_permission_is_left_alone(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = dumpsys_with("29.0", [PERM_W, PERM_R])
    status, _ = go(env, adb, default_sources(tmp_path), config=perms_config([PERM_W, PERM_R]))
    assert status == "ok"
    assert mutating(adb) == []


def test_failed_grant_fails_its_step_only(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = dumpsys_with("29.0", [])
    adb.fail_on = {f"pm grant {ST} {PERM_W}"}
    status, _ = go(env, adb, default_sources(tmp_path), config=perms_config([PERM_W, PERM_R]))
    assert status == "partial"
    rows = steps(env[1])
    assert rows[f"grant_perm:smarttube:{PERM_W}"].status == "failed"
    assert rows[f"grant_perm:smarttube:{PERM_R}"].status == "ok"


def test_check_with_unresolved_release_keeps_its_drift(env, tmp_path):
    sm = env[1]
    go(env, make_adb(), default_sources(tmp_path), kind="check")
    first = status_row(sm)
    assert "install_apk:smarttube" in {e["step_id"] for e in json.loads(first.drift)}
    sources = default_sources(tmp_path)
    sources.releases["smarttube"] = SourceError("GitHub API 503")
    status, _ = go(env, make_adb(), sources, kind="check")
    assert status == "partial"
    row = status_row(sm)
    assert "install_apk:smarttube" in {e["step_id"] for e in json.loads(row.drift)}
    assert row.drift_fp == first.drift_fp


def test_restore_from_profile_plans_home_back_to_the_replaced_launcher(env, tmp_path):
    settings, _ = env
    old = make_adb()
    old.replies["settings list secure"] = f"default_input_method={GBOARD_IME}\n"
    write_backup(old, SER, "tv", settings.backups_dir, now=datetime(2026, 1, 1))
    adb = make_adb(
        installed={PROJ, STOCK, ST, LK, "com.google.android.inputmethod.latin"},
        disabled={BLOAT, STOCK},
        versions={ST: "29.0", LK: "6.1"},
        anim="0.5",
        default_ime=LK_IME,
        home=PROJ_HOME,
    )
    status, _ = go(env, adb, default_sources(tmp_path), kind="plan", restore=RestoreSpec("profile", None))
    assert status == "ok"
    rows = steps(env[1])
    assert f"enable_pkg:{STOCK}" in rows
    assert rows[f"set_home:{STOCK_HOME}"].after == STOCK_HOME
    assert rows["set_ime:com.google.android.inputmethod.latin"].before == LK_IME


def test_connect_drops_a_stale_offline_transport(env, tmp_path):
    adb = up_to_date_adb()
    adb.states = ["offline"] * 5 + ["device"]
    status, events = go(env, adb, default_sources(tmp_path))
    assert status == "ok"
    calls = [c[0] for c in adb.calls if c[0] in ("connect", "disconnect", "get_state")]
    # offline at t=0, 2, 4, 6: dropped after OFFLINE_GRACE, then connected afresh
    assert calls.count("disconnect") == 1
    i = calls.index("disconnect")
    assert calls[i + 1] == "connect"
    assert any("dropping the stale connection" in e.message for e in events)


def test_connect_never_drops_a_device_waiting_for_authorisation(env, tmp_path):
    adb = up_to_date_adb()
    adb.states = ["unauthorized"] * 10 + ["device"]
    status, _ = go(env, adb, default_sources(tmp_path))
    assert status == "ok"
    assert not any(c[0] == "disconnect" for c in adb.calls)


# -- review fixes: install checks the APK version, rollback per ABI, signer -------------------


def test_install_refuses_an_apk_of_another_version_than_resolved(env, tmp_path):
    # e.g. a URL source that serves a newer (or blocked) version since it was resolved
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = "versionName=28.0\n"
    sources = default_sources(tmp_path)
    sources.apk_versions["smarttube"] = "30.0"
    go(env, adb, sources)
    row = steps(env[1])["install_apk:smarttube"]
    assert row.status == "failed" and "30.0 does not match the resolved release 29.0" in row.output
    assert not any(c[0] == "install" for c in adb.calls)
    assert sources.stored == []


def test_install_refuses_a_blocked_version_read_from_the_apk(env, tmp_path):
    cfg = make_config()
    cfg.apps["smarttube"].skip = ["29.0"]
    adb = make_adb(installed={PROJ, STOCK, LK}, versions={LK: "6.1"})
    sources = default_sources(tmp_path)
    sources.releases["smarttube"] = Release("smarttube", None, "https://example.com/smarttube.apk", None)
    sources.apk_versions["smarttube"] = "29.0"
    go(env, adb, sources, config=cfg)
    row = steps(env[1])["install_apk:smarttube"]
    assert row.status == "failed" and "29.0 is blocked" in row.output
    assert not any(c[0] == "install" and "smarttube" in c[2] for c in adb.calls)


class HistorySources(StubSources):
    def __init__(self, tmp: Path, entries):
        super().__init__(tmp, {"smarttube": rel("smarttube", "29.0")}, {"smarttube": ST})
        self.entries = entries
        self.history_abis: list[str] = []
        self.signers: dict[str, str | None] = {}

    def history(self, app_id, app, abi):
        self.history_abis.append(abi)
        return [e for e in self.entries if e.url.endswith(f"_{abi}.apk")]

    def apk_info(self, path):
        info = super().apk_info(path)
        return dataclasses.replace(info, signer=self.signers.get(path.stem))


def st_asset(tag: str, abi: str) -> str:
    return f"https://github.com/yuliskov/SmartTube/releases/download/{tag}/st_{abi}.apk"


def test_rollback_to_a_tag_matches_the_asset_of_the_device_abi(env, tmp_path):
    from sword.sources.models import HistoryEntry

    entries = [HistoryEntry("v28.1", st_asset("v28.1", a), False, "", None) for a in ("x86", "arm64-v8a")]
    sources = HistorySources(tmp_path, entries)
    sources.apk_versions["smarttube"] = "28.1"
    adb = up_to_date_adb()
    status, _ = go(env, adb, sources, kind="rollback", rollback=RollbackSpec("smarttube", "tag:v28.1", False))
    assert status == "changed"
    assert sources.history_abis == ["arm64-v8a"]
    assert sources.fetched_urls == [st_asset("v28.1", "arm64-v8a")]
    assert sources.stored == [("smarttube", "arm64-v8a", tmp_path / APK, st_asset("v28.1", "arm64-v8a"))]


def test_rollback_to_a_tag_without_an_asset_for_the_abi_fails(env, tmp_path):
    from sword.sources.models import HistoryEntry

    sources = HistorySources(tmp_path, [HistoryEntry("v28.1", st_asset("v28.1", "x86"), False, "", None)])
    adb = up_to_date_adb()
    status, _ = go(env, adb, sources, kind="rollback", rollback=RollbackSpec("smarttube", "tag:v28.1", False))
    assert status == "failed"
    assert "has no asset for arm64-v8a" in steps(env[1])["install_apk:smarttube"].output
    assert mutating(adb) == []


def signer_sources(tmp_path: Path, recorded: str | None, signer: str | None) -> StubSources:
    sources = HistorySources(tmp_path, [])
    sources.cache.add("smarttube", "28.5")
    sources.apk_versions["smarttube"] = "28.5"
    sources.signers["smarttube"] = signer
    sources.cache.signer = lambda app_id, version=None: recorded
    return sources


def test_rollback_refuses_to_uninstall_for_an_apk_of_another_signer(env, tmp_path):
    adb = up_to_date_adb()
    apk = tmp_path / APK
    adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
    sources = signer_sources(tmp_path, "a" * 64, "b" * 64)
    status, _ = rollback(env, adb, sources, allow_data_loss=True)
    assert status == "failed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d"]  # never uninstalled
    row = steps(env[1])["install_apk:smarttube"]
    assert row.status == "failed" and "different certificate" in row.output


def test_rollback_signer_change_allowed_or_unknown_goes_on(env, tmp_path):
    apk = tmp_path / APK
    # an unknown installed signer is refused now (see test_rollback_refuses_with_the_installed_signer_unknown)
    for recorded, signer, allow in (("a" * 64, "b" * 64, True), (None, "b" * 64, True), ("a" * 64, "a" * 64, False)):
        adb = up_to_date_adb()
        adb.replies[f"install {SER} {apk} -d"] = DOWNGRADE
        sources = signer_sources(tmp_path, recorded, signer)
        spec = RollbackSpec("smarttube", "28.5", True, allow_signer_change=allow)
        status, _ = go(env, adb, sources, kind="rollback", rollback=spec)
        assert status == "changed", (recorded, signer, allow)
        assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"pm uninstall {ST}", f"install {apk}"]
