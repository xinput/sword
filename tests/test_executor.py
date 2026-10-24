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
from sword.executor import Event, RestoreSpec, RunRequest, run_device
from sword.settings import Settings
from sword.sources import ApkInfo, Release, SourceError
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


class StubSources:
    def __init__(self, tmp: Path, releases: dict[str, Release | Exception], packages: dict[str, str]):
        self.tmp = tmp
        self.releases = releases
        self.packages = packages
        self.fetch_errors: dict[str, Exception] = {}
        self.resolved: list[tuple[str, str]] = []
        self.fetched: list[tuple[str, str | None]] = []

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
        if release.app_id in self.fetch_errors:
            raise self.fetch_errors[release.app_id]
        p = self.tmp / f"{release.app_id}.apk"
        p.write_text("apk")
        return p

    def apk_info(self, path: Path) -> ApkInfo:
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
            out.append(f"install {c[2]}")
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


def go(env, adb, sources, kind="apply", config=None, restore=None, emit=None, clock=None, trigger="manual"):
    settings, sm = env
    events: list[Event] = []
    clock = clock or Clock()
    status = run_device(
        RunRequest(kind=kind, device="tv", trigger=trigger, restore=restore),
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
