"""GitHub releases: latest-release lookup (cached) and asset pattern matching."""

import re
import time
from pathlib import Path

import httpx

from .models import SourceError
from .url import read_json, write_json

API = "https://api.github.com"
RELEASE_TTL = 3600


def _headers(token: str | None) -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def fetch_latest(client: httpx.Client, repo: str, token: str | None) -> dict:
    url = f"{API}/repos/{repo}/releases/latest"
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
        data = resp.json()
    except ValueError as e:
        raise SourceError(f"GitHub request {url} returned invalid JSON") from e
    if not isinstance(data, dict):
        raise SourceError(f"GitHub request {url} returned an unexpected response")
    return data


def latest_release(client: httpx.Client, cache_dir: Path, repo: str, token: str | None) -> dict:
    path = cache_dir / "releases" / f"{repo.replace('/', '__')}.json"
    cached = read_json(path)
    if isinstance(cached.get("release"), dict) and time.time() - float(cached.get("fetched_at", 0)) < RELEASE_TTL:
        return cached["release"]
    release = fetch_latest(client, repo, token)
    write_json(path, {"fetched_at": time.time(), "release": release})
    return release


def match_asset(release: dict, repo: str, patterns: list[str], abi: str) -> str:
    """Browser download URL of the first asset matched by the first matching pattern."""
    urls = [a["browser_download_url"] for a in release.get("assets", []) if a.get("browser_download_url")]
    for pattern in patterns:
        try:
            regex = re.compile(pattern.replace("{abi}", re.escape(abi)))
        except re.error as e:
            raise SourceError(f"invalid asset pattern {pattern!r} for {repo}: {e}") from e
        for url in urls:
            if regex.search(url):
                return url
    tag = release.get("tag_name")
    names = ", ".join(u.rsplit("/", 1)[-1] for u in urls) or "none"
    raise SourceError(f"no asset of {repo} release {tag} matches patterns {patterns} for abi {abi}; assets: {names}")
