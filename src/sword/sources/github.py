"""GitHub releases: latest-release and release-history lookups (cached) and asset pattern matching."""

import logging
import re
import threading
import time
from pathlib import Path

import httpx

from .models import SourceError, abi_regex
from .url import read_json, write_json

log = logging.getLogger(__name__)

API = "https://api.github.com"
RELEASE_TTL = 3600
HISTORY_SIZE = 15
# without a Retry-After header GitHub asks to wait at least a minute after a secondary rate limit
SECONDARY_WAIT = 60.0

# monotonic time before which no API request is sent (GitHub's Retry-After); one value for the whole process
_backoff_until = 0.0
_backoff_lock = threading.Lock()


def _back_off(seconds: float) -> None:
    global _backoff_until
    with _backoff_lock:
        _backoff_until = max(_backoff_until, time.monotonic() + seconds)


def _backoff_left() -> float:
    with _backoff_lock:
        return _backoff_until - time.monotonic()


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return max(0.0, float(resp.headers["Retry-After"]))
    except (KeyError, ValueError):
        return None


def _headers(token: str | None) -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _get_json(client: httpx.Client, url: str, token: str | None) -> object:
    left = _backoff_left()
    if left > 0:
        raise SourceError(f"GitHub asked to wait before the next request; retry in {int(left) + 1} s ({url})")
    try:
        resp = client.get(url, headers=_headers(token))
    except httpx.HTTPError as e:
        raise SourceError(f"GitHub request {url} failed: {e}") from e
    if resp.status_code in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0":
        raise SourceError(
            f"GitHub API rate limit reached for {url} (HTTP {resp.status_code}); set GITHUB_TOKEN to raise the limit"
        )
    wait = _retry_after(resp)
    if resp.status_code in (403, 429) and (wait is not None or "secondary rate limit" in resp.text.lower()):
        wait = SECONDARY_WAIT if wait is None else wait
        _back_off(wait)
        raise SourceError(
            f"GitHub secondary rate limit reached for {url} (HTTP {resp.status_code}); retry in {int(wait)} s"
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


def _fresh(cached: dict) -> bool:
    try:
        return time.time() - float(cached.get("fetched_at", 0)) < RELEASE_TTL
    except (TypeError, ValueError):
        return False


def latest_release(client: httpx.Client, cache_dir: Path, repo: str, token: str | None) -> dict:
    path = cache_dir / "releases" / f"{repo.replace('/', '__')}.json"
    cached = read_json(path)
    stale = cached.get("release") if isinstance(cached.get("release"), dict) else None
    if stale is not None and _fresh(cached):
        return stale
    try:
        release = fetch_latest(client, repo, token)
    except SourceError as e:
        if stale is None:
            raise
        # offline or rate limited: the last known release beats no release at all
        log.warning("using the cached latest release of %s: %s", repo, e)
        return stale
    write_json(path, {"fetched_at": time.time(), "release": release})
    return release


def release_history(client: httpx.Client, cache_dir: Path, repo: str, token: str | None) -> list[dict]:
    """The newest releases of `repo` (newest first, drafts removed), cached like `latest_release`."""
    path = cache_dir / "releases" / f"{repo.replace('/', '__')}__history.json"
    cached = read_json(path)
    stale = cached.get("releases") if isinstance(cached.get("releases"), list) else None
    if stale is not None and _fresh(cached):
        return stale
    try:
        releases = fetch_history(client, repo, token)
    except SourceError as e:
        if stale is None:
            raise
        log.warning("using the cached release history of %s: %s", repo, e)
        return stale
    write_json(path, {"fetched_at": time.time(), "releases": releases})
    return releases


def find_asset(release: dict, repo: str, patterns: list[str], abi: str) -> str | None:
    """Browser download URL of the first asset matched by the first matching pattern, or None."""
    urls = [a["browser_download_url"] for a in release.get("assets", []) if a.get("browser_download_url")]
    for pattern in patterns:
        try:
            # "x86" must not pick the x86_64 asset: {abi} becomes a regex that matches only this ABI
            regex = re.compile(pattern.replace("{abi}", f"(?:{abi_regex(abi)})"))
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
