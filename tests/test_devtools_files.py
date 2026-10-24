import re
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest
from sqlalchemy import select

from sword.adb import FakeAdb
from sword.db import LogRow
from sword.devtools import files as f

FIX = Path(__file__).parent / "fixtures" / "devtools"
REAL = "/storage/emulated/0"
HOSTILE = "/sdcard/x; rm -rf $(id) `id` 'q\" ä"


def real(path: str, target: str | None = None) -> dict[str, str]:
    """The `readlink -f` reply for `path`: its place under the real root unless `target` is given."""
    return {f"readlink -f {shlex.quote(path)}": (target or REAL + path[len(f.ROOT) :]) + "\n"}


def stat(path: str, size: int, kind: str = "regular file") -> dict[str, str]:
    return {f"stat -L -c '%s %F' {shlex.quote(path)}": f"{size} {kind}\n"}


class FilesAdb(FakeAdb):
    """Answers each section of a sectioned script from `cmds` (command -> output); pulls from `files`."""

    def __init__(self, cmds: dict[str, str] | None = None, files: dict[str, bytes] | None = None):
        super().__init__()
        self.cmds = {"readlink -f /sdcard": REAL + "\n", **(cmds or {})}
        self.files = files or {}

    def shell(self, serial, *args, timeout=None):
        m = re.search(r"echo (@@SWORD\w+?@@)\w+@@; ", args[0]) if args else None
        if m is None:
            return super().shell(serial, *args, timeout=timeout)
        script = args[0]
        self.calls.append(("shell", serial, script))
        mark = re.escape(m.group(1))
        found = re.findall(mark + r"(\w+)@@; (.*?)(?=; echo " + mark + r"|\Z)", script, re.DOTALL)
        return self._ok("".join(f"{m.group(1)}{name}@@\n{self.cmds.get(cmd, '')}" for name, cmd in found))

    def pull(self, serial, remote, local):
        self.calls.append(("pull", serial, remote, str(local)))
        if remote not in self.files:
            # a real pull may leave a partial file behind before it fails
            Path(local).write_bytes(b"partial")
            return self._failed()
        Path(local).write_bytes(self.files[remote])
        return self._ok()


def words(script: str) -> list[str]:
    """The words a POSIX shell sees, with `;` and `&&` split off."""
    return list(shlex.shlex(script, posix=True, punctuation_chars=True))


def shells(adb) -> list[str]:
    return [c[2] for c in adb.calls if c[0] == "shell"]


def pulls(adb) -> list[tuple]:
    return [c for c in adb.calls if c[0] == "pull"]


def setup(make_client, cmds=None, files=None):
    client = make_client()
    sw = client.app.state.sword
    sw.manager.adb = adb = FilesAdb(cmds, files)
    return client, adb, sw.config.devices[0].name


def tmp_files(client) -> list[Path]:
    d = client.app.state.sword.settings.data_dir / "tmp"
    return list(d.iterdir()) if d.exists() else []


# -- path guard ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("", "/sdcard"),
        ("/sdcard", "/sdcard"),
        ("/sdcard/", "/sdcard"),
        ("Download", "/sdcard/Download"),
        ("/sdcard/Movies/a b.mkv", "/sdcard/Movies/a b.mkv"),
        ("/sdcard/./a//b/", "/sdcard/a/b"),
        ("/sdcard/a/../b", "/sdcard/b"),
        ("/sdcard/; rm -rf $(id)", "/sdcard/; rm -rf $(id)"),
        ("/sdcard/ä `id`", "/sdcard/ä `id`"),
    ],
)
def test_safe_path_table_allowed(raw, want):
    assert f.safe_path(raw) == want


@pytest.mark.parametrize(
    "raw",
    [
        "/data",
        "../data",
        "../../data",
        "/sdcard/../data",
        "/sdcardx",
        "//sdcard",
        "/",
        "/sdcard/a\x00b",
        "a\nb",
        "a\rb",
    ],
)
def test_safe_path_table_refused(raw):
    with pytest.raises(f.PathError):
        f.safe_path(raw)


def test_safe_name_table():
    for ok in ["a b.txt", "ä", "$(id)", "; rm -rf", ".hidden", "...", "x" * 255, "ä" * 127]:
        assert f.safe_name(ok) == ok
    for bad in ["", ".", "..", "a/b", "/", "a\x00", "a\nb", "a\rb", "x" * 256, "ä" * 128]:
        with pytest.raises(f.PathError):
            f.safe_name(bad)


