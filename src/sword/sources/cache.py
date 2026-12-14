"""Versioned APK cache: `<root>/<app_id>/<version>__<abi>.apk` plus an `index.json` per app.

Derived data only: the index is rebuilt from the files when missing or corrupt.
"""

import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from functools import cmp_to_key
from pathlib import Path

from .apk import apk_info, native_abis
from .models import SourceError, compare_versions
from .url import read_json, write_json

log = logging.getLogger(__name__)

UNIVERSAL = "universal"

# One lock per cache root, shared by every ApkCache on it: parallel apply runs store APKs at the same time, and an
# unlocked index read-modify-write would lose rows (a later prune then deletes the unindexed file).
_locks: dict[Path, threading.RLock] = {}
_locks_guard = threading.Lock()


def _lock_for(root: Path) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(root.resolve(), threading.RLock())


@dataclass(frozen=True)
class CacheEntry:
    app_id: str
    version: str
    abi: str
    source_url: str
    sha256: str
    size: int
    downloaded_at: float
    path: Path
    version_code: int | None = field(default=None, compare=False)
    signer: str | None = field(default=None, compare=False)  # see ApkInfo.signer


def safe(value: str) -> str:
    """File-name-safe form of a version or ABI: only [A-Za-z0-9._-], never a leading dot."""
    out = re.sub(r"[^A-Za-z0-9._-]", "_", value)
    return "_" + out[1:] if out.startswith(".") else out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _newer_first(entries: list[CacheEntry]) -> list[CacheEntry]:
    """Newest first: by versionCode when both are known, else by parsed version when both parse, else by download time."""

    def cmp(a: CacheEntry, b: CacheEntry) -> int:
        order = compare_versions(a.version, b.version, a.version_code, b.version_code)
        if order:
            return -order
        if a.downloaded_at != b.downloaded_at:
            return -1 if a.downloaded_at > b.downloaded_at else 1
        return 0

    return sorted(entries, key=cmp_to_key(cmp))


