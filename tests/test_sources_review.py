"""Sources fixes: archive extraction per ABI, staging per resolved version, stale GitHub cache, versionCode, signer."""

import io
import json
import time
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from sword.config import App, GithubSource, UrlSource
from sword.sources import SourceError, Sources, apk_info, github
from sword.sources import cache as cache_mod
from sword.sources.apk import ApkInfo, extract_member, native_abis, signer_digest
from sword.sources.cache import ApkCache
from sword.sources.models import compare_versions, is_downgrade, tag_version

FIX = Path(__file__).parent / "fixtures"
APK = FIX / "apk" / "test.apk"
ST = "yuliskov/SmartTube"


@pytest.fixture
def sources(tmp_path):
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        yield Sources(tmp_path / "cache", None, client)


def make_zip(path: Path, members: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return path


# -- archive extraction --------------------------------------------------------


def test_extract_substitutes_abi_and_x86_never_matches_x86_64(tmp_path):
    archive = make_zip(
        tmp_path / "a.zip", {"app-x86_64.apk": b"x86_64", "app-x86.apk": b"x86", "app-arm64-v8a.apk": b"arm"}
    )
    out = tmp_path / "out.apk"
    extract_member(archive, "app-{abi}.apk", out, "x86")
    assert out.read_bytes() == b"x86"
    extract_member(archive, "app-{abi}.apk", out, "x86_64")
    assert out.read_bytes() == b"x86_64"
    with pytest.raises(SourceError, match="no file matching"):
        extract_member(archive, "app-{abi}.apk", out, "armeabi-v7a")
    with pytest.raises(SourceError, match="ABI is unknown"):
        extract_member(archive, "app-{abi}.apk", out, None)


def test_extract_prefers_own_abi_then_universal_and_skips_macos_junk(tmp_path):
    archive = make_zip(
        tmp_path / "a.zip",
        {
            "__MACOSX/._app-arm64-v8a.apk": b"junk",
            "._app.apk": b"junk",
            "out/app-armeabi-v7a.apk": b"v7a",
            "out/app.apk": b"universal",
            "out/app-arm64-v8a.apk": b"arm64",
        },
    )
    out = tmp_path / "out.apk"
    extract_member(archive, "*.apk", out, "arm64-v8a")
    assert out.read_bytes() == b"arm64"
    extract_member(archive, "*.apk", out, "x86")
    assert out.read_bytes() == b"universal"


def test_extract_refuses_split_bundles(tmp_path):
    apks = make_zip(
        tmp_path / "a.apks", {"toc.pb": b"", "splits/base-master.apk": b"b", "splits/base-arm64_v8a.apk": b"s"}
    )
    xapk = make_zip(tmp_path / "a.xapk", {"manifest.json": b"{}", "org.x.apk": b"b", "config.arm64_v8a.apk": b"s"})
    for archive in (apks, xapk):
        with pytest.raises(SourceError, match="split APK bundle"):
            extract_member(archive, "*.apk", tmp_path / "out.apk", "arm64-v8a")


def test_extract_unsupported_zip_is_source_error(tmp_path, monkeypatch):
    archive = make_zip(tmp_path / "a.zip", {"app.apk": b"x"})

    def unsupported(*a, **kw):
        raise NotImplementedError("That compression method is not supported")

    monkeypatch.setattr(zipfile.ZipFile, "open", unsupported)
    with pytest.raises(SourceError, match="compression method"):
        extract_member(archive, "*.apk", tmp_path / "out.apk", "x86")


@respx.mock
def test_failed_extraction_leaves_no_temp_file(sources, monkeypatch):
    url = "https://example.org/app.zip"
    respx.get(url).respond(content=make_zip_bytes({"app.apk": b"x"}))

    def encrypted(*a, **kw):
        raise RuntimeError("File is encrypted, password required for extraction")

    monkeypatch.setattr(zipfile.ZipFile, "open", encrypted)
    app = App(name="x", package="p.q", source=UrlSource(url=url, extract="*.apk"))
    with pytest.raises(SourceError, match="encrypted"):
        sources.resolve("x", app, "x86")
    assert [p.name for p in (sources.cache_dir / "apk").iterdir()] == []


def make_zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


@respx.mock
def test_archive_member_is_picked_per_device_abi(sources):
    url = "https://example.org/app.zip"
    apk = APK.read_bytes()
    respx.get(url).respond(content=make_zip_bytes({"app-arm64-v8a.apk": apk, "app-x86.apk": b"not an apk"}))
    app = App(name="x", package="p.q", source=UrlSource(url=url, extract="app-{abi}.apk"))
    rel = sources.resolve("x", app, "arm64-v8a")
    assert rel.version == "1.2.3" and rel.abi == "arm64-v8a"
    assert sources.fetch_apk(rel, "app-{abi}.apk").read_bytes() == apk
    with pytest.raises(SourceError, match="manifest"):
        sources.resolve("x", app, "x86")  # its own staging file: not the arm64 APK


def test_find_asset_x86_does_not_pick_x86_64():
    rel = {
        "assets": [
            {"browser_download_url": "https://github.com/o/r/releases/download/1/app-x86_64.apk"},
            {"browser_download_url": "https://github.com/o/r/releases/download/1/app-x86.apk"},
        ]
    }
    assert github.find_asset(rel, "o/r", [r"app-{abi}\.apk$"], "x86").endswith("app-x86.apk")
    assert github.find_asset(rel, "o/r", [r"app-{abi}"], "x86").endswith("app-x86.apk")
    assert github.find_asset(rel, "o/r", [r"app-{abi}"], "x86_64").endswith("app-x86_64.apk")


# -- v1 cache migration ----------------------------------------------------------


def test_migrate_v1_derives_the_abi_from_native_libraries(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_mod, "apk_info", lambda p: ApkInfo("org.x", p.stem[:1] + ".0"))
    root = tmp_path / "cache" / "apk"
    make_zip(root / ("1" * 64 + ".apk"), {"AndroidManifest.xml": b"", "lib/armeabi-v7a/libx.so": b""})
    make_zip(root / ("2" * 64 + ".apk"), {"AndroidManifest.xml": b"", "classes.dex": b""})
    make_zip(root / ("3" * 64 + ".apk"), {"lib/x86/a.so": b"", "lib/arm64-v8a/a.so": b""})
    cache = ApkCache(root)
    assert cache.migrate_v1(tmp_path / "cache", lambda p: "app") == 3
    assert {e.version: e.abi for e in cache.entries("app")} == {
        "1.0": "armeabi-v7a",
        "2.0": "universal",
        "3.0": "universal",  # a fat APK runs on either
    }
    assert native_abis(make_zip(tmp_path / "x.apk", {"lib/x86_64/a.so": b""})) == {"x86_64"}


# -- GitHub: stale cache and secondary rate limit --------------------------------


def api(repo: str) -> str:
    return f"https://api.github.com/repos/{repo}/releases/latest"


@respx.mock
def test_stale_release_is_used_when_github_fails(sources, monkeypatch):
    route = respx.get(api("o/r"))
    route.side_effect = [httpx.Response(200, json={"tag_name": "1.0", "assets": []}), httpx.ConnectError("offline")]
    assert github.latest_release(sources.client, sources.cache_dir, "o/r", None)["tag_name"] == "1.0"
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 7200)  # expired
    assert github.latest_release(sources.client, sources.cache_dir, "o/r", None)["tag_name"] == "1.0"
    assert route.call_count == 2
    hist = respx.get("https://api.github.com/repos/o/r/releases").mock(side_effect=httpx.ConnectError("offline"))
    with pytest.raises(SourceError):  # nothing cached: the error stands
        github.release_history(sources.client, sources.cache_dir, "o/r", None)
    path = sources.cache_dir / "releases" / "o__r__history.json"
    path.write_text(json.dumps({"fetched_at": 0, "releases": [{"tag_name": "0.9"}]}))
    assert github.release_history(sources.client, sources.cache_dir, "o/r", None) == [{"tag_name": "0.9"}]
    assert hist.call_count == 2


