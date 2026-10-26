"""File browser: path guard for /sdcard, toybox `ls` parser, sectioned reads that resolve symlinks, temp streaming,
writes (delete, rename, move, mkdir, upload) on resolved paths."""

import logging
import posixpath
import re
import shlex
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal

import python_multipart
from python_multipart.multipart import parse_options_header
from starlette.concurrency import run_in_threadpool

from sword.adb import Result
from sword.devtools.live import run_sections

log = logging.getLogger(__name__)

ROOT = "/sdcard"
VIEW_LIMIT = 1024 * 1024
DOWNLOAD_LIMIT = 2 * 1024**3
UPLOAD_LIMIT = 2 * 1024**3
# the text fields of an upload form (path, overwrite) together
FIELDS_LIMIT = 64 * 1024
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
# `/sdcard` itself is a link to one of these; anything wider (`/storage`, `/`) would let foreign paths pass
REAL_ROOT_RE = re.compile(r"^/storage/(emulated/\d+|self/primary)$")
# the mode column of `ls -ld`: its first character is the type
MODE_RE = re.compile(r"^[-dlcbps][-rwxsStT]{9}")
# rm of a big folder or mv across a FUSE mount can take a while
WRITE_TIMEOUT = 120


class PathError(ValueError):
    pass


class ListingFormatError(Exception):
    pass


class UploadTooLarge(Exception):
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
    """The /sdcard form of a `realpath` result, or None when it lies outside the root.

    /sdcard itself is a symlink on Android (to /storage/emulated/0 or /storage/self/primary), so a target under
    the resolved root counts as well and maps back to /sdcard.
    """
    for root in (ROOT, real_root):
        if real == root:
            return ROOT
        if real.startswith(root + "/"):
            return ROOT + real[len(root) :]
    return None


def _real_root(out: str) -> str:
    """The `realpath /sdcard` answer when it is a user storage mount, else ROOT (so only /sdcard/... passes)."""
    root = out.strip()
    return root if REAL_ROOT_RE.fullmatch(root) else ROOT


def _checked(path: str, out: str, real_root: str) -> str:
    """A `realpath` answer for `path`, refused unless normalized and under the root. Raises PathError or
    FileNotFoundError."""
    real = out.strip()
    if not real:
        raise FileNotFoundError(path)
    if real != posixpath.normpath(real) or _under_root(real, real_root) is None:
        raise PathError(f"{path} leads outside {ROOT}")
    return real


def _resolve(adb: Any, serial: str, path: str) -> tuple[str, str]:
    """(real path, real root) of `path` from one shell call. Raises PathError or FileNotFoundError.

    Every read checks where `path` really leads, so a symlink below /sdcard cannot open a folder outside it; the
    caller then works on the returned real path, not on `path`.
    """
    out = run_sections(
        adb, serial, {"root": f"realpath {ROOT} 2>/dev/null", "real": f"realpath {shlex.quote(path)} 2>/dev/null"}
    )
    real_root = _real_root(out["root"])
    return _checked(path, out["real"], real_root), real_root