# -- parser ----------------------------------------------------------------------


def test_parse_ls_fixture():
    entries = f.parse_ls((FIX / "ls_la.txt").read_text())
    by = {e.name: e for e in entries}
    assert "." not in by and ".." not in by
    # folders first, then by name
    assert [e.name for e in entries] == [
        ".hidden",
        "Download",
        "Movies",
        "old photos",
        " leading space",
        "a b.mkv",
        "evil",
        "media",
        "notes -> not a link.txt",
    ]
    assert by["Movies"].kind == "dir"
    mkv = by["a b.mkv"]
    assert (mkv.kind, mkv.size, mkv.link_target) == ("file", 1048576, None)
    assert mkv.mtime == datetime(2026, 10, 18, 21, 0, tzinfo=timezone(timedelta(hours=2)))
    # ` -> ` splits only a link line
    assert by["notes -> not a link.txt"].kind == "file"
    media = by["media"]
    assert (media.kind, media.link_target) == ("link", "/storage/emulated/0/Movies")
    assert by[" leading space"].size == 0


def test_parse_ls_skips_noise():
    assert f.parse_ls("total 0\nls: /sdcard/x: Permission denied\ngarbage\n") == []


# -- listing ---------------------------------------------------------------------


def test_listing_page_shell_does_not_touch_device(make_client):
    client, adb, dev = setup(make_client)
    r = client.get(f"/devices/{dev}/files", params={"path": "/sdcard/old photos"})
    assert r.status_code == 200
    assert adb.calls == []
    assert f'hx-get="/devices/{dev}/files/live?path=%2Fsdcard%2Fold+photos"' in r.text


def test_listing_refuses_bad_path_before_adb(make_client):
    client, adb, dev = setup(make_client)
    for route in ("files", "files/live", "files/view", "files/download"):
        for raw in ("/data", "/sdcard/../data", "a\x00b"):
            assert client.get(f"/devices/{dev}/{route}", params={"path": raw}).status_code == 400
    assert adb.calls == []


def test_listing_unknown_device_404(make_client):
    client, _, _ = setup(make_client)
    assert client.get("/devices/nope/files/live").status_code == 404


def test_listing_renders_fixture(make_client):
    cmds = {
        **real("/sdcard"),
        "ls -la --full-time /sdcard/": (FIX / "ls_la.txt").read_text(),
        "readlink -f /sdcard/media; test -d /sdcard/media && echo dir": "/storage/emulated/0/Movies\ndir\n",
        "readlink -f /sdcard/evil; test -d /sdcard/evil && echo dir": "/data\ndir\n",
    }
    client, adb, dev = setup(make_client, cmds)
    r = client.get(f"/devices/{dev}/files/live", params={"path": ""})
    assert r.status_code == 200
    assert f'href="/devices/{dev}/files?path=%2Fsdcard%2Fold+photos"' in r.text
    assert f'href="/devices/{dev}/files/view?path=%2Fsdcard%2Fa+b.mkv"' in r.text
    assert f'href="/devices/{dev}/files/download?path=%2Fsdcard%2Fa+b.mkv"' in r.text
    assert "notes -&gt; not a link.txt" in r.text
    # one call for the listing, one for the two links
    assert len(shells(adb)) == 2
    assert all(c[0] != "pull" for c in adb.calls)


def test_listing_quotes_path(make_client):
    path = HOSTILE
    name = "y$(id); `x` 'z'"
    link = f"{path}/{name}"
    ls = f"lrwxrwxrwx 1 root sdcard_rw 5 2026-10-17 07:00:00.000000000 +0200 {name} -> /data\n"
    link_cmd = f"readlink -f {shlex.quote(link)}; test -d {shlex.quote(link)} && echo dir"
    cmds = {**real(path), f"ls -la --full-time {shlex.quote(path + '/')}": ls}
    client, adb, dev = setup(make_client, cmds)
    r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert r.status_code == 200
    first, second = shells(adb)
    mark = re.search(r"echo (@@SWORD\w+?@@)", first).group(1)
    assert first == (
        f"echo {mark}root@@; readlink -f /sdcard; "
        f"echo {mark}real@@; readlink -f {shlex.quote(path)}; "
        f"echo {mark}ls@@; ls -la --full-time {shlex.quote(path + '/')}"
    )
    mark2 = re.search(r"echo (@@SWORD\w+?@@)", second).group(1)
    assert second == f"echo {mark2}l0@@; {link_cmd}"
    # a shell splits each hostile name back into exactly one word
    assert path in words(first) and path + "/" in words(first)
    assert words(second).count(link) == 2
    assert "y$(id); `x` &#39;z&#39;" in r.text


