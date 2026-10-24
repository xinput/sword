from dataclasses import dataclass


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


@dataclass(frozen=True)
class HistoryEntry:
    """A GitHub release of an app with the asset matched for one ABI; `cached_version` when its APK is cached."""

    tag: str
    url: str
    prerelease: bool
    published_at: str
    cached_version: str | None
