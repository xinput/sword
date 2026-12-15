"""Per-ABI source state (`extract` archives), rebuilds under one versionName, legacy state, history paging and
the download deadline."""

import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

import sword.sources as sources_mod
from sword.config import App, GithubSource, UrlSource
from sword.sources import Release, SourceError, Sources, github
from sword.sources import cache as cache_mod
from sword.sources import url as url_mod
from sword.sources.apk import ApkInfo

ZIP_URL = "https://example.com/app.zip"
APK_URL = "https://example.com/app.apk"
EXTRACT = "app-{abi}.apk"
ARM64, ARMV7 = "arm64-v8a", "armeabi-v7a"


def info(path: Path) -> ApkInfo:
    try:
        package, version, code = Path(path).read_text().split(":")
    except (ValueError, UnicodeDecodeError) as e:
        raise SourceError("unreadable") from e
    return ApkInfo(package, version, version_code=int(code))


@pytest.fixture
def fake_info(monkeypatch):
    """APK files hold 'package:versionName:versionCode'."""
    monkeypatch.setattr(cache_mod, "apk_info", info)
    monkeypatch.setattr(sources_mod, "apk_info", info)


@pytest.fixture
def sources(tmp_path, fake_info):
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        yield Sources(tmp_path / "cache", None, client)


def code(abi: str, version: str) -> int:
    """Gradle's split-APK scheme: abiCode * 1000 + versionCode."""
    return (2 if abi == ARM64 else 1) * 1000 + int(version.replace(".", ""))


def archive(version: str) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as zf:
        for abi in (ARM64, ARMV7):
            zf.writestr(f"app-{abi}.apk", f"com.x:{version}:{code(abi, version)}")
    return b.getvalue()


def url_app(url: str = ZIP_URL, extract: str | None = EXTRACT) -> App:
    return App(name="X", package="com.x", source=UrlSource(url=url, extract=extract))


class Server:
    """A URL that serves `version` with an ETag and answers a matching If-None-Match with 304."""

    def __init__(self, version: str, etag: str):
        self.version, self.etag = version, etag
        self.requests: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.headers.get("If-None-Match") == self.etag:
            return httpx.Response(304)
        return httpx.Response(200, content=archive(self.version), headers={"ETag": self.etag})


@respx.mock
def test_url_archive_keeps_etag_version_and_code_per_abi(sources):
    server = Server("1.0", '"e1"')
    respx.get(ZIP_URL).mock(side_effect=server)
    app = url_app()
    for abi in (ARM64, ARMV7):
        r = sources.resolve("x", app, abi)
        assert (r.version, r.version_code) == ("1.0", code(abi, "1.0"))
    server.version, server.etag = "1.1", '"e2"'
    for abi in (ARM64, ARMV7):
        r = sources.resolve("x", app, abi)
        # the second ABI never sends the first one's ETag: it gets its own member of the new archive
        assert (r.version, r.version_code) == ("1.1", code(abi, "1.1")), abi
        assert sources.fetch_apk(r, EXTRACT).read_text() == f"com.x:1.1:{code(abi, '1.1')}"
    # unchanged since: each ABI gets a 304 with its own versionCode
    for abi in (ARM64, ARMV7):
        r = sources.resolve("x", app, abi)
        assert server.requests[-1].headers.get("If-None-Match") == '"e2"'
        assert (r.version, r.version_code) == ("1.1", code(abi, "1.1"))
    state = json.loads((sources.cache_dir / "urls.json").read_text())
    assert set(state) == {f"{ZIP_URL} abi={ARM64}", f"{ZIP_URL} abi={ARMV7}"}


@respx.mock
def test_url_archive_entry_kept_under_the_bare_url_is_unknown_per_abi(sources):
    server = Server("1.0", '"e1"')
    respx.get(ZIP_URL).mock(side_effect=server)
    # written before the per-ABI keys: one ETag and version for every ABI
    (sources.cache_dir).mkdir(parents=True)
    (sources.cache_dir / "urls.json").write_text(
        json.dumps({ZIP_URL: {"etag": '"e1"', "version": "0.9", "version_code": 2009}})
    )
    staged = sources._apk_path(ZIP_URL, ARMV7)
    staged.parent.mkdir(parents=True)
    staged.write_text(f"com.x:0.9:{code(ARMV7, '0.9')}")
    r = sources.resolve("x", url_app(), ARMV7)
    assert "If-None-Match" not in server.requests[-1].headers
    assert (r.version, r.version_code) == ("1.0", code(ARMV7, "1.0"))


