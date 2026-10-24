"""App sources: resolve the latest release of an app and fetch its APK."""

import hashlib
import re
from pathlib import Path

import httpx

from sword.config import App, GithubSource, PlaystoreSource, UrlSource

from . import github
from .apk import ApkInfo, apk_info
from .models import Release, SourceError
from .url import download, read_json, write_json

__all__ = [
    "ApkInfo",
    "Release",
    "SourceError",
    "Sources",
    "apk_info",
    "list_release_assets",
    "suggest_patterns",
]


class Sources:
    def __init__(self, cache_dir: Path, github_token: str | None = None, client: httpx.Client | None = None):
        self.cache_dir = Path(cache_dir)
        self.github_token = github_token
        self.client = client or httpx.Client(timeout=30, follow_redirects=True)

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

    def fetch_apk(self, release: Release, extract: str | None) -> Path:
        if release.playstore:
            raise SourceError(f"{release.app_id} is a Play Store app and has no APK to download")
        path = self._apk_path(release.url)
        if not path.exists():
            download(self.client, release.url, path, extract)
        return path

    def apk_info(self, path: Path) -> ApkInfo:
        return apk_info(path)

    # -- internals ----------------------------------------------------------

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
            versions = read_json(versions_path)
            versions[url] = version
            write_json(versions_path, versions)
        return Release(app_id, version, url, tag)

    def _resolve_url(self, app_id: str, source: UrlSource) -> Release:
        url = str(source.url)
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
            return Release(app_id, entry["version"], url, None)
        version = apk_info(path).version_name
        state = read_json(state_path)
        state[url] = {
            "etag": resp_headers.get("ETag"),
            "last_modified": resp_headers.get("Last-Modified"),
            "version": version,
        }
        write_json(state_path, state)
        return Release(app_id, version, url, None)


def suggest_patterns(asset_names: list[str], abi: str) -> list[str]:
    """Anchored regex patterns for asset names, with the abi replaced by `{abi}`."""
    out: list[str] = []
    for name in asset_names:
        parts = name.split(abi) if abi else [name]
        pattern = "{abi}".join(re.escape(p) for p in parts) + "$"
        if pattern not in out:
            out.append(pattern)
    return out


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
