import json
import re
import time
from pathlib import Path

import httpx
import pytest
import respx

from sword.config import App, GithubSource, PlaystoreSource, UrlSource
from sword.sources import Release, SourceError, Sources, apk_info, list_release_assets, suggest_source

FIX = Path(__file__).parent / "fixtures"
APK = FIX / "apk" / "test.apk"
TARBALL = FIX / "apk" / "test.tar.gz"

SMARTTUBE = ["SmartTube_stable_.*_{abi}\\.apk$", "SmartTube_stable_.*_universal\\.apk$"]


def gh_fixture(name: str) -> dict:
    return json.loads((FIX / "github" / f"{name}.json").read_text())


def api(repo: str) -> str:
    return f"https://api.github.com/repos/{repo}/releases/latest"


def github_app(repo: str, assets: list[str], extract: str | None = None) -> App:
    return App(name="x", package="p.q", source=GithubSource(github=repo, assets=assets, extract=extract))


@pytest.fixture
def sources(tmp_path):
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        yield Sources(tmp_path / "cache", None, client)


def test_apk_info():
    info = apk_info(APK)
    assert (info.package, info.version_name) == ("org.example.test", "1.2.3")


@respx.mock
def test_github_first_matching_pattern_wins(sources):
    respx.get(api("yuliskov/SmartTube")).respond(json=gh_fixture("smarttube"))
    dl = respx.get(url__regex=r"https://github\.com/.*\.apk").respond(content=APK.read_bytes())
    app = github_app("yuliskov/SmartTube", SMARTTUBE)

    arm = sources.resolve("smarttube", app, "arm64-v8a")
    assert arm.url.endswith("SmartTube_stable_25.12_arm64-v8a.apk")
    assert arm.tag == "25.12"
    x86 = sources.resolve("smarttube", app, "x86")
    assert x86.url.endswith("SmartTube_stable_25.12_universal.apk")
    assert dl.call_count == 2


@respx.mock
def test_github_no_match_message(sources):
    respx.get(api("truefedex/tv-bro")).respond(json=gh_fixture("tvbro"))
    app = github_app("truefedex/tv-bro", ["generic-geckoIncluded-{abi}\\.apk$", "generic-geckoExcluded\\.apk$"])
    with pytest.raises(SourceError) as e:
        sources.resolve("tvbro", app, "arm64-v8a")
    msg = str(e.value)
    assert "generic-geckoIncluded-{abi}" in msg
    assert "generic-geckoExcluded" in msg
    assert "truefedex/tv-bro" in msg
    assert "v2.0.0" in msg


@respx.mock
def test_version_read_from_apk_and_cached(sources):
    api_route = respx.get(api("yuliskov/LeanKeyboard")).respond(json=gh_fixture("leankey"))
    dl = respx.get(url__regex=r"https://github\.com/.*\.apk").respond(content=APK.read_bytes())
    app = github_app("yuliskov/LeanKeyboard", ["\\.apk$"])

    first = sources.resolve("leankey", app, "arm64-v8a")
    assert first.version == "1.2.3"
    n_calls = len(respx.calls)
    second = sources.resolve("leankey", app, "arm64-v8a")
    assert second == first
    assert len(respx.calls) == n_calls
    assert api_route.call_count == 1
    assert dl.call_count == 1


@respx.mock
def test_version_cache_survives_release_cache_expiry(tmp_path, monkeypatch):
    api_route = respx.get(api("yuliskov/LeanKeyboard")).respond(json=gh_fixture("leankey"))
    dl = respx.get(url__regex=r"https://github\.com/.*\.apk").respond(content=APK.read_bytes())
    app = github_app("yuliskov/LeanKeyboard", ["\\.apk$"])
    with httpx.Client() as client:
        s = Sources(tmp_path / "cache", None, client)
        s.resolve("leankey", app, "x86")
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + 3601)
        assert s.resolve("leankey", app, "x86").version == "1.2.3"
    assert api_route.call_count == 2
    assert dl.call_count == 1


