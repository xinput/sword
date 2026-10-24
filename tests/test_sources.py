import json
import time
from pathlib import Path

import httpx
import pytest
import respx

from sword.config import App, GithubSource, PlaystoreSource, UrlSource
from sword.sources import Release, SourceError, Sources, apk_info, list_release_assets, suggest_patterns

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


def test_suggest_patterns():
    names = [
        "SmartTube_stable_25.12_arm64-v8a.apk",
        "SmartTube_stable_25.12_universal.apk",
        "plezy+1.tar.gz",
    ]
    assert suggest_patterns(names, "arm64-v8a") == [
        "SmartTube_stable_25\\.12_{abi}\\.apk$",
        "SmartTube_stable_25\\.12_universal\\.apk$",
        "plezy\\+1\\.tar\\.gz$",
    ]


@respx.mock
def test_list_release_assets():
    respx.get(api("yuliskov/SmartTube")).respond(json=gh_fixture("smarttube"))
    tag, names = list_release_assets("yuliskov/SmartTube")
    assert tag == "25.12"
    assert names[0] == "SmartTube_stable_25.12_arm64-v8a.apk"
    assert len(names) == 3