def test_link_outside_root_not_navigable(make_client):
    cmds = {
        **real("/sdcard"),
        "ls -la --full-time /sdcard/": (FIX / "ls_la.txt").read_text(),
        "readlink -f /sdcard/media; test -d /sdcard/media && echo dir": "/storage/emulated/0/Movies\ndir\n",
        "readlink -f /sdcard/evil; test -d /sdcard/evil && echo dir": "/data\ndir\n",
    }
    client, _, dev = setup(make_client, cmds)
    r = client.get(f"/devices/{dev}/files/live")
    # media resolves under the root: it opens the folder it points at, in /sdcard form
    assert f'href="/devices/{dev}/files?path=%2Fsdcard%2FMovies"' in r.text
    assert "%2Fdata" not in r.text and "evil</a>" not in r.text
    assert "evil" in r.text


def test_typed_path_through_link_outside_root_refused(make_client):
    client, adb, dev = setup(make_client, real("/sdcard/evil", "/data"))
    for route in ("files/live", "files/view", "files/download"):
        assert client.get(f"/devices/{dev}/{route}", params={"path": "/sdcard/evil"}).status_code == 400
    assert pulls(adb) == []


def test_listing_breadcrumb(make_client):
    path = "/sdcard/Movies/a&b"
    client, _, dev = setup(make_client, {**real(path), f"ls -la --full-time {shlex.quote(path + '/')}": ""})
    r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert f'href="/devices/{dev}/files?path=%2Fsdcard"' in r.text
    assert f'href="/devices/{dev}/files?path=%2Fsdcard%2FMovies"' in r.text
    assert "a&amp;b" in r.text


def test_listing_missing_path(make_client):
    client, _, dev = setup(make_client)
    r = client.get(f"/devices/{dev}/files/live", params={"path": "/sdcard/gone"})
    assert r.status_code == 404


def test_listing_offline_banner(make_client):
    client, adb, dev = setup(make_client)
    adb.states = ["offline"]
    r = client.get(f"/devices/{dev}/files/live")
    assert r.status_code == 200 and "banner" in r.text and "offline" in r.text


# -- view ------------------------------------------------------------------------


def test_view_text_and_binary(make_client):
    text, binary = "/sdcard/notes.txt", "/sdcard/blob.bin"
    body = "hello <script>alert(1)</script> ä\n".encode()
    cmds = {**real(text), **stat(text, len(body)), **real(binary), **stat(binary, 3)}
    client, adb, dev = setup(make_client, cmds, {text: body, binary: b"\xff\xfe\x00"})
    r = client.get(f"/devices/{dev}/files/view", params={"path": text})
    assert r.status_code == 200
    assert '<pre class="file">hello &lt;script&gt;alert(1)&lt;/script&gt; ä\n</pre>' in r.text
    r = client.get(f"/devices/{dev}/files/view", params={"path": binary})
    assert r.status_code == 200 and "<pre" not in r.text
    assert f'href="/devices/{dev}/files/download?path=%2Fsdcard%2Fblob.bin"' in r.text
    assert [c[2] for c in pulls(adb)] == [text, binary]
    assert tmp_files(client) == []


def test_view_over_1mib_offers_download(make_client):
    path = "/sdcard/big.log"
    client, adb, dev = setup(make_client, {**real(path), **stat(path, f.VIEW_LIMIT + 1)})
    r = client.get(f"/devices/{dev}/files/view", params={"path": path})
    assert r.status_code == 200 and "<pre" not in r.text
    assert f'href="/devices/{dev}/files/download?path=%2Fsdcard%2Fbig.log"' in r.text
    assert pulls(adb) == []


def test_view_folder_refused(make_client):
    client, adb, dev = setup(make_client, {**real("/sdcard/Movies"), **stat("/sdcard/Movies", 4096, "directory")})
    assert client.get(f"/devices/{dev}/files/view", params={"path": "/sdcard/Movies"}).status_code == 400
    assert pulls(adb) == []


def test_view_takes_no_lock_and_writes_no_audit(make_client):
    path = "/sdcard/notes.txt"
    client, _, dev = setup(make_client, {**real(path), **stat(path, 2)}, {path: b"hi"})
    with client.app.state.sword.manager.device_lock(dev) as held:
        assert held
        assert client.get(f"/devices/{dev}/files/view", params={"path": path}).status_code == 200
        assert client.get(f"/devices/{dev}/files/download", params={"path": path}).status_code == 200
    with client.app.state.sword.sessions() as s:
        assert not [m for m in s.scalars(select(LogRow.message)) if m.startswith("audit ")]