@respx.mock
def test_tar_gz_extract(sources):
    respx.get(api("edde746/plezy")).respond(json=gh_fixture("plezy"))
    respx.get(url__regex=r".*plezy-android-arm64-v8a\.tar\.gz").respond(content=TARBALL.read_bytes())
    app = github_app("edde746/plezy", ["/plezy-android-{abi}\\.tar\\.gz$"], extract="*.apk")

    release = sources.resolve("plezy", app, "arm64-v8a")
    assert release.version == "1.2.3"
    path = sources.fetch_apk(release, "*.apk")
    assert path.read_bytes() == APK.read_bytes()
    assert path.parent.name == "apk"


@respx.mock
def test_extract_no_match(sources):
    respx.get(api("edde746/plezy")).respond(json=gh_fixture("plezy"))
    respx.get(url__regex=r".*plezy-android-arm64-v8a\.tar\.gz").respond(content=TARBALL.read_bytes())
    app = github_app("edde746/plezy", ["/plezy-android-{abi}\\.tar\\.gz$"], extract="*.nope")
    with pytest.raises(SourceError, match=r"\*\.nope"):
        sources.resolve("plezy", app, "arm64-v8a")


@respx.mock
def test_url_source_etag(sources):
    url = "https://example.org/app.apk"
    route = respx.get(url)
    route.side_effect = [
        httpx.Response(
            200, content=APK.read_bytes(), headers={"ETag": '"abc"', "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"}
        ),
        httpx.Response(304),
    ]
    app = App(name="x", package="p.q", source=UrlSource(url=url))

    first = sources.resolve("u", app, "x86")
    assert first.version == "1.2.3"
    second = sources.resolve("u", app, "x86")
    assert second.version == "1.2.3"
    assert second.url == first.url
    sent = route.calls[1].request.headers
    assert sent["If-None-Match"] == '"abc"'
    assert sent["If-Modified-Since"] == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert "If-None-Match" not in route.calls[0].request.headers
    assert sources.fetch_apk(second, None).read_bytes() == APK.read_bytes()


@respx.mock
def test_url_source_changed_redownloads(sources):
    url = "https://example.org/app.apk"
    route = respx.get(url).respond(content=APK.read_bytes(), headers={"ETag": '"abc"'})
    app = App(name="x", package="p.q", source=UrlSource(url=url))
    sources.resolve("u", app, "x86")
    sources.resolve("u", app, "x86")
    assert route.call_count == 2


@respx.mock
def test_rate_limit_message(sources):
    respx.get(api("yuliskov/SmartTube")).respond(403, headers={"X-RateLimit-Remaining": "0"})
    with pytest.raises(SourceError, match="GITHUB_TOKEN"):
        sources.resolve("smarttube", github_app("yuliskov/SmartTube", SMARTTUBE), "x86")


@respx.mock
def test_rate_limit_429(sources):
    respx.get(api("a/b")).respond(429, headers={"X-RateLimit-Remaining": "0"})
    with pytest.raises(SourceError, match="GITHUB_TOKEN"):
        sources.resolve("x", github_app("a/b", ["x"]), "x86")


@respx.mock
def test_http_error_names_url_and_status(sources):
    respx.get(api("a/b")).respond(404)
    with pytest.raises(SourceError) as e:
        sources.resolve("x", github_app("a/b", ["x"]), "x86")
    assert api("a/b") in str(e.value)
    assert "404" in str(e.value)


@respx.mock
def test_download_error_names_url_and_status(sources):
    respx.get(api("yuliskov/LeanKeyboard")).respond(json=gh_fixture("leankey"))
    respx.get(url__regex=r"https://github\.com/.*\.apk").respond(500)
    with pytest.raises(SourceError) as e:
        sources.resolve("leankey", github_app("yuliskov/LeanKeyboard", ["\\.apk$"]), "x86")
    assert "LeanKeyboard_6.1.apk" in str(e.value)
    assert "500" in str(e.value)