@respx.mock
def test_secondary_rate_limit_honours_retry_after(sources, monkeypatch):
    monkeypatch.setattr(github, "_backoff_until", 0.0)
    route = respx.get(api("o/r")).respond(
        403, headers={"Retry-After": "120"}, json={"message": "You have exceeded a secondary rate limit"}
    )
    with pytest.raises(SourceError, match="secondary rate limit.*retry in 120 s"):
        github.fetch_latest(sources.client, "o/r", None)
    with pytest.raises(SourceError, match="wait before the next request"):
        github.fetch_latest(sources.client, "o/r", None)
    assert route.call_count == 1  # no request while GitHub asked to wait
    monkeypatch.setattr(github, "_backoff_until", 0.0)
    respx.get(api("a/b")).respond(403, text="You have exceeded a secondary rate limit.")
    with pytest.raises(SourceError, match="secondary rate limit.*retry in 60 s"):
        github.fetch_latest(sources.client, "a/b", None)
    monkeypatch.setattr(github, "_backoff_until", 0.0)
    respx.get(api("c/d")).respond(403, json={"message": "Resource not accessible"})
    with pytest.raises(SourceError, match="HTTP 403$"):
        github.fetch_latest(sources.client, "c/d", None)


# -- unblocked resolution: cache and history merged --------------------------------