class ApkCache:
    def __init__(self, root: Path):
        self.root = root
        self._lock = _lock_for(root)

    def store(self, app_id: str, abi: str, src: Path, source_url: str) -> CacheEntry:
        info = apk_info(src)
        version = info.version_name
        app_dir = self._dir(app_id)
        app_dir.mkdir(parents=True, exist_ok=True)
        dest = app_dir / f"{safe(version)}__{safe(abi)}.apk"
        fd, tmp_name = tempfile.mkstemp(dir=app_dir, prefix=".store.", suffix=".tmp")
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            shutil.copyfile(src, tmp)
            sha256, size = _sha256(tmp), tmp.stat().st_size
            # the file goes in under the lock too, so a concurrent prune never sees it unindexed
            with self._lock:
                os.replace(tmp, dest)
                entry = CacheEntry(
                    app_id, version, abi, source_url, sha256, size, time.time(), dest, info.version_code, info.signer
                )
                # re-storing the same version/abi replaces the entry (same file name)
                kept = [e for e in self.entries(app_id) if e.path != dest]
                self._write(app_id, [*kept, entry])
        finally:
            tmp.unlink(missing_ok=True)
        return entry

    def entries(self, app_id: str) -> list[CacheEntry]:
        with self._lock:
            return self._entries(app_id)

    def _entries(self, app_id: str) -> list[CacheEntry]:
        app_dir = self._dir(app_id)
        if not app_dir.is_dir():
            return []
        index = app_dir / "index.json"
        raw = read_json(index).get("entries") if index.exists() else None
        loaded = self._load(app_id, raw) if isinstance(raw, list) else None
        if loaded is None:
            loaded = self._rebuild(app_id)
            self._write(app_id, loaded)
            return _newer_first(loaded)
        present = [e for e in loaded if e.path.is_file()]
        if len(present) != len(loaded):
            self._write(app_id, present)
        return _newer_first(present)

    def get(self, app_id: str, version: str, abi: str) -> CacheEntry | None:
        found = [e for e in self.entries(app_id) if e.version == version]
        for wanted in (abi, UNIVERSAL):
            for e in found:
                if e.abi == wanted:
                    return e
        return None

    def verify(self, entry: CacheEntry) -> bool:
        try:
            ok = _sha256(entry.path) == entry.sha256
        except OSError:
            ok = False
        if not ok:
            with self._lock:
                current = [e for e in self.entries(entry.app_id) if e.path == entry.path]
                # stored again since `entry` was read (hashed outside the lock): the new file is not ours to delete
                if current and current[0].sha256 != entry.sha256:
                    return False
                log.warning("cached APK %s failed its checksum; deleting it", entry.path.name)
                entry.path.unlink(missing_ok=True)
                self._write(entry.app_id, [e for e in self.entries(entry.app_id) if e.path != entry.path])
        return ok

    def prune(self, app_id: str, keep: int, protect: AbstractSet[str]) -> list[CacheEntry]:
        with self._lock:
            return self._prune(app_id, keep, protect)

    def _prune(self, app_id: str, keep: int, protect: AbstractSet[str]) -> list[CacheEntry]:
        entries = self.entries(app_id)
        newest: dict[str, float] = {}
        for e in entries:
            newest[e.version] = max(newest.get(e.version, 0.0), e.downloaded_at)
        kept = set(sorted(newest, key=lambda v: newest[v], reverse=True)[: max(keep, 0)]) | set(protect)
        deleted = [e for e in entries if e.version not in kept]
        for e in deleted:
            e.path.unlink(missing_ok=True)
        remaining = [e for e in entries if e.version in kept]
        indexed = {e.path.name for e in remaining}
        for f in self._dir(app_id).glob("*.apk"):
            if f.name not in indexed:
                f.unlink(missing_ok=True)
        if deleted:
            self._write(app_id, remaining)
        return deleted

    def migrate_v1(self, cache_dir: Path, app_for_package: Callable[[str], str | None]) -> int:
        """Move flat v1 `<cache_dir>/apk/<sha256-of-url>.apk` files into the versioned layout."""
        moved = 0
        for f in sorted((cache_dir / "apk").glob("*.apk")):
            if not f.is_file():
                continue
            try:
                app_id = app_for_package(apk_info(f).package)
                if app_id is not None:
                    # v1 kept no ABI: an APK with native code for one ABI is that ABI's build, else universal
                    try:
                        abis = native_abis(f)
                    except SourceError:
                        abis = set()
                    self.store(app_id, abis.pop() if len(abis) == 1 else UNIVERSAL, f, "")
                    moved += 1
            except SourceError as e:
                log.warning("dropping unreadable v1 cache file %s: %s", f.name, e)
            f.unlink(missing_ok=True)
        return moved

    # -- internals ----------------------------------------------------------

    def _dir(self, app_id: str) -> Path:
        return self.root / safe(app_id)

    def _write(self, app_id: str, entries: list[CacheEntry]) -> None:
        rows = [
            {
                "version": e.version,
                "abi": e.abi,
                "file": e.path.name,
                "source_url": e.source_url,
                "sha256": e.sha256,
                "size": e.size,
                "downloaded_at": e.downloaded_at,
                "version_code": e.version_code,
                "signer": e.signer,
            }
            for e in entries
        ]
        write_json(self._dir(app_id) / "index.json", {"entries": rows})

    def _load(self, app_id: str, rows: list) -> list[CacheEntry] | None:
        out = []
        try:
            for r in rows:
                name = r["file"]
                if not isinstance(name, str) or Path(name).name != name:
                    return None
                out.append(
                    CacheEntry(
                        app_id,
                        str(r["version"]),
                        str(r["abi"]),
                        str(r["source_url"]),
                        str(r["sha256"]),
                        int(r["size"]),
                        float(r["downloaded_at"]),
                        self._dir(app_id) / name,
                        _opt_int(r.get("version_code")),
                        r.get("signer") if isinstance(r.get("signer"), str) else None,
                    )
                )
        except (KeyError, TypeError, ValueError):
            return None
        return out

    def _rebuild(self, app_id: str) -> list[CacheEntry]:
        out = []
        for f in sorted(self._dir(app_id).glob("*.apk")):
            try:
                info = apk_info(f)
            except SourceError:
                log.warning("dropping unreadable cached APK %s", f.name)
                f.unlink(missing_ok=True)
                continue
            abi = f.stem.rpartition("__")[2] or UNIVERSAL
            st = f.stat()
            out.append(
                CacheEntry(
                    app_id,
                    info.version_name,
                    abi,
                    "",
                    _sha256(f),
                    st.st_size,
                    st.st_mtime,
                    f,
                    info.version_code,
                    info.signer,
                )
            )
        return out

    def signer(self, app_id: str, version: str | None = None) -> str | None:
        """Recorded signer of `version` of the app, else (no version, or not cached) of its newest signed entry."""
        signed = [e for e in self.entries(app_id) if e.signer]
        exact = [e for e in signed if e.version == version]
        pick = exact or sorted(signed, key=lambda e: e.downloaded_at, reverse=True)
        return pick[0].signer if pick else None


def _opt_int(value: object) -> int | None:
    try:
        return None if value is None or isinstance(value, bool) else int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