@respx.mock
def test_network_error_is_source_error(sources):
    respx.get(api("a/b")).mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(SourceError, match="api.github.com"):
        sources.resolve("x", github_app("a/b", ["x"]), "x86")


@respx.mock
def test_token_sent_only_when_set(tmp_path):
    route = respx.get(api("a/b")).respond(404)
    for token in (None, "tok"):
        with httpx.Client() as client, pytest.raises(SourceError):
            Sources(tmp_path / "c", token, client).resolve("x", github_app("a/b", ["x"]), "x86")
    assert "Authorization" not in route.calls[0].request.headers
    assert route.calls[1].request.headers["Authorization"] == "Bearer tok"


@respx.mock
def test_playstore_source(sources):
    app = App(name="x", package="p.q", source=PlaystoreSource(playstore=True))
    release = sources.resolve("ps", app, "x86")
    assert release == Release("ps", None, "", None, playstore=True)
    assert len(respx.calls) == 0
    with pytest.raises(SourceError):
        sources.fetch_apk(release, None)


def test_suggest_source_generalizes_version_and_abi():
    names = [
        "SmartTube_stable_25.12_arm64-v8a.apk",
        "SmartTube_stable_25.12_armeabi-v7a.apk",
        "SmartTube_stable_25.12_universal.apk",
    ]
    s = suggest_source(names, "arm64-v8a")
    assert s.patterns == ["SmartTube_stable_[\\d.]+_{abi}\\.apk$", "SmartTube_stable_[\\d.]+_universal\\.apk$"]
    assert s.extract is None


def test_suggest_source_prefers_tv_apk_and_skips_other_files():
    names = [
        "build-manifest.json",
        "moonfin-web-v2.7.0.tar.gz",
        "moonfin-web-v2.7.0.tar.gz.sha256",
        "Moonfin_AndroidTV_v2.7.0.apk",
        "Moonfin_Android_v2.7.0.apk",
        "Moonfin_Windows_v2.7.0.exe",
        "Moonfin_macOS_v2.7.0.dmg",
    ]
    s = suggest_source(names, "arm64-v8a")
    assert s.patterns == ["Moonfin_AndroidTV_v[\\d.]+\\.apk$"]
    assert s.extract is None
    assert re.search(s.patterns[0], "Moonfin_AndroidTV_v2.8.10.apk")  # still matches the next release


def test_suggest_source_android_archive_gets_extract():
    names = ["plezy-android-arm64-v8a.tar.gz", "plezy-android-armeabi-v7a.tar.gz", "plezy-ios.ipa"]
    s = suggest_source(names, "arm64-v8a")
    assert s.patterns == ["plezy\\-android\\-{abi}\\.tar\\.gz$"]
    assert s.extract == "*.apk"


def test_suggest_source_falls_back_to_compatible_abi():
    names = ["tv-bro-src.zip", "generic-geckoIncluded-armeabi-v7a.apk"]
    assert suggest_source(names, "arm64-v8a").patterns == ["generic\\-geckoIncluded\\-armeabi\\-v7a\\.apk$"]
    assert suggest_source(["notes.txt"], "arm64-v8a").patterns == []


@respx.mock
def test_list_release_assets():
    respx.get(api("yuliskov/SmartTube")).respond(json=gh_fixture("smarttube"))
    tag, names = list_release_assets("yuliskov/SmartTube")
    assert tag == "25.12"
    assert names[0] == "SmartTube_stable_25.12_arm64-v8a.apk"
    assert len(names) == 3


# -- history and unblocked resolution ------------------------------------------

ST = "yuliskov/SmartTube"


def releases_api(repo: str) -> str:
    return f"https://api.github.com/repos/{repo}/releases"