def releases_api(repo: str) -> str:
    return f"https://api.github.com/repos/{repo}/releases"


def asset_url(tag: str, repo: str = ST) -> str:
    return f"https://github.com/{repo}/releases/download/{tag}/SmartTube_{tag}_arm64-v8a.apk"


def gh_release(tag: str, prerelease: bool = False) -> dict:
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "published_at": "",
        "assets": [{"name": "a", "browser_download_url": asset_url(tag)}],
    }


@pytest.fixture
def fake_apks(monkeypatch):
    import sword.sources as sources_mod

    def info(path: Path) -> ApkInfo:
        try:
            package, version = path.read_text().split("|")
        except (ValueError, UnicodeDecodeError) as e:
            raise SourceError("unreadable") from e
        return ApkInfo(package, version)

    monkeypatch.setattr(cache_mod, "apk_info", info)
    monkeypatch.setattr(sources_mod, "apk_info", info)


def fake_apk(tmp_path: Path, version: str) -> Path:
    p = tmp_path / "src" / f"{version}.apk"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"org.x|{version}")
    return p


def smarttube(skip: list[str]) -> App:
    return App(name="S", package="org.x", source=GithubSource(github=ST, assets=[r"_{abi}\.apk$"]), skip=skip)


@respx.mock
def test_resolve_unblocked_prefers_a_newer_history_release_over_an_older_cached_apk(sources, fake_apks, tmp_path):
    respx.get(releases_api(ST)).respond(json=[gh_release("26.0"), gh_release("25.12"), gh_release("25.10")])
    respx.get(asset_url("26.0")).respond(content=b"org.x|26.0")
    respx.get(asset_url("25.12")).respond(content=b"org.x|25.12")
    sources.store("st", "arm64-v8a", fake_apk(tmp_path, "25.10"), asset_url("25.10"))
    rel = sources.resolve_unblocked("st", smarttube(["26.0"]), "arm64-v8a")
    assert (rel.version, rel.url) == ("25.12", asset_url("25.12"))
    # the cache holds something newer than every unblocked release: the cache wins, no second download
    sources.store("st", "arm64-v8a", fake_apk(tmp_path, "25.13"), asset_url("25.13"))
    rel = sources.resolve_unblocked("st", smarttube(["26.0"]), "arm64-v8a")
    assert rel.version == "25.13"


@respx.mock
def test_resolve_unblocked_skips_cached_prereleases_and_other_sources(sources, fake_apks, tmp_path):
    respx.get(releases_api(ST)).respond(json=[gh_release("26.0"), gh_release("25.14", prerelease=True)])
    respx.get(asset_url("26.0")).respond(content=b"org.x|26.0")
    sources.store("st", "arm64-v8a", fake_apk(tmp_path, "25.14"), asset_url("25.14"))  # a rolled-back pre-release
    sources.store("st", "arm64-v8a", fake_apk(tmp_path, "25.13"), asset_url("25.13", "someone/fork"))
    sources.store("st", "arm64-v8a", fake_apk(tmp_path, "25.11"), "https://example.org/st.apk")
    sources.store("st", "arm64-v8a", fake_apk(tmp_path, "25.10"), asset_url("25.10"))
    rel = sources.resolve_unblocked("st", smarttube(["26.0"]), "arm64-v8a")
    assert rel is not None and (rel.version, rel.url) == ("25.10", asset_url("25.10"))