@respx.mock
def test_github_archive_learns_the_version_code_per_abi(sources):
    asset = "https://github.com/o/r/releases/download/v1.0/app.zip"
    respx.get("https://api.github.com/repos/o/r/releases/latest").respond(
        json={"tag_name": "v1.0", "assets": [{"browser_download_url": asset, "name": "app.zip"}]}
    )
    respx.get(asset).respond(content=archive("1.0"))
    app = App(name="X", package="com.x", source=GithubSource(github="o/r", assets=["app\\.zip$"], extract=EXTRACT))
    for abi in (ARM64, ARMV7):
        r = sources.resolve("x", app, abi)
        assert (r.version, r.version_code) == ("1.0", code(abi, "1.0")), abi
    # and again from versions.json, without a download
    for abi in (ARM64, ARMV7):
        assert sources.resolve("x", app, abi).version_code == code(abi, "1.0")
    known = json.loads((sources.cache_dir / "versions.json").read_text())
    assert known[f"{asset} abi={ARMV7}"] == {"name": "1.0", "code": code(ARMV7, "1.0")}


@respx.mock
def test_cached_apk_of_another_abi_is_never_fetched(sources):
    respx.get(ZIP_URL).respond(content=archive("1.0"), headers={"ETag": '"e1"'})
    app = url_app()
    r = sources.resolve("x", app, ARM64)
    sources.store("x", ARM64, sources.fetch_apk(r, EXTRACT), ZIP_URL)
    r = sources.resolve("x", app, ARMV7)
    assert sources.fetch_apk(r, EXTRACT).read_text() == f"com.x:1.0:{code(ARMV7, '1.0')}"
    # a tag rollback asks without a version: the ABI still decides
    p = sources.fetch_apk(Release("x", None, ZIP_URL, None, abi=ARMV7), EXTRACT)
    assert p.read_text() == f"com.x:1.0:{code(ARMV7, '1.0')}"
    p = sources.fetch_apk(Release("x", None, ZIP_URL, None, abi=ARM64), EXTRACT)
    assert p.parent.name == "x"  # the cached arm64 APK


@respx.mock
def test_rebuild_under_the_same_version_name_is_fetched(sources):
    route = respx.get(APK_URL)
    route.respond(content=b"com.x:1.0:10", headers={"ETag": "a"})
    app = url_app(APK_URL, None)
    r1 = sources.resolve("x", app, ARM64)
    sources.store("x", ARM64, sources.fetch_apk(r1, None), APK_URL)  # installed and cached
    route.respond(content=b"com.x:1.0:11", headers={"ETag": "b"})
    r2 = sources.resolve("x", app, ARM64)
    assert (r2.version, r2.version_code) == ("1.0", 11)
    assert info(sources.fetch_apk(r2, None)).version_code == 11


@respx.mock
def test_stale_download_of_another_build_is_fetched_again(sources):
    route = respx.get(APK_URL).respond(content=b"com.x:1.0:11")
    path = sources._apk_path(APK_URL)
    path.parent.mkdir(parents=True)
    path.write_text("com.x:1.0:10")  # an older build, nothing staged for 1.0 / 11
    p = sources.fetch_apk(Release("x", "1.0", APK_URL, None, version_code=11, abi=ARM64), None)
    assert route.call_count == 1 and info(p).version_code == 11


@respx.mock
def test_legacy_versions_entry_without_code_is_read_once_more(sources):
    asset = "https://github.com/o/r/releases/download/v1.0/app.apk"
    respx.get("https://api.github.com/repos/o/r/releases/latest").respond(
        json={"tag_name": "v1.0", "assets": [{"browser_download_url": asset, "name": "app.apk"}]}
    )
    dl = respx.get(asset).respond(content=b"com.x:1.0-nightly:42")
    sources.cache_dir.mkdir(parents=True)
    (sources.cache_dir / "versions.json").write_text(json.dumps({asset: "1.0-nightly"}))  # before versionCodes
    app = App(name="X", package="com.x", source=GithubSource(github="o/r", assets=["app\\.apk$"]))
    assert sources.resolve("x", app, ARM64).version_code == 42
    assert sources.resolve("x", app, ARM64).version_code == 42
    assert dl.call_count == 1
    assert json.loads((sources.cache_dir / "versions.json").read_text())[asset] == {"name": "1.0-nightly", "code": 42}


