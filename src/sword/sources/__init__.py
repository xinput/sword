"""App sources: resolve the latest release of an app and fetch its APK."""

import hashlib
import logging
import os
import re
import shutil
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
from .models import ABI_RES, HistoryEntry, Release, SourceError, compare_versions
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
            return self._resolve_url(app_id, source, abi)
        raise SourceError(f"app {app_id!r} has an unsupported source")

    def history(self, app_id: str, app: App, abi: str) -> list[HistoryEntry]:
        """Recent GitHub releases with an asset for `abi` (newest first); `[]` for other sources."""
        source = app.source
        if not isinstance(source, GithubSource):
            return []
        repo = source.github
        # with `extract` every ABI shares one asset URL: only this ABI's (or a universal) cached APK counts
        cached = {
            e.source_url: e.version
            for e in reversed(self.cache.entries(app_id))  # newest last: it wins
            if e.source_url and e.abi in (abi, UNIVERSAL)
        }
        key_abi = _key_abi(source.extract, abi)
        out = []
        for rel in github.release_history(self.client, self.cache_dir, repo, self.github_token, source.assets):
            url = github.find_asset(rel, repo, source.assets, abi)
            if url is None:
                continue
            known = self._known_version(url, key_abi)
            out.append(
                HistoryEntry(
                    str(rel.get("tag_name") or ""),
                    url,
                    bool(rel.get("prerelease")),
                    str(rel.get("published_at") or ""),
                    cached.get(url),
                    cached.get(url) or (known[0] if known else None),
                )
            )
        return out

    def resolve_unblocked(self, app_id: str, app: App, abi: str) -> Release | None:
        """Highest version not in `app.skip`, from the cache and (GitHub) the release history together.

        Pre-releases are never picked (as with the latest release), nor cached APKs that came from another source
        than the app's current one. Without GitHub (offline, rate limited) the cache alone decides.
        """
        source = app.source
        if isinstance(source, PlaystoreSource):
            return None
        history: list[HistoryEntry] = []
        if isinstance(source, GithubSource):
            try:
                history = self.history(app_id, app, abi)
            except SourceError as e:
                log.warning("no release history of %s, choosing from the cache only: %s", app_id, e)
        prerelease = {h.url for h in history if h.prerelease}
        best: CacheEntry | None = None
        for e in self.cache.entries(app_id):  # newest first
            if e.abi not in (abi, UNIVERSAL) or e.version in app.skip:
                continue
            if e.source_url in prerelease or not _same_source(source, e.source_url):
                continue
            best = e
            break
        cached = (
            None
            if best is None
            else Release(
                app_id, best.version, best.source_url or _cache_url(best), None, version_code=best.version_code, abi=abi
            )
        )
        key_abi = _key_abi(source.extract, abi)
        for h in history:
            if h.prerelease:
                continue
            known = self._known_version(h.url, key_abi)
            if h.cached_version is not None:
                version, code = h.cached_version, known[1] if known else None
            elif known is not None:
                version, code = known
            else:
                # unknown until downloaded: read it once and remember it
                path = self.fetch_apk(Release(app_id, None, h.url, h.tag, abi=abi), source.extract)
                info = apk_info(path)
                version, code = info.version_name, info.version_code
                self._learn(h.url, key_abi, info)
                if version in app.skip and path == self._apk_path(h.url, key_abi):
                    path.unlink(missing_ok=True)  # a blocked download is never installed: do not keep it
                elif version not in app.skip:
                    self._stage(path, h.url, key_abi, version, code)
            if version in app.skip:
                continue
            found = Release(app_id, version, h.url, h.tag, version_code=code, abi=abi)
            if cached is None:
                return found
            # the newest unblocked history release against the newest unblocked cached APK: the higher one wins,
            # the release when the order is unknown (it was published later than anything cached before it)
            order = compare_versions(version, cached.version, code, cached.version_code)
            return cached if order is not None and order <= 0 else found
        return cached

    def fetch_apk(self, release: Release, extract: str | None) -> Path:
        if release.playstore:
            raise SourceError(f"{release.app_id} is a Play Store app and has no APK to download")
        if release.url.startswith(CACHE_SCHEME):
            return self._fetch_cached(release)
        for e in self.cache.entries(release.app_id):
            if self._cached_match(e, release) and self.cache.verify(e):
                return e.path
        abi = _key_abi(extract, release.abi)
        if release.version is not None:
            # the file staged when this version was resolved: a later resolve of the same URL (a URL source that
            # now serves another version) writes the unversioned file, never this one. With the versionCode known
            # only the file staged for that build counts: a rebuild keeps its versionName
            staged = self._apk_path(release.url, abi, release.version, release.version_code)
            if staged.is_file():
                _touch(staged)
                return staged
        path = self._apk_path(release.url, abi)
        with self._url_lock(release.url):
            # without a staged file: what the URL served last or serves now; the caller checks that it is
            # `release.version` (see Executor.install)
            if path.exists() and not self._stale(path, release):
                _touch(path)
            else:
                download(self.client, release.url, path, extract, abi=release.abi)
        return path

    @staticmethod
    def _cached_match(e: CacheEntry, release: Release) -> bool:
        """Whether the cached APK `e` is the build `release` asks for."""
        # a URL source keeps one URL across versions: the cached file must be the requested version
        if e.source_url != release.url or release.version not in (None, e.version):
            return False
        # an archive (`extract`) or a tag rollback shares one URL between ABIs: only this device's ABI fits
        if release.abi is not None and e.abi not in (release.abi, UNIVERSAL):
            return False
        # a rebuild under the same versionName: the cached older build is not it
        return release.version_code is None or e.version_code == release.version_code

    @staticmethod
    def _stale(path: Path, release: Release) -> bool:
        """Whether the last download at `path` is another build than the release's known versionCode."""
        if release.version_code is None:
            return False
        try:
            return apk_info(path).version_code != release.version_code
        except SourceError:
            return True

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

    def _apk_path(self, url: str, abi: str | None = None, version: str | None = None, code: int | None = None) -> Path:
        """Staging file of a download: per URL, per ABI when an archive member is extracted for it, and per
        resolved version (and versionCode), so parallel resolves of a URL that changes what it serves never swap
        files under a run.
        """
        key = url + (f"\0abi={abi}" if abi else "") + (f"\0version={version}" if version else "")
        if version and code is not None:
            key += f"\0code={code}"
        return self.cache_dir / "apk" / f"{hashlib.sha256(key.encode()).hexdigest()}.apk"

    def _stage(self, path: Path, url: str, abi: str | None, version: str, code: int | None = None) -> None:
        """Keep `path` (just read as `version` / `code`) as that version's staging files; best effort."""
        self._stage_as(path, url, self._apk_path(url, abi, version))
        if code is not None:
            self._stage_as(path, url, self._apk_path(url, abi, version, code))

    def _stage_as(self, path: Path, url: str, staged: Path) -> None:
        if staged == path:
            return
        tmp = staged.with_name(f".{staged.name}.{threading.get_ident()}.tmp")
        try:
            try:
                os.link(path, tmp)
            except OSError:
                shutil.copyfile(path, tmp)
            os.replace(tmp, staged)
        except OSError as e:
            log.warning("cannot stage %s as %s: %s", url, staged.name, e)
        finally:
            tmp.unlink(missing_ok=True)

    def _known_version(self, url: str, abi: str | None = None) -> tuple[str, int | None] | None:
        """(versionName, versionCode) read from the asset at `url` (its member for `abi`, see `_key_abi`) before;
        None when never read.

        An entry without a versionCode (a plain string, written before versionCodes were kept) counts as never
        read: the APK is read once more to learn it. An APK without a versionCode is kept as `"code": null`.
        """
        value = read_json(self.cache_dir / "versions.json").get(_state_key(url, abi))
        if isinstance(value, dict) and isinstance(value.get("name"), str) and "code" in value:
            code = value.get("code")
            return value["name"], code if isinstance(code, int) and not isinstance(code, bool) else None
        return None

    def _learn(self, url: str, abi: str | None, info: ApkInfo) -> None:
        self._remember("versions.json", _state_key(url, abi), {"name": info.version_name, "code": info.version_code})

    def _resolve_github(self, app_id: str, source: GithubSource, abi: str) -> Release:
        repo = source.github
        rel = github.latest_release(self.client, self.cache_dir, repo, self.github_token)
        url = github.match_asset(rel, repo, source.assets, abi)
        tag = rel.get("tag_name")
        key_abi = _key_abi(source.extract, abi)
        known = self._known_version(url, key_abi)
        if known is None:
            path = self.fetch_apk(Release(app_id, None, url, tag, abi=abi), source.extract)
            info = apk_info(path)
            self._learn(url, key_abi, info)
            self._stage(path, url, key_abi, info.version_name, info.version_code)
            known = info.version_name, info.version_code
        return Release(app_id, known[0], url, tag, version_code=known[1], abi=abi)

    def _resolve_url(self, app_id: str, source: UrlSource, abi: str | None = None) -> Release:
        url = str(source.url)
        # held across the whole check: the next device waiting here then gets a 304 instead of a second download
        with self._url_lock(url):
            return self._resolve_url_locked(app_id, source, url, abi)

    def _resolve_url_locked(self, app_id: str, source: UrlSource, url: str, abi: str | None) -> Release:
        state_path = self.cache_dir / "urls.json"
        key_abi = _key_abi(source.extract, abi)
        # per ABI with `extract`: each ABI's member has its own version, versionCode and staging file. An entry
        # kept under the bare URL before that (or one without a versionCode) is unknown here: no conditional
        # request, so the full download is read again
        key = _state_key(url, key_abi)
        state = read_json(state_path)
        entry = state.get(key) if isinstance(state.get(key), dict) else {}
        path = self._apk_path(url, key_abi)
        headers: dict[str, str] = {}
        if entry.get("version") and "version_code" in entry and path.exists():
            if entry.get("etag"):
                headers["If-None-Match"] = entry["etag"]
            if entry.get("last_modified"):
                headers["If-Modified-Since"] = entry["last_modified"]
        resp_headers = download(self.client, url, path, source.extract, headers, abi)
        if resp_headers is None:
            _touch(path)  # still current: keep prune_downloads from deleting what the next 304 relies on
            code = entry.get("version_code")
            code = code if isinstance(code, int) and not isinstance(code, bool) else None
            self._stage(path, url, key_abi, entry["version"], code)
            return Release(app_id, entry["version"], url, None, version_code=code, abi=abi)
        info = apk_info(path)
        version = info.version_name
        self._stage(path, url, key_abi, version, info.version_code)
        entry = {
            "etag": resp_headers.get("ETag"),
            "last_modified": resp_headers.get("Last-Modified"),
            "version": version,
            "version_code": info.version_code,
        }
        self._remember("urls.json", key, entry)
        return Release(app_id, version, url, None, version_code=info.version_code, abi=abi)


def _touch(path: Path) -> None:
    """Mark a staging file as in use; prune_downloads deletes those untouched for a day."""
    try:
        path.touch()
    except OSError as e:
        log.warning("cannot touch %s: %s", path.name, e)


def _cache_url(entry: CacheEntry) -> str:
    return f"{CACHE_SCHEME}{entry.app_id}/{entry.version}/{entry.abi}"


def _key_abi(extract: str | None, abi: str | None) -> str | None:
    """The ABI a staging file depends on: only an archive member is picked per ABI."""
    return abi if extract else None


def _state_key(url: str, abi: str | None) -> str:
    """Key of `versions.json` / `urls.json`: the URL, plus the ABI when an archive member is picked per ABI."""
    return f"{url} abi={abi}" if abi else url


def _same_source(source: object, url: str) -> bool:
    """Whether a cached APK downloaded from `url` came from `source`; an unknown origin ("") counts as the same."""
    if not url:
        return True
    if isinstance(source, GithubSource):
        return url.lower().startswith(f"https://github.com/{source.github.lower()}/")
    if isinstance(source, UrlSource):
        return url == str(source.url)
    return False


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