def gh_release(tag: str, *, draft: bool = False, prerelease: bool = False, abis=("arm64-v8a", "universal")) -> dict:
    base = f"https://github.com/{ST}/releases/download/{tag}"
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "published_at": f"2026-10-{tag[-2:]}T00:00:00Z",
        "assets": [
            {
                "name": f"SmartTube_stable_{tag}_{a}.apk",
                "browser_download_url": f"{base}/SmartTube_stable_{tag}_{a}.apk",
            }
            for a in abis
        ],
    }


def asset_url(tag: str, abi: str = "arm64-v8a") -> str:
    return f"https://github.com/{ST}/releases/download/{tag}/SmartTube_stable_{tag}_{abi}.apk"


@pytest.fixture
def fake_apks(monkeypatch):
    """APK files hold 'package|version' text; apk_info reads that instead of a real manifest."""
    import sword.sources as sources_mod
    from sword.sources import cache as cache_mod
    from sword.sources.apk import ApkInfo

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


def mock_downloads() -> dict[str, respx.Route]:
    """One download route per tag; the body is a fake APK whose version is the tag."""
    routes = {}
    for tag in ("25.10", "25.11", "25.12", "25.13"):
        routes[tag] = respx.get(url__regex=rf"https://github\.com/.*/download/{tag}/.*").respond(
            content=f"org.x|{tag}".encode()
        )
    return routes


def smarttube(skip: list[str] | None = None) -> App:
    return App(name="SmartTube", package="org.x", source=GithubSource(github=ST, assets=SMARTTUBE), skip=skip or [])


@respx.mock
def test_history_matches_assets_and_skips_drafts(sources):
    respx.get(releases_api(ST), params={"per_page": "100", "page": "1"}).respond(
        json=[
            gh_release("25.13", draft=True),
            gh_release("25.12"),
            gh_release("25.11", abis=("x86_64",)),  # no matching asset: left out
            gh_release("25.10", abis=("universal",)),
        ]
    )
    hist = sources.history("smarttube", smarttube(), "arm64-v8a")
    assert [(h.tag, h.url) for h in hist] == [
        ("25.12", asset_url("25.12")),
        ("25.10", asset_url("25.10", "universal")),
    ]
    assert hist[0].published_at == "2026-10-12T00:00:00Z"
    url_app = App(name="u", package="p.q", source=UrlSource(url="https://example.org/a.apk"))
    assert sources.history("u", url_app, "arm64-v8a") == []
    ps = App(name="p", package="p.q", source=PlaystoreSource(playstore=True))
    assert sources.history("p", ps, "arm64-v8a") == []


@respx.mock
def test_history_marks_prerelease_and_cached_version(sources, fake_apks, tmp_path):
    respx.get(releases_api(ST)).respond(json=[gh_release("25.13", prerelease=True), gh_release("25.12")])
    sources.store("smarttube", "arm64-v8a", fake_apk(tmp_path, "25.12-real"), asset_url("25.12"))
    hist = sources.history("smarttube", smarttube(), "arm64-v8a")
    assert [(h.tag, h.prerelease, h.cached_version) for h in hist] == [
        ("25.13", True, None),
        ("25.12", False, "25.12-real"),
    ]


@respx.mock
def test_history_cached_one_hour(sources, monkeypatch):
    route = respx.get(releases_api(ST)).respond(json=[gh_release("25.12")])
    app = smarttube()
    sources.history("smarttube", app, "arm64-v8a")
    sources.history("smarttube", app, "x86")
    assert route.call_count == 1
    # kept per asset pattern list: another app of the repo may match other assets
    assert len(list((sources.cache_dir / "releases").glob("yuliskov__SmartTube__*__history.json"))) == 1
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 3601)
    sources.history("smarttube", app, "arm64-v8a")
    assert route.call_count == 2