# -- staging per resolved version -------------------------------------------------


@respx.mock
def test_a_later_resolve_of_a_url_source_does_not_swap_the_file_of_an_earlier_one(sources, fake_apks):
    url = "https://example.org/a.apk"
    route = respx.get(url)
    route.side_effect = [httpx.Response(200, content=b"org.x|1.0"), httpx.Response(200, content=b"org.x|2.0")]
    app = App(name="u", package="org.x", source=UrlSource(url=url))
    first = sources.resolve("u", app, "x86")
    second = sources.resolve("u", app, "x86")  # the server now serves 2.0
    assert (first.version, second.version) == ("1.0", "2.0")
    assert sources.fetch_apk(first, None).read_text() == "org.x|1.0"
    assert sources.fetch_apk(second, None).read_text() == "org.x|2.0"
    assert route.call_count == 2


# -- versionCode and signer ----------------------------------------------------------


def test_apk_info_reads_version_code():
    info = apk_info(APK)
    assert info.version_code == 1 and info.signer is None  # the fixture APK is unsigned


@respx.mock
def test_resolve_carries_the_version_code(sources):
    respx.get("https://example.org/app.apk").respond(content=APK.read_bytes())
    app = App(name="x", package="p.q", source=UrlSource(url="https://example.org/app.apk"))
    assert sources.resolve("x", app, "x86").version_code == 1


def test_compare_versions_and_downgrade():
    assert compare_versions("1.10", "1.9") == 1
    assert compare_versions("1.0", "2.0", 7, 5) == 1  # versionCode decides
    assert compare_versions("beta-a", "beta-b") is None
    assert compare_versions("x", "x") == 0
    assert is_downgrade("2.0", "1.0") and not is_downgrade("1.0", "2.0")
    assert is_downgrade("2.0", "1.0", 1, 9) is False
    assert is_downgrade("beta-a", "beta-b") is True  # unknown order: never risk a downgrade
    assert is_downgrade("beta-a", "beta-b", None, 12) is False  # Android refuses a lower versionCode itself
    assert tag_version("v1.2.3") == "1.2.3" and tag_version("version") == "version"


class FakeSignedApk:
    def __init__(self, v3=(), v2=(), v1=()):
        self.v3, self.v2, self.v1 = list(v3), list(v2), dict(v1)

    def get_certificates_der_v3(self):
        return self.v3

    def get_certificates_der_v2(self):
        return self.v2

    def get_signature_names(self):
        return list(self.v1)

    def get_certificate_der(self, name):
        return self.v1[name]


def test_signer_digest_prefers_v3_v2_then_v1():
    import hashlib

    h = lambda b: hashlib.sha256(b).hexdigest()
    assert signer_digest(FakeSignedApk(v3=[b"A"], v2=[b"B"], v1={"META-INF/C.RSA": b"C"})) == h(b"A")
    assert signer_digest(FakeSignedApk(v2=[b"B", b"A"])) == ",".join(sorted([h(b"A"), h(b"B")]))
    assert signer_digest(FakeSignedApk(v1={"META-INF/C.RSA": b"C"})) == h(b"C")
    assert signer_digest(FakeSignedApk()) is None


def test_cache_records_version_code_and_signer_and_orders_by_code(tmp_path, monkeypatch):
    infos = {
        "a": ApkInfo("org.x", "2.0-beta", version_code=20, signer="s1"),
        "b": ApkInfo("org.x", "10.0", version_code=5),
    }
    monkeypatch.setattr(cache_mod, "apk_info", lambda p: infos[p.read_text()])
    cache = ApkCache(tmp_path / "apk")
    for name in ("b", "a"):
        src = tmp_path / f"{name}.apk"
        src.write_text(name)
        cache.store("app", "universal", src, "")
    entries = ApkCache(tmp_path / "apk").entries("app")  # read back from index.json
    assert [(e.version, e.version_code, e.signer) for e in entries] == [("2.0-beta", 20, "s1"), ("10.0", 5, None)]
    assert cache.signer("app", "2.0-beta") == "s1"
    assert cache.signer("app", "10.0") is None  # unsigned: never another version's signer
    assert cache.signer("app", "3.0") is None  # not cached: unknown, not the newest entry's signer
    assert cache.signer("other", "1.0") is None
