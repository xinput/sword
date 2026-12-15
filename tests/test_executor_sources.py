# ruff: noqa: F811 - the imported fixtures are parameters here
"""Executor install / rollback against the sources: versionCode check, cache store timing, signer check,
rollback targets cached for another ABI, blocked latest releases of installed apps."""

import dataclasses
from pathlib import Path

from test_executor import (  # noqa: F401 - env is a fixture
    APK,
    DOWNGRADE,
    SER,
    ST,
    StubSources,
    default_sources,
    env,
    go,
    make_config,
    mutating,
    rel,
    steps,
    up_to_date_adb,
)

from sword.adb import FakeAdb, Result
from sword.executor import RollbackSpec
from sword.sources import ApkInfo, Release
from sword.sources.models import HistoryEntry

ASSET = "https://github.com/yuliskov/SmartTube/releases/download/v28.5/st_arm64-v8a.apk"


class CodeSources(StubSources):
    """StubSources whose APKs carry a versionCode and a signer; the installed APK pulled from the device is
    `base.apk`."""

    def __init__(self, tmp: Path):
        base = default_sources(tmp)
        super().__init__(tmp, base.releases, base.packages)
        self.codes: dict[str, int] = {}
        self.signers: dict[str, str | None] = {}
        self.device_signer: str | None = None
        self.entries: list[HistoryEntry] = []
        self.history_calls: list[str] = []

    def apk_info(self, path: Path) -> ApkInfo:
        if path.name == "base.apk":
            return ApkInfo(ST, "29.0", signer=self.device_signer)
        info = super().apk_info(path)
        return dataclasses.replace(info, version_code=self.codes.get(path.stem), signer=self.signers.get(path.stem))

    def history(self, app_id, app, abi):
        self.history_calls.append(abi)
        return self.entries


class PullAdb(FakeAdb):
    """A FakeAdb whose pull writes the file (or fails when `pull_ok` is False)."""

    pull_ok = True

    def pull(self, serial: str, remote: str, local: Path, timeout: float | None = None) -> Result:
        self.calls.append(("pull", serial, remote, str(local)))
        if not self.pull_ok:
            return Result(False, "", "failed", 1)
        Path(local).write_text("installed apk")
        return Result(True, "", "", 0)


def pull_adb() -> PullAdb:
    adb = PullAdb()
    adb.replies = dict(up_to_date_adb().replies)
    adb.replies[f"dumpsys package {ST}"] = "versionName=28.0\n"
    adb.replies[f"pm path {ST}"] = f"package:/data/app/~~x/{ST}-1/base.apk\npackage:/data/app/~~x/split.apk\n"
    return adb


# -- install -----------------------------------------------------------------------------------


def test_install_refuses_another_build_of_the_resolved_version(env, tmp_path):
    # a rebuild under the same versionName: the cached older build must not be installed (and "updated" forever)
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = "versionName=28.0\n"
    sources = CodeSources(tmp_path)
    sources.releases["smarttube"] = dataclasses.replace(rel("smarttube", "29.0"), version_code=11)
    sources.codes["smarttube"] = 10
    go(env, adb, sources)
    row = steps(env[1])["install_apk:smarttube"]
    assert row.status == "failed" and "versionCode 10 does not match the resolved release 29.0 (11)" in row.output
    assert not any(c[0] == "install" and "smarttube" in c[2] for c in adb.calls)
    assert sources.stored == []
    # the same build installs
    sources.codes["smarttube"] = 11
    go(env, adb, sources)
    assert [s[0] for s in sources.stored] == ["smarttube"]


def test_install_stores_the_apk_only_after_android_accepted_it(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = "versionName=28.0\n"
    apk = tmp_path / APK
    adb.replies[f"install {SER} {apk}"] = "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures do not match]\n"
    sources = default_sources(tmp_path)
    go(env, adb, sources)
    assert steps(env[1])["install_apk:smarttube"].status == "failed"
    assert sources.stored == []  # never a rollback target, never the recorded signer


# -- rollback: signer ----------------------------------------------------------------------------


def signer_rollback(env, tmp_path, adb, *, device_signer, allow=False, recorded=None):
    sources = CodeSources(tmp_path)
    sources.cache.add("smarttube", "28.5")
    sources.apk_versions["smarttube"] = "28.5"
    sources.signers["smarttube"] = "b" * 64
    sources.device_signer = device_signer
    sources.cache.signer = lambda app_id, version: recorded if version == "28.0" else None
    adb.replies[f"install {SER} {tmp_path / APK} -d"] = DOWNGRADE
    spec = RollbackSpec("smarttube", "28.5", True, allow_signer_change=allow)
    status, _ = go(env, adb, sources, kind="rollback", rollback=spec)
    return status, sources


def test_rollback_reads_the_installed_signer_from_the_device(env, tmp_path):
    apk = tmp_path / APK
    adb = pull_adb()
    status, _ = signer_rollback(env, tmp_path, adb, device_signer="a" * 64)
    assert status == "failed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d"]  # never uninstalled
    assert ("pull", SER, f"/data/app/~~x/{ST}-1/base.apk") == adb.calls[-1][:3]
    assert "different certificate" in steps(env[1])["install_apk:smarttube"].output

    adb = pull_adb()
    status, _ = signer_rollback(env, tmp_path, adb, device_signer="b" * 64)
    assert status == "changed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d", f"pm uninstall {ST}", f"install {apk}"]


