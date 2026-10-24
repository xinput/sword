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
# temp files under <data>/tmp; swept at startup
PULL_PREFIX = "pull-"
PUSH_PREFIX = "push-"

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
    skipped, parsed = 0, 0
    for line in text.splitlines():
        m = LS_RE.match(line)
        if m is None or m["type"] not in KINDS:
            if line and not line.startswith("total "):
                skipped += 1
                log.debug("skipping ls line %r", line)
            continue
        parsed += 1
        kind = KINDS[m["type"]]
        name, target = m["name"], None
        if kind == "link" and " -> " in name:
            # only a link line carries ` -> `; a file name containing it stays whole
            name, target = name.split(" -> ", 1)
        if name in (".", ".."):
            continue
        mtime = datetime.strptime(f"{m['mtime']} {m['zone']}", "%Y-%m-%d %H:%M:%S %z")
        entries.append(Entry(name, kind, int(m["size"]), mtime, target))  # type: ignore[arg-type]
    if skipped and not parsed:
        # not one line understood: the output format differs from the one the parser knows
        log.warning("cannot parse any of %d ls lines", skipped)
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


def _resolve(adb: Any, serial: str, path: str) -> tuple[str, str]:
    """(real path, real root) of `path` from one shell call. Raises PathError or FileNotFoundError.

    Every read checks where `path` really leads, so a symlink below /sdcard cannot open a folder outside it; the
    caller then works on the returned real path, not on `path`.
    """
    out = run_sections(adb, serial, {"root": f"readlink -f {ROOT}", "real": f"readlink -f {shlex.quote(path)}"})
    real, root = out["real"].strip(), out["root"].strip()
    # only a storage mount counts as the real root: an answer like "/" would let every path pass
    real_root = root if root.startswith("/storage/") and root == posixpath.normpath(root) else ROOT
    if not real:
        raise FileNotFoundError(path)
    if real != posixpath.normpath(real) or _under_root(real, real_root) is None:
        raise PathError(f"{path} leads outside {ROOT}")
    return real, real_root


def read_listing(adb: Any, serial: str, path: str) -> Listing:
    """The folder `path` (from safe_path); link entries are resolved in a third call, only when there are any.

    Raises NotADirectoryError for a missing folder or a file (toybox `readlink -f` still prints a path whose last
    component is missing), PermissionError with ls's message when the folder cannot be listed.
    """
    real, real_root = _resolve(adb, serial, path)
    q = shlex.quote(real)
    # a path changed into a link between the two calls is the residual window; the shell user's own rights still apply
    out = run_sections(
        adb, serial, {"isdir": f"test -d {q} && echo dir", "ls": f"ls -la --full-time {shlex.quote(real + '/')} 2>&1"}
    )
    if out["isdir"].strip() != "dir":
        raise NotADirectoryError(path)
    # a readable folder lists at least `.`; anything else is ls's error (permission denied, say)
    if not any(LS_RE.match(line) for line in out["ls"].splitlines()):
        lines = out["ls"].strip().splitlines()
        raise PermissionError(lines[0] if lines else "no output")
    entries = parse_ls(out["ls"])
    links = [e for e in entries if e.kind == "link"]
    if links:
        sections = {}
        for i, e in enumerate(links):
            lq = shlex.quote(posixpath.join(real, e.name))
            sections[f"l{i}"] = f"readlink -f {lq}; test -d {lq} && echo dir"
        found = run_sections(adb, serial, sections)
        for i, e in enumerate(links):
            lines = found[f"l{i}"].splitlines()
            e.target_path = _under_root(lines[0].strip(), real_root) if lines else None
            e.target_is_dir = "dir" in lines[1:]
    return Listing(path, entries)


def read_stat(adb: Any, serial: str, path: str) -> FileStat:
    """Size and kind of the real path behind `path`; FileStat.path is that real path, to pull from.

    Raises PathError or FileNotFoundError. Between the `readlink` call and the stat (and the later pull) a component
    could still be replaced by a link: that residual window only reaches what the adb shell user may read anyway.
    """
    real, _ = _resolve(adb, serial, path)
    out = run_sections(adb, serial, {"stat": f"stat -c {shlex.quote('%s %F')} {shlex.quote(real)}"})
    size, _, kind = out["stat"].strip().partition(" ")
    if not size.isdigit():
        raise FileNotFoundError(path)
    # toybox and GNU print "regular file" or "regular empty file"
    return FileStat(real, int(size), kind.startswith("regular"))


def transfer_timeout(size: int) -> float:
    """Seconds for an adb pull or push of `size` bytes: about 1 MB/s, at least 60 s, at most an hour."""
    return min(3600, max(60, size / 1_000_000))


def sweep_tmp(tmp: Path) -> None:
    """Remove pull and push temp files a crash left in <data>/tmp."""
    if not tmp.is_dir():
        return
    for p in [*tmp.glob(PULL_PREFIX + "*"), *tmp.glob(PUSH_PREFIX + "*")]:
        try:
            p.unlink()
        except OSError as e:
            log.warning("cannot remove temp file %s: %s", p, e)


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