@respx.mock
def test_history_offline_raises_source_error(sources):
    respx.get(releases_api(ST)).mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(SourceError, match="api.github.com"):
        sources.history("smarttube", smarttube(), "arm64-v8a")
    respx.get(releases_api("a/b")).respond(403, headers={"X-RateLimit-Remaining": "0"})
    with pytest.raises(SourceError, match="GITHUB_TOKEN"):
        sources.history("x", github_app("a/b", ["x"]), "x86")


@respx.mock
def test_resolve_unblocked_uses_the_cache_when_github_is_offline(sources, fake_apks, tmp_path):
    history = respx.get(releases_api(ST)).mock(side_effect=httpx.ConnectError("offline"))
    sources.store("smarttube", "arm64-v8a", fake_apk(tmp_path, "25.10"), asset_url("25.10"))
    sources.store("smarttube", "universal", fake_apk(tmp_path, "25.11"), "")
    sources.store("smarttube", "x86", fake_apk(tmp_path, "25.12"), "")  # wrong ABI for this device
    sources.store("smarttube", "arm64-v8a", fake_apk(tmp_path, "25.13"), asset_url("25.13"))
    rel = sources.resolve_unblocked("smarttube", smarttube(["25.13"]), "arm64-v8a")
    assert rel == Release("smarttube", "25.11", "cache://smarttube/25.11/universal", None)
    rel = sources.resolve_unblocked("smarttube", smarttube(["25.13", "25.11"]), "arm64-v8a")
    assert rel is not None and (rel.version, rel.url) == ("25.10", asset_url("25.10"))
    assert len(respx.calls) == history.call_count  # no download: the cache has an unblocked version


@respx.mock
def test_resolve_unblocked_falls_back_to_history_skipping_blocked(sources, fake_apks, tmp_path):
    respx.get(releases_api(ST)).respond(
        json=[gh_release("25.13", prerelease=True), gh_release("25.12"), gh_release("25.11"), gh_release("25.10")]
    )
    dl = mock_downloads()
    # 25.11 is cached and blocked: known without a download
    sources.store("smarttube", "arm64-v8a", fake_apk(tmp_path, "25.11"), asset_url("25.11"))
    app = smarttube(["25.12", "25.11"])
    rel = sources.resolve_unblocked("smarttube", app, "arm64-v8a")
    assert rel == Release("smarttube", "25.10", asset_url("25.10"), "25.10")
    assert (dl["25.13"].call_count, dl["25.12"].call_count, dl["25.11"].call_count, dl["25.10"].call_count) == (
        0,
        1,
        0,
        1,
    )
    # versions read once are remembered: no second download
    assert sources.resolve_unblocked("smarttube", app, "arm64-v8a") == rel
    assert dl["25.12"].call_count == 1 and dl["25.10"].call_count == 1
    assert sources.fetch_apk(rel, None).read_text() == "org.x|25.10"


@respx.mock
def test_resolve_unblocked_none(sources, fake_apks, tmp_path):
    ps = App(name="p", package="p.q", source=PlaystoreSource(playstore=True))
    assert sources.resolve_unblocked("p", ps, "arm64-v8a") is None
    url_app = App(name="u", package="org.x", source=UrlSource(url="https://example.org/a.apk"), skip=["1.0"])
    sources.store("u", "universal", fake_apk(tmp_path, "1.0"), "https://example.org/a.apk")
    assert sources.resolve_unblocked("u", url_app, "arm64-v8a") is None
    assert sources.resolve_unblocked("never-cached", url_app, "arm64-v8a") is None
    respx.get(releases_api(ST)).respond(json=[gh_release("25.12"), gh_release("25.11")])
    mock_downloads()
    assert sources.resolve_unblocked("smarttube", smarttube(["25.12", "25.11"]), "arm64-v8a") is None
    assert len(respx.calls) == 3  # history, then one download per unknown release


