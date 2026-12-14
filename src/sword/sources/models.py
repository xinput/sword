import logging
import re
from dataclasses import dataclass, field

from packaging.version import InvalidVersion, Version

log = logging.getLogger(__name__)


class SourceError(Exception):
    """Readable failure while resolving or fetching an app (shown in the UI)."""


@dataclass(frozen=True)
class Release:
    app_id: str
    version: str | None
    url: str
    tag: str | None
    playstore: bool = False
    blocked: bool = False
    # versionCode of the APK when known; compared before the versionName (see `is_downgrade`)
    version_code: int | None = field(default=None, compare=False)
    # device ABI the release was resolved for: picks the member of an archive (`extract` with `{abi}`)
    abi: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class HistoryEntry:
    """A GitHub release of an app with the asset matched for one ABI; `cached_version` when its APK is cached."""

    tag: str
    url: str
    prerelease: bool
    published_at: str
    cached_version: str | None
    # versionName of the asset when known (cached or read once before), else None: the tag is not a versionName
    version: str | None = None


# regexes of the ABIs in file names; plain "x86" must not match "x86_64"
ABI_RES = {"arm64-v8a": "arm64-v8a", "armeabi-v7a": "armeabi-v7a", "x86_64": "x86_64", "x86": "x86(?!_64)"}


def abi_regex(abi: str) -> str:
    """Regex that matches `abi` in a file name, and no other ABI."""
    return ABI_RES.get(abi, re.escape(abi))


def tag_version(tag: str) -> str:
    """A release tag as a versionName guess: `v1.2.3` -> `1.2.3`."""
    return tag[1:] if len(tag) > 1 and tag[0] in "vV" and tag[1].isdigit() else tag


def _parse(v: str) -> Version | None:
    try:
        return Version(v)
    except InvalidVersion:
        return None


def compare_versions(a: str | None, b: str | None, a_code: int | None = None, b_code: int | None = None) -> int | None:
    """-1, 0 or 1 for a < b, a == b, a > b; None when the order is unknown.

    The versionCode decides when both are known (that is what Android compares); else the parsed versionNames.
    """
    if a_code is not None and b_code is not None:
        return (a_code > b_code) - (a_code < b_code)
    if a is None or b is None:
        return None
    if a == b:
        return 0
    pa, pb = _parse(a), _parse(b)
    if pa is None or pb is None:
        return None
    return (pa > pb) - (pa < pb)


def is_downgrade(
    installed: str, release: str, installed_code: int | None = None, release_code: int | None = None
) -> bool:
    """Whether installing `release` over `installed` goes back. An unknown order counts as a downgrade.

    Exception: with the release's versionCode known, an unknown order is no downgrade, because a plain
    `install -r` (no `-d`) is refused by Android when the versionCode really goes back.
    """
    order = compare_versions(release, installed, release_code, installed_code)
    if order is None:
        if release_code is not None:
            return False
        log.warning(
            "cannot compare versions %r and %r; not installing %r over %r", installed, release, release, installed
        )
        return True
    return order < 0