def read_listing(adb: Any, serial: str, path: str) -> Listing:
    """The folder `path` (from safe_path); link entries are resolved in a third call, only when there are any.

    Raises NotADirectoryError for a missing folder or a file (a resolver may still print a path whose last
    component is missing), PermissionError with ls's message when the folder cannot be listed, ListingFormatError
    when ls printed something else that the parser does not understand.
    """
    real, real_root = _resolve(adb, serial, path)
    q = shlex.quote(real)
    # a path changed into a link between the two calls is the residual window; the shell user's own rights still apply
    out = run_sections(
        adb, serial, {"isdir": f"test -d {q} && echo dir", "ls": f"ls -la --full-time {shlex.quote(real + '/')} 2>&1"}
    )
    if out["isdir"].strip() != "dir":
        raise NotADirectoryError(path)
    # a readable folder lists at least `.`; anything else is ls's error or a format the parser does not know
    if not any(LS_RE.match(line) for line in out["ls"].splitlines()):
        lines = out["ls"].strip().splitlines()
        first = lines[0] if lines else "no output"
        if "Permission denied" in out["ls"]:
            log.warning("cannot list %s: %s", real, first)
            raise PermissionError(first)
        log.warning("cannot list %s: unrecognized listing format: %r", real, first)
        raise ListingFormatError(f"unrecognized listing format: {first}")
    entries = parse_ls(out["ls"])
    links = [e for e in entries if e.kind == "link"]
    if links:
        sections = {}
        for i, e in enumerate(links):
            lq = shlex.quote(posixpath.join(real, e.name))
            sections[f"l{i}"] = f"realpath {lq} 2>/dev/null; test -d {lq} && echo dir"
        found = run_sections(adb, serial, sections)
        for i, e in enumerate(links):
            lines = found[f"l{i}"].splitlines()
            e.target_path = _under_root(lines[0].strip(), real_root) if lines else None
            e.target_is_dir = "dir" in lines[1:]
    return Listing(path, entries)