@respx.mock
def test_fetch_cache_url(sources, fake_apks, tmp_path):
    history = respx.get(releases_api(ST)).respond(json=[])
    entry = sources.store("smarttube", "arm64-v8a", fake_apk(tmp_path, "25.11"), "")
    rel = sources.resolve_unblocked("smarttube", smarttube(), "arm64-v8a")
    assert rel.url == "cache://smarttube/25.11/arm64-v8a"
    assert sources.fetch_apk(rel, None) == entry.path
    # an entry with a source URL is served from the cache too, without a download
    stored = sources.store("smarttube", "arm64-v8a", fake_apk(tmp_path, "25.12"), asset_url("25.12"))
    assert sources.fetch_apk(Release("smarttube", "25.12", asset_url("25.12"), "25.12"), None) == stored.path
    assert len(respx.calls) == history.call_count  # no download
    # a corrupt cached file is deleted and the fetch fails
    entry.path.write_text("tampered")
    with pytest.raises(SourceError, match="25.11"):
        sources.fetch_apk(rel, None)
    assert sources.cache.get("smarttube", "25.11", "arm64-v8a") is None
    with pytest.raises(SourceError):
        sources.fetch_apk(Release("smarttube", None, "cache://smarttube/9.9/arm64-v8a", None), None)


@respx.mock
def test_fetch_url_source_serves_the_requested_version(sources, fake_apks, tmp_path):
    url = "https://example.org/a.apk"
    for v in ("1.0", "2.0"):
        sources.store("u", "universal", fake_apk(tmp_path, v), url)
    app = App(name="u", package="org.x", source=UrlSource(url=url), skip=["2.0"])
    rel = sources.resolve_unblocked("u", app, "arm64-v8a")
    assert (rel.version, rel.url) == ("1.0", url)
    assert sources.fetch_apk(rel, None).read_text() == "org.x|1.0"
    # the URL now serves 3.0: the cached files of the same URL are not that version
    route = respx.get(url).respond(content=b"org.x|3.0")
    assert sources.fetch_apk(Release("u", "3.0", url, None), None).read_text() == "org.x|3.0"
    assert route.call_count == 1


# -- download staging files ---------------------------------------------------


def test_store_keeps_the_file_its_caller_goes_on_to_install(sources):
    # Executor.install stores the fetched APK and then hands adb that same path, so store()
    # must not consume it: deleting it made every update install die with
    # "adb: failed to stat .../<sha256>.apk: No such file or directory".
    # Staging files are swept by prune_downloads instead.
    url = "https://example.com/app.apk"
    staged = sources._apk_path(url)
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(APK.read_bytes())

    sources.store("tvbro", "universal", staged, url)

    assert staged.is_file()
    assert sources.cache.entries("tvbro")[0].path.is_file()


def test_prune_downloads_drops_only_stale_staging_files(sources):
    apk_dir = sources.cache_dir / "apk"
    apk_dir.mkdir(parents=True, exist_ok=True)
    stale, fresh = apk_dir / "a.apk", apk_dir / "b.apk"
    for f in (stale, fresh):
        f.write_bytes(APK.read_bytes())
    old = time.time() - 3 * 24 * 3600
    import os

    os.utime(stale, (old, old))

    assert sources.prune_downloads(max_age=24 * 3600) == 1
    assert not stale.exists()
    assert fresh.is_file()


@respx.mock
def test_truncated_archive_is_source_error(sources):
    # a cut-off .tar.gz raises EOFError deep inside tarfile; it must fail the app, not the run
    respx.get(api("edde746/plezy")).respond(json=gh_fixture("plezy"))
    respx.get(url__regex=r".*plezy-android-arm64-v8a\.tar\.gz").respond(content=TARBALL.read_bytes()[:-200])
    app = github_app("edde746/plezy", ["/plezy-android-{abi}\\.tar\\.gz$"], extract="*.apk")
    with pytest.raises(SourceError, match="cannot extract"):
        sources.resolve("plezy", app, "arm64-v8a")


