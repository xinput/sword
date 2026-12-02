"""App sources: resolve the latest release of an app and fetch its APK."""

import hashlib
import logging
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

from sword.config import App, GithubSource, PlaystoreSource, UrlSource

from . import github
from .apk import ApkInfo, apk_info
from .cache import UNIVERSAL, ApkCache, CacheEntry
from .models import HistoryEntry, Release, SourceError
from .url import download, read_json, write_json

log = logging.getLogger(__name__)

CACHE_SCHEME = "cache://"
# a staging file this old belongs to a download that was never stored (a failed install, a version probe)
DOWNLOAD_MAX_AGE = 24 * 3600

__all__ = [
    "ApkInfo",
    "HistoryEntry",
    "Release",
    "SourceError",
    "Sources",
    "Suggestion",
    "apk_info",
    "list_release_assets",
    "suggest_source",
]


class Sources:
    def __init__(self, cache_dir: Path, github_token: str | None = None, client: httpx.Client | None = None):
        self.cache_dir = Path(cache_dir)
        self.github_token = github_token
        self.client = client or httpx.Client(timeout=30, follow_redirects=True)
        self.cache = ApkCache(self.cache_dir / "apk")
        # a scheduled apply resolves every device in parallel through this one instance:
        # versions.json and urls.json are read-modify-written under one lock, each URL is downloaded by one thread
        self._json_lock = threading.Lock()
        self._url_locks: dict[str, threading.Lock] = {}
        self._url_locks_guard = threading.Lock()

    @contextmanager
    def _url_lock(self, url: str) -> Iterator[None]:
        with self._url_locks_guard:
            lock = self._url_locks.setdefault(url, threading.Lock())
        with lock:
            yield

    def _remember(self, name: str, key: str, value: object) -> None:
        path = self.cache_dir / name
        with self._json_lock:
            data = read_json(path)
            data[key] = value
            write_json(path, data)

    # -- public API ---------------------------------------------------------

    def resolve(self, app_id: str, app: App, abi: str) -> Release:
        source = app.source
        if isinstance(source, PlaystoreSource):
            return Release(app_id, None, "", None, playstore=True)
        if isinstance(source, GithubSource):
            return self._resolve_github(app_id, source, abi)
        if isinstance(source, UrlSource):
            return self._resolve_url(app_id, source)
        raise SourceError(f"app {app_id!r} has an unsupported source")

    def history(self, app_id: str, app: App, abi: str) -> list[HistoryEntry]:
        """Recent GitHub releases with an asset for `abi` (newest first); `[]` for other sources."""
        source = app.source
        if not isinstance(source, GithubSource):
            return []
        repo = source.github
        cached = {e.source_url: e.version for e in self.cache.entries(app_id) if e.source_url}
        out = []
        for rel in github.release_history(self.client, self.cache_dir, repo, self.github_token):
            url = github.find_asset(rel, repo, source.assets, abi)
            if url is None:
                continue
            out.append(
                HistoryEntry(
                    str(rel.get("tag_name") or ""),
                    url,
                    bool(rel.get("prerelease")),
                    str(rel.get("published_at") or ""),
                    cached.get(url),
                )
            )
        return out

    def resolve_unblocked(self, app_id: str, app: App, abi: str) -> Release | None:
        """Newest version not in `app.skip`: from the cache first, else (GitHub) from the release history."""
        source = app.source
        if isinstance(source, PlaystoreSource):
            return None
        for e in self.cache.entries(app_id):
            if e.abi in (abi, UNIVERSAL) and e.version not in app.skip:
                return Release(app_id, e.version, e.source_url or _cache_url(e), None)
        if not isinstance(source, GithubSource):
            return None
        versions_path = self.cache_dir / "versions.json"
        for h in self.history(app_id, app, abi):
            if h.prerelease:  # never installed automatically, as with the latest release
                continue
            version = h.cached_version or read_json(versions_path).get(h.url)
            if not isinstance(version, str):
                # unknown until downloaded: read it once and remember it
                path = self.fetch_apk(Release(app_id, None, h.url, h.tag), source.extract)
                version = apk_info(path).version_name
                self._remember("versions.json", h.url, version)
                if version in app.skip and path == self._apk_path(h.url):
                    path.unlink(missing_ok=True)  # a blocked download is never installed: do not keep it
            if version not in app.skip:
                return Release(app_id, version, h.url, h.tag)
        return None

    def fetch_apk(self, release: Release, extract: str | None) -> Path:
        if release.playstore:
            raise SourceError(f"{release.app_id} is a Play Store app and has no APK to download")
        if release.url.startswith(CACHE_SCHEME):
            return self._fetch_cached(release)
        for e in self.cache.entries(release.app_id):
            # a URL source keeps one URL across versions: the cached file must be the requested version
            same = e.source_url == release.url and release.version in (None, e.version)
            if same and self.cache.verify(e):
                return e.path
        path = self._apk_path(release.url)
        with self._url_lock(release.url):
            if path.exists():
                _touch(path)
            else:
                download(self.client, release.url, path, extract)
        return path

    def store(self, app_id: str, abi: str, path: Path, url: str) -> CacheEntry:
        # `path` is left alone on purpose: the caller still installs from it (see Executor.install),
        # and prune_downloads is what keeps staging files from piling up in cache/apk/
        return self.cache.store(app_id, abi, path, url)

    def prune_downloads(self, max_age: float = DOWNLOAD_MAX_AGE) -> int:
        """Delete staging files in `cache/apk/` left by downloads that were never stored. Returns the count."""
        apk_dir = self.cache_dir / "apk"
        if not apk_dir.is_dir():
            return 0
        cutoff, removed = time.time() - max_age, 0
        for f in apk_dir.glob("*.apk"):
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    removed += 1
            except OSError as e:
                log.warning("cannot remove the stale download %s: %s", f.name, e)
        return removed

    def apk_info(self, path: Path) -> ApkInfo:
        return apk_info(path)

    # -- internals ----------------------------------------------------------

    def _fetch_cached(self, release: Release) -> Path:
        version, _, abi = release.url.removeprefix(f"{CACHE_SCHEME}{release.app_id}/").rpartition("/")
        entry = self.cache.get(release.app_id, version, abi)
        if entry is None or entry.abi != abi or not self.cache.verify(entry):
            raise SourceError(f"cached APK of {release.app_id} {version} ({abi}) is missing or corrupt")
        return entry.path

    def _apk_path(self, url: str) -> Path:
        return self.cache_dir / "apk" / f"{hashlib.sha256(url.encode()).hexdigest()}.apk"

    def _resolve_github(self, app_id: str, source: GithubSource, abi: str) -> Release:
        repo = source.github
        rel = github.latest_release(self.client, self.cache_dir, repo, self.github_token)
        url = github.match_asset(rel, repo, source.assets, abi)
        tag = rel.get("tag_name")
        versions_path = self.cache_dir / "versions.json"
        versions = read_json(versions_path)
        version = versions.get(url)
        if not isinstance(version, str):
            release = Release(app_id, None, url, tag)
            version = apk_info(self.fetch_apk(release, source.extract)).version_name
            self._remember("versions.json", url, version)
        return Release(app_id, version, url, tag)

    def _resolve_url(self, app_id: str, source: UrlSource) -> Release:
        url = str(source.url)
        # held across the whole check: the next device waiting here then gets a 304 instead of a second download
        with self._url_lock(url):
            return self._resolve_url_locked(app_id, source, url)

    def _resolve_url_locked(self, app_id: str, source: UrlSource, url: str) -> Release:
        state_path = self.cache_dir / "urls.json"
        state = read_json(state_path)
        entry = state.get(url) if isinstance(state.get(url), dict) else {}
        path = self._apk_path(url)
        headers: dict[str, str] = {}
        if entry.get("version") and path.exists():
            if entry.get("etag"):
                headers["If-None-Match"] = entry["etag"]
            if entry.get("last_modified"):
                headers["If-Modified-Since"] = entry["last_modified"]
        resp_headers = download(self.client, url, path, source.extract, headers)
        if resp_headers is None:
            _touch(path)  # still current: keep prune_downloads from deleting what the next 304 relies on
            return Release(app_id, entry["version"], url, None)
        version = apk_info(path).version_name
        entry = {
            "etag": resp_headers.get("ETag"),
            "last_modified": resp_headers.get("Last-Modified"),
            "version": version,
        }
        self._remember("urls.json", url, entry)
        return Release(app_id, version, url, None)