def read_stat(adb: Any, serial: str, path: str) -> FileStat:
    """Size and kind of the real path behind `path`; FileStat.path is that real path, to pull from.

    Raises PathError or FileNotFoundError. Between the `realpath` call and the stat (and the later pull) a component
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


# -- writes ----------------------------------------------------------------------
# Each write resolves every path it touches in ONE sectioned call, together with its existence and type checks, and
# then runs its command on the resolved real paths. A path being replaced by a link between the two calls is the
# residual window, as for the reads; `mv -n` still never overwrites.


def _kind(out: str) -> str | None:
    """The type character from `ls -ld` output, None when the path does not exist (ls printed nothing)."""
    line = out.strip().splitlines()[0] if out.strip() else ""
    return line[0] if MODE_RE.match(line) else None


def _lsd(path: str) -> str:
    # lstat: a link (even a dangling one) is seen as itself, not as its target
    return f"ls -ld {shlex.quote(path)} 2>/dev/null"


def _isdir(path: str) -> str:
    return f"test -d {shlex.quote(path)} && echo dir"


def _resolve_write(
    adb: Any, serial: str, links: dict[str, str], checks: dict[str, str]
) -> tuple[dict[str, str], dict[str, str], str]:
    """(real paths of `links`, output of `checks`, real root) from one shell call.

    `links` maps a section name to a path for `realpath`; every real path must lie under the root. Raises
    PathError or FileNotFoundError.
    """
    out = run_sections(
        adb,
        serial,
        {
            "root": f"realpath {ROOT} 2>/dev/null",
            **{k: f"realpath {shlex.quote(p)} 2>/dev/null" for k, p in links.items()},
            **checks,
        },
    )
    real_root = _real_root(out["root"])
    reals = {k: _checked(p, out[k], real_root) for k, p in links.items()}
    return reals, {k: out[k] for k in checks}, real_root


def _entry(path: str) -> tuple[str, str]:
    """(parent, name) of a path below the root: a write acts on the entry itself, so only its parent is resolved."""
    if path == ROOT:
        raise PathError(f"{ROOT} itself cannot be changed")
    return posixpath.dirname(path), posixpath.basename(path)


def delete(adb: Any, serial: str, path: str) -> Result:
    """`rm -f` a file or link (never its target), `rm -rf` a folder. Raises PathError, FileNotFoundError."""
    parent, name = _entry(path)
    reals, out, real_root = _resolve_write(adb, serial, {"parent": parent}, {"kind": _lsd(path)})
    real = posixpath.join(reals["parent"], name)
    # by user path _entry refused the root already; this catches a parent that resolves to the root's parent
    if _under_root(real, real_root) in (None, ROOT):
        raise PathError(f"{ROOT} itself cannot be deleted")
    kind = _kind(out["kind"])
    if kind is None:
        raise FileNotFoundError(path)
    flags = "-rf" if kind == "d" else "-f"
    return adb.shell(serial, f"rm {flags} -- {shlex.quote(real)}", timeout=WRITE_TIMEOUT)


def rename(adb: Any, serial: str, path: str, new_name: str) -> Result:
    """`mv -n` within the same folder. Raises PathError, FileNotFoundError, FileExistsError."""
    parent, _ = _entry(path)
    dest = posixpath.join(parent, safe_name(new_name))
    reals, out, _ = _resolve_write(adb, serial, {"parent": parent}, {"kind": _lsd(path), "dest": _lsd(dest)})
    if _kind(out["kind"]) is None:
        raise FileNotFoundError(path)
    if _kind(out["dest"]) is not None:
        raise FileExistsError(dest)
    src = posixpath.join(reals["parent"], posixpath.basename(path))
    dst = posixpath.join(reals["parent"], new_name)
    return adb.shell(serial, f"mv -n -- {shlex.quote(src)} {shlex.quote(dst)}", timeout=WRITE_TIMEOUT)


def move_dest(path: str, target: str) -> str:
    """Where `path` lands when moved into the folder `target` (both from safe_path)."""
    return posixpath.join(target, posixpath.basename(path))


def move(adb: Any, serial: str, path: str, target: str) -> Result:
    """`mv -n` into the existing folder `target`; a folder never into itself or below itself.

    Raises PathError, FileNotFoundError, NotADirectoryError (target), FileExistsError.
    """
    parent, name = _entry(path)
    dest = move_dest(path, target)
    reals, out, _ = _resolve_write(
        adb,
        serial,
        {"parent": parent, "target": target},
        {"kind": _lsd(path), "isdir": _isdir(target), "dest": _lsd(dest)},
    )
    kind = _kind(out["kind"])
    if kind is None:
        raise FileNotFoundError(path)
    if out["isdir"].strip() != "dir":
        raise NotADirectoryError(target)
    src = posixpath.join(reals["parent"], name)
    # resolved paths with a trailing slash: /a/b is inside /a, /ab is not; a link to a folder moves as a link
    if kind == "d" and (reals["target"] + "/").startswith(src + "/"):
        raise PathError(f"{path} cannot be moved into itself")
    if _kind(out["dest"]) is not None:
        raise FileExistsError(dest)
    dst = posixpath.join(reals["target"], name)
    return adb.shell(serial, f"mv -n -- {shlex.quote(src)} {shlex.quote(dst)}", timeout=WRITE_TIMEOUT)


def _new_entry(adb: Any, serial: str, folder: str, name: str) -> tuple[str, str | None]:
    """(real path of `folder`/`name`, its `ls -ld` type or None) after checking that `folder` is a folder under the
    root. Raises PathError, FileNotFoundError, NotADirectoryError."""
    dest = posixpath.join(folder, safe_name(name))
    reals, out, _ = _resolve_write(adb, serial, {"folder": folder}, {"isdir": _isdir(folder), "dest": _lsd(dest)})
    if out["isdir"].strip() != "dir":
        raise NotADirectoryError(folder)
    return posixpath.join(reals["folder"], name), _kind(out["dest"])


def mkdir(adb: Any, serial: str, folder: str, name: str) -> Result:
    """`mkdir` a new folder `name` in `folder`. Raises PathError, FileNotFoundError, NotADirectoryError,
    FileExistsError."""
    real, kind = _new_entry(adb, serial, folder, name)
    if kind is not None:
        raise FileExistsError(posixpath.join(folder, name))
    return adb.shell(serial, f"mkdir -- {shlex.quote(real)}", timeout=10)


def push(adb: Any, serial: str, local: Path, folder: str, name: str, overwrite: bool) -> Result:
    """`adb push` the temp file `local` to `folder`/`name`; an existing file only with `overwrite`.

    A folder or link is never overwritten: adb would push into the folder or write through the link, wherever it
    points. Raises PathError, FileNotFoundError, NotADirectoryError, FileExistsError.
    """
    real, kind = _new_entry(adb, serial, folder, name)
    dest = posixpath.join(folder, name)
    if kind is not None and not (overwrite and kind == "-"):
        raise FileExistsError(dest if kind == "-" else f"{dest} (not a file)")
    return adb.push(serial, local, real, timeout=transfer_timeout(local.stat().st_size))


# -- upload body -------------------------------------------------------------------


@dataclass
class Upload:
    fields: dict[str, str] = field(default_factory=dict)
    # the client's file name as sent (None without a `file` part)
    filename: str | None = None
    size: int = 0


def client_basename(filename: str) -> str:
    """The last component of a client file name: some browsers send a full (even Windows) path."""
    return re.split(r"[/\\]", filename)[-1]


async def receive_upload(chunks: AsyncIterator[bytes], content_type: str, out: BinaryIO, limit: int) -> Upload:
    """Stream a multipart body: the one `file` part goes to `out`, counted, the other parts are small text fields.

    Raises UploadTooLarge as soon as the file passes `limit` bytes, ValueError for a malformed or incomplete body
    (no closing boundary). Nothing is buffered beyond one received chunk; the writes run in the threadpool.
    """
    _, params = parse_options_header(content_type)
    boundary = params.get(b"boundary")
    if not boundary:
        raise ValueError("not a multipart form")
    up = Upload()
    part: dict[str, Any] = {}
    headers: list[tuple[bytes, bytes]] = []
    pending: list[bytes] = []
    texts: dict[str, bytearray] = {}
    fields_size = 0
    header = [b"", b""]
    # finalize() does not check that the closing boundary arrived: a body cut off mid-file would pass as complete
    ended = {"file": False, "body": False}

    def on_part_begin() -> None:
        part.clear()
        headers.clear()

    def on_header_field(data: bytes, start: int, end: int) -> None:
        header[0] += data[start:end]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        header[1] += data[start:end]

    def on_header_end() -> None:
        headers.append((header[0].lower(), header[1]))
        header[0], header[1] = b"", b""

    def on_headers_finished() -> None:
        disposition = next((v for k, v in headers if k == b"content-disposition"), b"")
        _, opts = parse_options_header(disposition)
        name = opts.get(b"name", b"").decode("utf-8", "replace")
        if b"filename" in opts:
            if name != "file" or up.filename is not None:
                raise ValueError("only one file part named `file` is accepted")
            up.filename = opts[b"filename"].decode("utf-8", "replace")
            part["file"] = True
        else:
            part["file"] = False
            texts.setdefault(name, bytearray())
        part["name"] = name

    def on_part_data(data: bytes, start: int, end: int) -> None:
        nonlocal fields_size
        if part.get("file"):
            up.size += end - start
            if up.size <= limit:
                pending.append(data[start:end])
        else:
            fields_size += end - start
            if fields_size > FIELDS_LIMIT:
                raise ValueError("form fields too large")
            texts[part["name"]] += data[start:end]

    def on_part_end() -> None:
        if part.get("file"):
            ended["file"] = True

    def on_end() -> None:
        ended["body"] = True

    parser = python_multipart.MultipartParser(
        boundary,
        {
            "on_part_begin": on_part_begin,
            "on_header_field": on_header_field,
            "on_header_value": on_header_value,
            "on_header_end": on_header_end,
            "on_headers_finished": on_headers_finished,
            "on_part_data": on_part_data,
            "on_part_end": on_part_end,
            "on_end": on_end,
        },
    )
    try:
        async for chunk in chunks:
            parser.write(chunk)
            if up.size > limit:
                raise UploadTooLarge(f"the file is larger than {limit} bytes")
            if pending:
                data = b"".join(pending)
                pending.clear()
                await run_in_threadpool(out.write, data)
        parser.finalize()
    except python_multipart.exceptions.MultipartParseError as e:
        raise ValueError(f"malformed multipart body: {e}") from None
    if not ended["body"] or (up.filename is not None and not ended["file"]):
        raise ValueError("incomplete multipart body: the upload was cut off")
    try:
        up.fields = {k: v.decode("utf-8") for k, v in texts.items()}
    except UnicodeDecodeError:
        raise ValueError("form fields must be UTF-8") from None
    return up