@respx.mock
def test_legacy_url_entry_without_code_is_downloaded_again(sources):
    server = Server("1.0", '"e1"')
    respx.get(APK_URL).mock(
        side_effect=lambda req: (
            server.requests.append(req) or httpx.Response(304)
            if req.headers.get("If-None-Match") == '"e1"'
            else httpx.Response(200, content=b"com.x:1.0:10", headers={"ETag": '"e1"'})
        )
    )
    app = url_app(APK_URL, None)
    sources.cache_dir.mkdir(parents=True)
    (sources.cache_dir / "urls.json").write_text(json.dumps({APK_URL: {"etag": '"e1"', "version": "1.0"}}))
    staged = sources._apk_path(APK_URL)
    staged.parent.mkdir(parents=True)
    staged.write_text("com.x:1.0:10")
    r = sources.resolve("x", app, ARM64)
    assert r.version_code == 10 and server.requests == []  # a full GET, no conditional request
    r = sources.resolve("x", app, ARM64)
    assert r.version_code == 10 and len(server.requests) == 1  # now known: a 304 again


# -- release history paging ------------------------------------------------------------------


def gh_rel(tag: str, pre: bool = False, asset: bool = True) -> dict:
    url = f"https://github.com/o/r/releases/download/{tag}/app-{tag}.apk"
    return {"tag_name": tag, "prerelease": pre, "assets": [{"browser_download_url": url}] if asset else []}


def pages_api():
    return respx.get(url__regex=r"https://api\.github\.com/repos/o/r/releases\?per_page=100&page=\d+$")


@respx.mock
def test_history_pages_past_nightlies(sources):
    page1 = [gh_rel(f"n{i}", pre=True) for i in range(95)] + [gh_rel(f"1.{i}") for i in range(5)]
    page2 = [gh_rel(f"0.{i}") for i in range(30)]
    route = pages_api()
    route.side_effect = lambda req: httpx.Response(200, json=page1 if req.url.params["page"] == "1" else page2)
    app = App(name="X", package="com.x", source=GithubSource(github="o/r", assets=["app-.*\\.apk$"]))
    hist = sources.history("x", app, ARM64)
    assert route.call_count == 2
    assert len([h for h in hist if not h.prerelease]) == 35


@respx.mock
def test_history_stops_after_enough_releases_or_the_page_cap(sources):
    route = pages_api()
    route.side_effect = lambda req: httpx.Response(200, json=[gh_rel(f"n{i}", pre=True) for i in range(100)])
    assert len(github.fetch_history(sources.client, "o/r", None, ["app-.*\\.apk$"])) == 100 * github.HISTORY_PAGES
    assert route.call_count == github.HISTORY_PAGES
    route.side_effect = lambda req: httpx.Response(200, json=[gh_rel(f"1.{i}") for i in range(100)])
    github.fetch_history(sources.client, "o/r", None, ["app-.*\\.apk$"])
    assert route.call_count == github.HISTORY_PAGES + 1
    # releases without a matching asset do not count
    route.side_effect = lambda req: httpx.Response(200, json=[gh_rel(f"1.{i}", asset=False) for i in range(100)])
    github.fetch_history(sources.client, "o/r", None, ["app-.*\\.apk$"])
    assert route.call_count == 2 * github.HISTORY_PAGES + 1


@respx.mock
def test_history_keeps_the_pages_read_when_a_later_one_fails(sources):
    route = pages_api()
    first = [gh_rel(f"n{i}", pre=True) for i in range(100)]
    route.side_effect = lambda req: (
        httpx.Response(200, json=first)
        if req.url.params["page"] == "1"
        else httpx.Response(403, headers={"X-RateLimit-Remaining": "0"})
    )
    assert len(github.fetch_history(sources.client, "o/r", None, None)) == 100
    route.side_effect = lambda req: httpx.Response(403, headers={"X-RateLimit-Remaining": "0"})
    with pytest.raises(SourceError, match="rate limit"):
        github.fetch_history(sources.client, "o/r", None, None)


# -- download deadline -----------------------------------------------------------------------


@respx.mock
def test_download_past_its_deadline_fails_and_leaves_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(url_mod, "DOWNLOAD_DEADLINE", -1.0)
    respx.get(APK_URL).respond(content=b"x" * 1000)
    dest = tmp_path / "dl" / "a.apk"
    with httpx.Client() as client, pytest.raises(SourceError, match="took longer than"):
        url_mod.download(client, APK_URL, dest, None)
    assert list(dest.parent.iterdir()) == []