@respx.mock
def test_disk_error_while_downloading_is_source_error(sources, monkeypatch):
    url = "https://example.org/app.apk"
    respx.get(url).respond(content=APK.read_bytes())

    def full(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("sword.sources.url.tempfile.mkstemp", full)
    app = App(name="x", package="org.example.test", source=UrlSource(url=url))
    with pytest.raises(SourceError, match="No space left"):
        sources.resolve("x", app, "x86")


@respx.mock
def test_parallel_devices_download_a_url_source_once(sources):
    # a scheduled apply resolves every device at once; the second must get a 304, not a second download
    url = "https://example.org/app.apk"

    def reply(request):
        time.sleep(0.2)  # long enough for the other threads to arrive while the first downloads
        if "If-None-Match" in request.headers:
            return httpx.Response(304)
        return httpx.Response(200, content=APK.read_bytes(), headers={"ETag": '"abc"'})

    route = respx.get(url).mock(side_effect=reply)
    app = App(name="x", package="p.q", source=UrlSource(url=url))
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(lambda _: sources.resolve("u", app, "x86").version, range(4)))
    assert got == ["1.2.3"] * 4
    assert sum("If-None-Match" not in c.request.headers for c in route.calls) == 1


def test_parallel_version_writes_keep_every_entry(sources, monkeypatch):
    # unlocked read-modify-write of versions.json lost entries when devices resolved apps at once
    import sword.sources as mod

    real_read = mod.read_json

    def slow_read(path):
        data = real_read(path)
        time.sleep(0.01)
        return data

    monkeypatch.setattr(mod, "read_json", slow_read)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: sources._remember("versions.json", f"u{i}", str(i)), range(16)))
    assert len(json.loads((sources.cache_dir / "versions.json").read_text())) == 16


@respx.mock
def test_a_304_keeps_the_staging_file_from_being_pruned(sources):
    # pruned staging file -> no conditional GET -> a full download of every URL source after each retention run
    import os

    url = "https://example.org/app.apk"
    route = respx.get(url)
    route.side_effect = [httpx.Response(200, content=APK.read_bytes(), headers={"ETag": '"abc"'}), httpx.Response(304)]
    app = App(name="x", package="p.q", source=UrlSource(url=url))
    sources.resolve("u", app, "x86")
    path = sources._apk_path(url)
    old = time.time() - 3 * 24 * 3600
    os.utime(path, (old, old))
    sources.resolve("u", app, "x86")
    assert sources.prune_downloads() == 0
    assert path.is_file()


@respx.mock
def test_oversized_download_is_refused(sources, monkeypatch):
    import sword.sources.url as url_mod

    monkeypatch.setattr(url_mod, "MAX_DOWNLOAD", 1000)
    url = "https://example.org/huge.apk"
    respx.get(url).respond(content=b"x" * 5000)
    app = App(name="x", package="p.q", source=UrlSource(url=url))
    with pytest.raises(SourceError, match="larger than"):
        sources.resolve("x", app, "x86")
    assert not any(p.name.startswith(".dl.") for p in (sources.cache_dir / "apk").iterdir())


@respx.mock
def test_oversized_archive_member_is_refused(sources, monkeypatch):
    import sword.sources.apk as apk_mod

    monkeypatch.setattr(apk_mod, "MAX_MEMBER", 100)  # test.apk is 384 bytes
    respx.get(api("edde746/plezy")).respond(json=gh_fixture("plezy"))
    respx.get(url__regex=r".*plezy-android-arm64-v8a\.tar\.gz").respond(content=TARBALL.read_bytes())
    app = github_app("edde746/plezy", ["/plezy-android-{abi}\\.tar\\.gz$"], extract="*.apk")
    with pytest.raises(SourceError, match="larger than"):
        sources.resolve("plezy", app, "arm64-v8a")