def _touch(path: Path) -> None:
    """Mark a staging file as in use; prune_downloads deletes those untouched for a day."""
    try:
        path.touch()
    except OSError as e:
        log.warning("cannot touch %s: %s", path.name, e)


def _cache_url(entry: CacheEntry) -> str:
    return f"{CACHE_SCHEME}{entry.app_id}/{entry.version}/{entry.abi}"


ABI_RES = {"arm64-v8a": "arm64-v8a", "armeabi-v7a": "armeabi-v7a", "x86_64": "x86_64", "x86": "x86(?!_64)"}
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".zip")
TV_RE = re.compile(r"(?i)android[-_ ]?tv|leanback|(?<![a-z])tv(?![a-z])")
VERSION_RE = re.compile(r"\d+(?:\.\d+)+")


@dataclass(frozen=True)
class Suggestion:
    patterns: list[str]
    extract: str | None


def suggest_source(asset_names: list[str], abi: str) -> Suggestion:
    """Asset patterns for the Android builds of a release, best first.

    Only APKs (or Android archives when there is no APK) count. TV builds win over phone builds, builds
    for `abi` or universal ones over other ABIs. The abi becomes `{abi}` and version numbers `[\\d.]+`, so
    the patterns keep matching later releases.
    """
    apks = [n for n in asset_names if n.lower().endswith(".apk")]
    archives = [n for n in asset_names if n.lower().endswith(ARCHIVE_SUFFIXES) and ("android" in n.lower() or _abis(n))]
    names = apks or archives
    if any(TV_RE.search(n) for n in names):
        names = [n for n in names if TV_RE.search(n)]
    fitting = [n for n in names if not _abis(n) or abi in _abis(n)]
    names = fitting or names  # e.g. only an armeabi-v7a build for an arm64 device: still installable
    names.sort(key=lambda n: abi not in _abis(n))  # own abi before universal builds
    patterns: list[str] = []
    for name in names:
        parts = name.split(abi) if abi in _abis(name) else [name]
        pattern = "{abi}".join(_versionless(p) for p in parts) + "$"
        if pattern not in patterns:
            patterns.append(pattern)
    return Suggestion(patterns, "*.apk" if names and not apks else None)


def _abis(name: str) -> set[str]:
    return {abi for abi, rx in ABI_RES.items() if re.search(rx, name)}


def _versionless(text: str) -> str:
    return r"[\d.]+".join(re.escape(p) for p in VERSION_RE.split(text))


def list_release_assets(
    repo: str, *, token: str | None = None, client: httpx.Client | None = None
) -> tuple[str, list[str]]:
    """Tag and asset names of the latest release of `repo`."""
    own = client is None
    client = client or httpx.Client(timeout=30, follow_redirects=True)
    try:
        rel = github.fetch_latest(client, repo, token)
    finally:
        if own:
            client.close()
    return str(rel.get("tag_name", "")), [a["name"] for a in rel.get("assets", []) if "name" in a]