# -- download --------------------------------------------------------------------


def test_download_streams_and_removes_temp(make_client):
    path = "/sdcard/Movies/a b.mkv"
    data = bytes(range(256)) * 1000
    client, adb, dev = setup(make_client, {**real(path), **stat(path, len(data))}, {path: data})
    r = client.get(f"/devices/{dev}/files/download", params={"path": path})
    assert r.status_code == 200
    assert r.content == data
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-length"] == str(len(data))
    (pull,) = pulls(adb)
    assert pull[2] == path
    local = Path(pull[3])
    # a random name under <data>/tmp, never derived from the remote one
    assert local.parent == client.app.state.sword.settings.data_dir / "tmp"
    assert "mkv" not in local.name and "a b" not in local.name
    assert tmp_files(client) == []


def test_download_413_above_2gib(make_client):
    path = "/sdcard/huge.mkv"
    client, adb, dev = setup(make_client, {**real(path), **stat(path, f.DOWNLOAD_LIMIT + 1)})
    assert client.get(f"/devices/{dev}/files/download", params={"path": path}).status_code == 413
    assert pulls(adb) == []


def test_download_folder_refused(make_client):
    client, adb, dev = setup(make_client, {**real("/sdcard/Movies"), **stat("/sdcard/Movies", 4096, "directory")})
    assert client.get(f"/devices/{dev}/files/download", params={"path": "/sdcard/Movies"}).status_code == 400
    assert pulls(adb) == []


def test_download_temp_removed_on_pull_error(make_client):
    path = "/sdcard/broken.bin"
    client, adb, dev = setup(make_client, {**real(path), **stat(path, 10)})
    r = client.get(f"/devices/{dev}/files/download", params={"path": path})
    assert r.status_code == 502
    assert len(pulls(adb)) == 1
    assert tmp_files(client) == []


def test_download_offline_503(make_client):
    client, adb, dev = setup(make_client)
    adb.states = ["offline"]
    assert client.get(f"/devices/{dev}/files/download", params={"path": "/sdcard/a"}).status_code == 503


def test_stream_removes_temp_when_closed_early(tmp_path):
    local = tmp_path / "x"
    local.write_bytes(b"a" * (f.CHUNK * 3))
    it = f.TempStream(local)
    assert next(it) == b"a" * f.CHUNK
    # a client that disconnects closes the iterator
    it.close()
    assert not local.exists()


def test_stream_removes_temp_when_never_started(tmp_path):
    local = tmp_path / "x"
    local.write_bytes(b"a")
    it = f.TempStream(local)
    del it
    assert not local.exists()


def test_stream_reads_whole_file(tmp_path):
    local = tmp_path / "x"
    local.write_bytes(b"a" * (f.CHUNK + 1))
    assert b"".join(f.TempStream(local)) == b"a" * (f.CHUNK + 1)
    assert not local.exists()


def test_content_disposition_rfc5987(make_client):
    name = "ä ö;\"x' %.txt"
    path = f"/sdcard/{name}"
    client, _, dev = setup(make_client, {**real(path), **stat(path, 1)}, {path: b"z"})
    r = client.get(f"/devices/{dev}/files/download", params={"path": path})
    assert r.status_code == 200
    assert r.headers["content-disposition"] == f"attachment; filename*=UTF-8''{quote(name, safe='')}"
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''%C3%A4%20%C3%B6%3B%22x%27%20%25.txt"


def test_view_pull_error_offers_download(make_client):
    path = "/sdcard/broken.txt"
    client, _, dev = setup(make_client, {**real(path), **stat(path, 10)})
    r = client.get(f"/devices/{dev}/files/view", params={"path": path})
    assert r.status_code == 200 and "<pre" not in r.text and "Cannot read the file" in r.text
    assert f'href="/devices/{dev}/files/download?path=%2Fsdcard%2Fbroken.txt"' in r.text
    assert tmp_files(client) == []


def test_view_offline_banner(make_client):
    client, adb, dev = setup(make_client)
    adb.states = ["offline"]
    r = client.get(f"/devices/{dev}/files/view", params={"path": "/sdcard/a.txt"})
    assert r.status_code == 200 and "banner" in r.text and "offline" in r.text
