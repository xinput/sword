"""File browser: path guard for /sdcard, toybox `ls` parser, sectioned reads that resolve symlinks, temp streaming."""

import logging
import posixpath
import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal

from sword.devtools.live import run_sections

log = logging.getLogger(__name__)

ROOT = "/sdcard"
VIEW_LIMIT = 1024 * 1024
DOWNLOAD_LIMIT = 2 * 1024**3
CHUNK = 64 * 1024
FORBIDDEN = ("\x00", "\n", "\r")

# toybox `ls -la --full-time`: mode, links, owner, group, size, date time.nanos zone, then the name after one space
LS_RE = re.compile(
    r"^(?P<type>[-dlcbps])\S{9}\S*\s+\d+\s+\S+\s+\S+\s+(?P<size>\d+)\s+"
    r"(?P<mtime>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\.\d+)?\s+(?P<zone>[+-]\d{4}) (?P<name>.+)$"
)
KINDS = {"d": "dir", "-": "file", "l": "link"}


class PathError(ValueError):
    pass


@dataclass
class Entry:
    name: str
    kind: Literal["dir", "file", "link"]
    size: int
    mtime: datetime
    link_target: str | None = None
    # for a link: the /sdcard form of its resolved target when that is under the root, else None
    target_path: str | None = None
    target_is_dir: bool = False


@dataclass
class Listing:
    path: str
    entries: list[Entry]


@dataclass
class FileStat:
    path: str
    size: int
    regular: bool


def safe_path(raw: str) -> str:
    """Join `raw` to ROOT and normalize; the result must be ROOT or below it. Raises PathError."""
    if any(c in raw for c in FORBIDDEN):
        raise PathError("path must not contain NUL or line breaks")
    path = posixpath.normpath(posixpath.join(ROOT, raw))
    if path != ROOT and not path.startswith(ROOT + "/"):
        raise PathError(f"path must be under {ROOT}")
    return path


def safe_name(name: str) -> str:
    """A single file or folder name: no `/`, NUL or line breaks, not `.`/`..`, at most 255 bytes. Raises PathError."""
    if not name or name in (".", "..") or "/" in name or any(c in name for c in FORBIDDEN):
        raise PathError("name must not be empty, . or .., and must not contain /, NUL or line breaks")
    if len(name.encode()) > 255:
        raise PathError("name must be at most 255 bytes")
    return name


def parse_ls(text: str) -> list[Entry]:
    """Entries of toybox `ls -la --full-time` without `.` and `..`: folders first, then by name."""
    entries: list[Entry] = []
    for line in text.splitlines():
        m = LS_RE.match(line)
        if m is None or m["type"] not in KINDS:
            if line and not line.startswith("total "):
                log.debug("skipping ls line %r", line)
            continue
        kind = KINDS[m["type"]]
        name, target = m["name"], None
        if kind == "link" and " -> " in name:
            # only a link line carries ` -> `; a file name containing it stays whole
            name, target = name.split(" -> ", 1)
        if name in (".", ".."):
            continue
        mtime = datetime.strptime(f"{m['mtime']} {m['zone']}", "%Y-%m-%d %H:%M:%S %z")
        entries.append(Entry(name, kind, int(m["size"]), mtime, target))  # type: ignore[arg-type]
    return sorted(entries, key=lambda e: (e.kind != "dir", e.name))


def _under_root(real: str, real_root: str) -> str | None:
    """The /sdcard form of a `readlink -f` result, or None when it lies outside the root.

    /sdcard itself is a symlink on Android (to /storage/emulated/0 or /storage/self/primary), so a target under
    the resolved root counts as well and maps back to /sdcard.
    """
    for root in (ROOT, real_root):
        if real == root:
            return ROOT
        if real.startswith(root + "/"):
            return ROOT + real[len(root) :]
    return None


def _resolve(adb: Any, serial: str, path: str, extra: dict[str, str]) -> dict[str, str]:
    """One shell call: the resolved root, the resolved `path`, plus `extra`. Raises PathError or FileNotFoundError.

    Every read checks where `path` really leads, so a symlink below /sdcard cannot open a folder outside it.
    """
    out = run_sections(
        adb, serial, {"root": f"readlink -f {ROOT}", "real": f"readlink -f {shlex.quote(path)}", **extra}
    )
    real = out["real"].strip()
    if not real:
        raise FileNotFoundError(path)
    if _under_root(real, out["root"].strip() or ROOT) is None:
        raise PathError(f"{path} leads outside {ROOT}")
    return out


def read_listing(adb: Any, serial: str, path: str) -> Listing:
    """The folder `path` (from safe_path); link entries are resolved in a second call, only when there are any."""
    # the trailing slash lists the folder a link points at (the root itself is one), not the link
    listing = _resolve(adb, serial, path, {"ls": f"ls -la --full-time {shlex.quote(path.rstrip('/') + '/')}"})
    entries = parse_ls(listing["ls"])
    links = [e for e in entries if e.kind == "link"]
    if links:
        real_root = listing["root"].strip() or ROOT
        sections = {}
        for i, e in enumerate(links):
            q = shlex.quote(posixpath.join(path, e.name))
            sections[f"l{i}"] = f"readlink -f {q}; test -d {q} && echo dir"
        out = run_sections(adb, serial, sections)
        for i, e in enumerate(links):
            lines = out[f"l{i}"].splitlines()
            e.target_path = _under_root(lines[0].strip(), real_root) if lines else None
            e.target_is_dir = "dir" in lines[1:]
    return Listing(path, entries)


def read_stat(adb: Any, serial: str, path: str) -> FileStat:
    """Size and kind of `path` after following links (`stat -L`). Raises PathError or FileNotFoundError."""
    out = _resolve(adb, serial, path, {"stat": f"stat -L -c {shlex.quote('%s %F')} {shlex.quote(path)}"})
    size, _, kind = out["stat"].strip().partition(" ")
    if not size.isdigit():
        raise FileNotFoundError(path)
    # toybox and GNU print "regular file" or "regular empty file"
    return FileStat(path, int(size), kind.startswith("regular"))


class TempStream:
    """Iterate a temp file in chunks and delete it once: at the end, on a read error, on close() or when collected.

    A plain generator would miss the case where the client is gone before the first chunk: an unstarted generator
    never reaches its `finally`. The file is opened lazily, in the thread that reads it.
    """

    def __init__(self, local: Path):
        self.local = local
        self._fh: BinaryIO | None = None

    def __iter__(self) -> Iterator[bytes]:
        return self

    def __next__(self) -> bytes:
        try:
            if self._fh is None:
                self._fh = self.local.open("rb")
            chunk = self._fh.read(CHUNK)
        except BaseException:
            self.close()
            raise
        if not chunk:
            self.close()
            raise StopIteration
        return chunk

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        self.local.unlink(missing_ok=True)

    def __del__(self) -> None:
        self.close()