def test_rollback_refuses_with_the_installed_signer_unknown(env, tmp_path):
    apk = tmp_path / APK
    adb = pull_adb()
    adb.pull_ok = False
    status, _ = signer_rollback(env, tmp_path, adb, device_signer=None)
    assert status == "failed"
    assert mutating(adb) == [f"am force-stop {ST}", f"install {apk} -d"]
    assert "cannot tell who signed the installed SmartTube 28.0" in steps(env[1])["install_apk:smarttube"].output
    # allowed: it goes on
    adb = pull_adb()
    adb.pull_ok = False
    status, _ = signer_rollback(env, tmp_path, adb, device_signer=None, allow=True)
    assert status == "changed"


def test_rollback_uses_the_signer_recorded_for_exactly_the_installed_version(env, tmp_path):
    adb = pull_adb()
    status, _ = signer_rollback(env, tmp_path, adb, device_signer="b" * 64, recorded="a" * 64)
    assert status == "failed"  # the recorded signer of 28.0 wins over the device read
    assert not any(c[0] == "pull" for c in adb.calls)


def test_rollback_stores_a_downloaded_target_only_after_it_installed(env, tmp_path):
    sources = CodeSources(tmp_path)
    sources.entries = [HistoryEntry("v28.5", ASSET, False, "", None)]
    sources.apk_versions["smarttube"] = "28.5"
    adb = up_to_date_adb()
    adb.replies[f"install {SER} {tmp_path / APK} -d"] = "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]\n"
    status, _ = go(env, adb, sources, kind="rollback", rollback=RollbackSpec("smarttube", "tag:v28.5", True))
    assert status == "failed" and sources.stored == []
    adb = up_to_date_adb()
    status, _ = go(env, adb, sources, kind="rollback", rollback=RollbackSpec("smarttube", "tag:v28.5", True))
    assert status == "changed" and sources.stored == [("smarttube", "arm64-v8a", tmp_path / APK, ASSET)]


# -- rollback: cached for another ABI ------------------------------------------------------------


def test_rollback_to_a_version_cached_for_another_abi_uses_the_release(env, tmp_path):
    sources = CodeSources(tmp_path)
    sources.cache.add("smarttube", "28.5", abi="armeabi-v7a")
    sources.entries = [
        HistoryEntry("v28.6", ASSET.replace("28.5", "28.6"), False, "", None, "28.6"),
        HistoryEntry("v28.5", ASSET, False, "", None, None),  # version unknown: the tag stands in
    ]
    sources.apk_versions["smarttube"] = "28.5"
    adb = up_to_date_adb()
    status, _ = go(env, adb, sources, kind="rollback", rollback=RollbackSpec("smarttube", "28.5", False))
    assert status == "changed"
    assert sources.history_calls == ["arm64-v8a"]
    assert sources.fetched_urls == [ASSET]
    assert sources.stored == [("smarttube", "arm64-v8a", tmp_path / APK, ASSET)]


def test_rollback_to_a_version_in_neither_cache_nor_history_fails(env, tmp_path):
    sources = CodeSources(tmp_path)
    sources.cache.add("smarttube", "28.5", abi="armeabi-v7a")
    adb = up_to_date_adb()
    status, _ = go(env, adb, sources, kind="rollback", rollback=RollbackSpec("smarttube", "28.5", False))
    assert status == "failed" and mutating(adb) == []
    assert "28.5 is not in the APK cache for arm64-v8a" in steps(env[1])["install_apk:smarttube"].output


# -- blocked latest release of an installed app --------------------------------------------------


def blocked_config():
    cfg = make_config()
    cfg.apps["smarttube"].skip = ["29.0"]
    return cfg


def test_installed_app_moves_to_the_newest_unblocked_version(env, tmp_path):
    adb = up_to_date_adb()
    adb.replies[f"dumpsys package {ST}"] = "versionName=28.0\n"
    sources = default_sources(tmp_path)
    sources.unblocked["smarttube"] = Release("smarttube", "28.6", "https://example.com/st-28.6.apk", None)
    sources.apk_versions["smarttube"] = "28.6"
    go(env, adb, sources, config=blocked_config())
    row = steps(env[1])["install_apk:smarttube"]
    assert row.status == "ok" and (row.before, row.after) == ("28.0", "28.6")
    assert sources.fetched_urls == ["https://example.com/st-28.6.apk"]


def test_installed_app_is_never_downgraded_to_the_newest_unblocked_version(env, tmp_path):
    # installed 29.0 is itself blocked; the newest unblocked one is older: the planner's guard keeps it
    adb = up_to_date_adb()
    sources = default_sources(tmp_path)
    sources.unblocked["smarttube"] = Release("smarttube", "28.0", "https://example.com/st-28.0.apk", None)
    _, events = go(env, adb, sources, config=blocked_config())
    assert "install_apk:smarttube" not in steps(env[1])
    assert not any(c[0] == "install" for c in adb.calls)
    assert any("not downgrading" in e.message for e in events)
