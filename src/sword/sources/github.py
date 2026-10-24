"""GitHub releases: latest-release and release-history lookups (cached) and asset pattern matching."""

import re
import time
from pathlib import Path

import httpx

from .models import SourceError
from .url import read_json, write_json

API = "https://api.github.com"
RELEASE_TTL = 3600
HISTORY_SIZE = 15


def _headers(token: str | None) -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _get_json(client: httpx.Client, url: str, token: str | None) -> object:
    try:
        resp = client.get(url, headers=_headers(token))
    except httpx.HTTPError as e:
        raise SourceError(f"GitHub request {url} failed: {e}") from e
    if resp.status_code in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0":
        raise SourceError(
            f"GitHub API rate limit reached for {url} (HTTP {resp.status_code}); set GITHUB_TOKEN to raise the limit"
        )
    if resp.status_code != 200:
        raise SourceError(f"GitHub request {url} failed: HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError as e:
        raise SourceError(f"GitHub request {url} returned invalid JSON") from e


def fetch_latest(client: httpx.Client, repo: str, token: str | None) -> dict:
    url = f"{API}/repos/{repo}/releases/latest"
    data = _get_json(client, url, token)
    if not isinstance(data, dict):
        raise SourceError(f"GitHub request {url} returned an unexpected response")
    return data


def fetch_history(client: httpx.Client, repo: str, token: str | None) -> list[dict]:
    url = f"{API}/repos/{repo}/releases?per_page={HISTORY_SIZE}"
    data = _get_json(client, url, token)
    if not isinstance(data, list):
        raise SourceError(f"GitHub request {url} returned an unexpected response")
    return [r for r in data if isinstance(r, dict) and not r.get("draft")]


def latest_release(client: httpx.Client, cache_dir: Path, repo: str, token: str | None) -> dict:
    path = cache_dir / "releases" / f"{repo.replace('/', '__')}.json"
    cached = read_json(path)
    if isinstance(cached.get("release"), dict) and time.time() - float(cached.get("fetched_at", 0)) < RELEASE_TTL:
        return cached["release"]
    release = fetch_latest(client, repo, token)
    write_json(path, {"fetched_at": time.time(), "release": release})
    return release


def release_history(client: httpx.Client, cache_dir: Path, repo: str, token: str | None) -> list[dict]:
    """The newest releases of `repo` (newest first, drafts removed), cached like `latest_release`."""
    path = cache_dir / "releases" / f"{repo.replace('/', '__')}__history.json"
    cached = read_json(path)
    if isinstance(cached.get("releases"), list) and time.time() - float(cached.get("fetched_at", 0)) < RELEASE_TTL:
        return cached["releases"]
    releases = fetch_history(client, repo, token)
    write_json(path, {"fetched_at": time.time(), "releases": releases})
    return releases


def find_asset(release: dict, repo: str, patterns: list[str], abi: str) -> str | None:
    """Browser download URL of the first asset matched by the first matching pattern, or None."""
    urls = [a["browser_download_url"] for a in release.get("assets", []) if a.get("browser_download_url")]
    for pattern in patterns:
        try:
            regex = re.compile(pattern.replace("{abi}", re.escape(abi)))
        except re.error as e:
            raise SourceError(f"invalid asset pattern {pattern!r} for {repo}: {e}") from e
        for url in urls:
            if regex.search(url):
                return url
    return None


def match_asset(release: dict, repo: str, patterns: list[str], abi: str) -> str:
    """Like `find_asset`, but a release without a matching asset is an error."""
    url = find_asset(release, repo, patterns, abi)
    if url is not None:
        return url
    urls = [a["browser_download_url"] for a in release.get("assets", []) if a.get("browser_download_url")]
    tag = release.get("tag_name")
    names = ", ".join(u.rsplit("/", 1)[-1] for u in urls) or "none"
    raise SourceError(f"no asset of {repo} release {tag} matches patterns {patterns} for abi {abi}; assets: {names}")
