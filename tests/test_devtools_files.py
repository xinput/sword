import asyncio
import re
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest
from sqlalchemy import select
from starlette.requests import ClientDisconnect

from sword.adb import FakeAdb
from sword.db import LogRow
from sword.devtools import files as f
from sword.web.routes_devtools import TempFileResponse

FIX = Path(__file__).parent / "fixtures" / "devtools"
REAL = "/storage/emulated/0"
HOSTILE = "/sdcard/x; rm -rf $(id) `id` 'q\" ä"


def real(path: str, target: str | None = None) -> dict[str, str]:
    """The `realpath` reply for `path`: its place under the real root unless `target` is given."""
    return {f"realpath {shlex.quote(path)} 2>/dev/null": (target or REAL + path[len(f.ROOT) :]) + "\n"}


def rp(path: str) -> str:
    """Where `path` really is: /sdcard is a link to the real root on Android."""
    return REAL + path[len(f.ROOT) :]


def stat(path: str, size: int, kind: str = "regular file") -> dict[str, str]:
    """The stat reply, keyed on the real path: it is stat'ed (and pulled) after the root check."""
    return {f"stat -c '%s %F' {shlex.quote(rp(path))}": f"{size} {kind}\n"}


DOT = "drwxrwx--x 2 root sdcard_rw 4096 2026-10-20 12:34:56.000000000 +0200 .\n"


def folder(path: str, ls: str = DOT) -> dict[str, str]:
    """Replies for listing `path`: resolved under the root, a folder, `ls` output."""
    q = shlex.quote(rp(path))
    return {
        **real(path),
        f"test -d {q} && echo dir": "dir\n",
        f"ls -la --full-time {shlex.quote(rp(path) + '/')} 2>&1": ls,
    }


class FilesAdb(FakeAdb):
    """Answers each section of a sectioned script from `cmds` (command -> output); pulls from `files`."""

    def __init__(self, cmds: dict[str, str] | None = None, files: dict[str, bytes] | None = None):
        super().__init__()
        self.cmds = {"realpath /sdcard 2>/dev/null": REAL + "\n", **(cmds or {})}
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

    def pull(self, serial, remote, local, timeout=None):
        self.calls.append(("pull", serial, remote, str(local)))
        self.transfer_timeouts.append(("pull", timeout))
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
    # the device holds files under their real paths
    sw.manager.adb = adb = FilesAdb(cmds, {rp(k): v for k, v in (files or {}).items()})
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


def test_parse_ls_skips_noise(caplog):
    with caplog.at_level("DEBUG", logger="sword.devtools.files"):
        assert f.parse_ls("total 0\nls: /sdcard/x: Permission denied\ngarbage\n") == []
    assert [r.levelname for r in caplog.records if "cannot parse any" in r.message] == ["WARNING"]
    caplog.clear()
    with caplog.at_level("DEBUG", logger="sword.devtools.files"):
        assert len(f.parse_ls((FIX / "ls_la.txt").read_text() + "garbage\n")) == 9
    assert not [r for r in caplog.records if r.levelno >= 30]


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
        **folder("/sdcard", (FIX / "ls_la.txt").read_text()),
        f"realpath {REAL}/media 2>/dev/null; test -d {REAL}/media && echo dir": f"{REAL}/Movies\ndir\n",
        f"realpath {REAL}/evil 2>/dev/null; test -d {REAL}/evil && echo dir": "/data\ndir\n",
    }
    client, adb, dev = setup(make_client, cmds)
    r = client.get(f"/devices/{dev}/files/live", params={"path": ""})
    assert r.status_code == 200
    assert f'href="/devices/{dev}/files?path=%2Fsdcard%2Fold+photos"' in r.text
    assert f'href="/devices/{dev}/files/view?path=%2Fsdcard%2Fa+b.mkv"' in r.text
    assert f'href="/devices/{dev}/files/download?path=%2Fsdcard%2Fa+b.mkv"' in r.text
    assert "notes -&gt; not a link.txt" in r.text
    # resolve, list, then one call for the two links
    assert len(shells(adb)) == 3
    assert all(c[0] != "pull" for c in adb.calls)


def test_listing_quotes_path(make_client):
    path = HOSTILE
    name = "y$(id); `x` 'z'"
    link = f"{rp(path)}/{name}"
    ls = DOT + f"lrwxrwxrwx 1 root sdcard_rw 5 2026-10-17 07:00:00.000000000 +0200 {name} -> /data\n"
    link_cmd = f"realpath {shlex.quote(link)} 2>/dev/null; test -d {shlex.quote(link)} && echo dir"
    client, adb, dev = setup(make_client, folder(path, ls))
    r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert r.status_code == 200
    first, second, third = shells(adb)
    marks = [re.search(r"echo (@@SWORD\w+?@@)", c).group(1) for c in (first, second, third)]
    assert (
        first
        == f"echo {marks[0]}root@@; realpath /sdcard 2>/dev/null; echo {marks[0]}real@@; realpath {shlex.quote(path)} 2>/dev/null"
    )
    # the listing works on the real path the root check accepted
    q = shlex.quote(rp(path))
    assert second == (
        f"echo {marks[1]}isdir@@; test -d {q} && echo dir; "
        f"echo {marks[1]}ls@@; ls -la --full-time {shlex.quote(rp(path) + '/')} 2>&1"
    )
    assert third == f"echo {marks[2]}l0@@; {link_cmd}"
    # a shell splits each hostile name back into exactly one word
    assert path in words(first)
    assert rp(path) in words(second) and rp(path) + "/" in words(second)
    assert words(third).count(link) == 2
    assert "y$(id); `x` &#39;z&#39;" in r.text


def test_link_outside_root_not_navigable(make_client):
    cmds = {
        **folder("/sdcard", (FIX / "ls_la.txt").read_text()),
        f"realpath {REAL}/media 2>/dev/null; test -d {REAL}/media && echo dir": f"{REAL}/Movies\ndir\n",
        f"realpath {REAL}/evil 2>/dev/null; test -d {REAL}/evil && echo dir": "/data\ndir\n",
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
    client, _, dev = setup(make_client, folder(path))
    r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert f'href="/devices/{dev}/files?path=%2Fsdcard"' in r.text
    assert f'href="/devices/{dev}/files?path=%2Fsdcard%2FMovies"' in r.text
    assert "a&amp;b" in r.text


def test_listing_missing_path(make_client):
    client, _, dev = setup(make_client)
    r = client.get(f"/devices/{dev}/files/live", params={"path": "/sdcard/gone"})
    assert r.status_code == 404


def test_listing_missing_last_component_is_not_empty_folder(make_client):
    # a resolver may print the path even when its last component is missing; `test -d` prints nothing
    path = "/sdcard/gone"
    client, _, dev = setup(make_client, real(path))
    r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert r.status_code == 404 and "no such folder" in r.text
    assert "Empty folder" not in r.text


def test_listing_file_is_not_a_folder(make_client):
    path = "/sdcard/a.txt"
    ls = f"ls -la --full-time {rp(path)}/ 2>&1"
    client, _, dev = setup(make_client, {**real(path), ls: f"ls: {rp(path)}/: Not a directory\n"})
    r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert r.status_code == 404 and "no such folder" in r.text


def test_listing_permission_denied(make_client):
    path = "/sdcard/Android/data"
    client, _, dev = setup(make_client, folder(path, f"ls: {rp(path)}/: Permission denied\n"))
    r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert r.status_code == 403 and "Permission denied" in r.text
    assert "Empty folder" not in r.text


def test_listing_empty_folder(make_client):
    client, _, dev = setup(make_client, folder("/sdcard/empty"))
    r = client.get(f"/devices/{dev}/files/live", params={"path": "/sdcard/empty"})
    assert r.status_code == 200 and "Empty folder." in r.text


def test_real_root_must_be_storage(make_client):
    # a device answer like "/" for the real root must not let every path pass
    client, adb, dev = setup(make_client, real("/sdcard/evil", "/data"))
    adb.cmds["realpath /sdcard 2>/dev/null"] = "/\n"
    assert client.get(f"/devices/{dev}/files/live", params={"path": "/sdcard/evil"}).status_code == 400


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
    assert [c[2] for c in pulls(adb)] == [rp(text), rp(binary)]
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
    assert pull[2] == rp(path)
    local = Path(pull[3])
    # a random name under <data>/tmp, never derived from the remote one
    assert local.parent == client.app.state.sword.settings.data_dir / "tmp"
    assert "mkv" not in local.name and "a b" not in local.name
    assert tmp_files(client) == []


@pytest.mark.parametrize(("size", "timeout"), [(10, 60), (300_000_000, 300), (f.DOWNLOAD_LIMIT, 2147.483648)])
def test_download_pull_timeout_scales_with_size(make_client, size, timeout):
    path = "/sdcard/big.mkv"
    client, adb, dev = setup(make_client, {**real(path), **stat(path, size)}, {path: b"x"})
    assert client.get(f"/devices/{dev}/files/download", params={"path": path}).status_code == 200
    assert adb.transfer_timeouts == [("pull", timeout)]


def test_transfer_timeout_bounds():
    assert f.transfer_timeout(0) == 60
    assert f.transfer_timeout(5_000_000_000) == 3600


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


def test_temp_file_response_closes_on_client_disconnect(tmp_path):
    local = tmp_path / "pull-x"
    local.write_bytes(b"a" * (f.CHUNK * 3))
    stream = f.TempStream(local)
    closed = []
    real_close = stream.close
    stream.close = lambda: (closed.append(True), real_close())
    resp = TempFileResponse(stream, media_type="application/octet-stream")
    sent = []

    async def receive():
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message["type"])
        if message.get("body"):
            raise OSError("client gone")

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "method": "GET", "headers": []}
    # Starlette turns the failed send into ClientDisconnect
    with pytest.raises(ClientDisconnect):
        asyncio.run(resp(scope, receive, send))
    assert closed and not local.exists()
    assert sent[:2] == ["http.response.start", "http.response.body"]


def test_startup_sweeps_temp_files(tmp_settings, make_client):
    tmp = tmp_settings.tmp_dir
    tmp.mkdir(parents=True)
    for n in ("pull-abc", "push-def", "keep.txt"):
        (tmp / n).write_bytes(b"x")
    make_client()
    assert sorted(p.name for p in tmp.iterdir()) == ["keep.txt"]


HX = {"HX-Request": "true"}


@pytest.mark.parametrize(
    ("cmds", "path", "status", "message"),
    [
        ({}, "/sdcard/Movies/gone", 404, "no such folder: /sdcard/Movies/gone"),
        (real("/sdcard/a.txt"), "/sdcard/a.txt", 404, "no such folder: /sdcard/a.txt"),
        (
            folder("/sdcard/locked", "ls: /x: Permission denied\n"),
            "/sdcard/locked",
            403,
            "cannot list /sdcard/locked: ls: /x: Permission denied",
        ),
        (
            folder("/sdcard/odd", "ls: odd\n"),
            "/sdcard/odd",
            502,
            "cannot list /sdcard/odd: unrecognized listing format",
        ),
        (real("/sdcard/evil", "/data"), "/sdcard/evil", 400, "/sdcard/evil leads outside /sdcard"),
    ],
)
def test_listing_error_htmx_200_with_message(make_client, cmds, path, status, message):
    client, _, dev = setup(make_client, cmds)
    r = client.get(f"/devices/{dev}/files/live", params={"path": path}, headers=HX)
    assert r.status_code == 200
    assert message in r.text and "Empty folder" not in r.text
    parent = quote(path.rsplit("/", 1)[0], safe="")
    assert f'href="/devices/{dev}/files?path={parent}"' in r.text
    # without htmx the status stays
    assert client.get(f"/devices/{dev}/files/live", params={"path": path}).status_code == status


def test_listing_error_at_root_links_root(make_client):
    client, _, dev = setup(make_client, folder("/sdcard", "ls: Permission denied\n"))
    r = client.get(f"/devices/{dev}/files/live", headers=HX)
    assert r.status_code == 200 and f'href="/devices/{dev}/files?path=%2Fsdcard"' in r.text


def test_listing_offline_htmx_200(make_client):
    client, adb, dev = setup(make_client)
    adb.states = ["offline"]
    r = client.get(f"/devices/{dev}/files/live", headers=HX)
    assert r.status_code == 200 and "offline" in r.text


# -- listing errors and real root (carried from the listing review) ----------------


def test_listing_permission_denied_logs_warning(make_client, caplog):
    path = "/sdcard/Android/data"
    client, _, dev = setup(make_client, folder(path, f"ls: {rp(path)}/: Permission denied\n"))
    with caplog.at_level("WARNING", logger="sword.devtools.files"):
        r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert r.status_code == 403 and "Permission denied" in r.text
    assert [r.levelname for r in caplog.records if "cannot list" in r.message] == ["WARNING"]


def test_listing_unrecognized_format_is_not_permission(make_client, caplog):
    path = "/sdcard/odd"
    client, _, dev = setup(make_client, folder(path, "d????????? odd listing\n"))
    with caplog.at_level("WARNING", logger="sword.devtools.files"):
        r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert r.status_code == 502
    assert "unrecognized listing format" in r.text and "ermission" not in r.text
    assert [r.levelname for r in caplog.records if "unrecognized listing format" in r.message] == ["WARNING"]


@pytest.mark.parametrize("root", ["/storage/emulated", "/storage", "/storage/emulated/0/x", "/storage/self"])
def test_real_root_must_be_a_user_storage(make_client, root):
    # a resolved path under a too-wide "root" must not pass
    client, adb, dev = setup(make_client, real("/sdcard/evil", f"{root}/evil"))
    adb.cmds["realpath /sdcard 2>/dev/null"] = root + "\n"
    assert client.get(f"/devices/{dev}/files/live", params={"path": "/sdcard/evil"}).status_code == 400


@pytest.mark.parametrize("root", ["/storage/emulated/0", "/storage/emulated/10", "/storage/self/primary"])
def test_real_root_accepted(make_client, root):
    path = "/sdcard/x"
    q = shlex.quote(f"{root}/x")
    cmds = {
        **real(path, f"{root}/x"),
        f"test -d {q} && echo dir": "dir\n",
        f"ls -la --full-time {shlex.quote(root + '/x/')} 2>&1": DOT,
    }
    client, adb, dev = setup(make_client, cmds)
    adb.cmds["realpath /sdcard 2>/dev/null"] = root + "\n"
    assert client.get(f"/devices/{dev}/files/live", params={"path": path}).status_code == 200


# -- writes ----------------------------------------------------------------------


def lsd(path: str, kind: str = "-") -> dict[str, str]:
    """The `ls -ld` reply for an existing `path` of the given type character."""
    return {f"ls -ld {shlex.quote(path)} 2>/dev/null": f"{kind}rw-rw---- 1 root sdcard_rw 5 2026-10-20 12:34 {path}\n"}


def isdir(path: str) -> dict[str, str]:
    return {f"test -d {shlex.quote(path)} && echo dir": "dir\n"}


def expect(script: str, sections: list[tuple[str, str]]) -> None:
    """`script` is exactly these sections in one sectioned call."""
    mark = re.search(r"echo (@@SWORD\w+?@@)", script).group(1)
    assert script == "; ".join(f"echo {mark}{name}@@; {cmd}" for name, cmd in sections)


def kinds(adb) -> list[str]:
    return [c[0] for c in adb.calls]


def location(r) -> str:
    return r.headers["location"]


def folder_url(dev: str, path: str) -> str:
    return f"/devices/{dev}/files?path={quote(path, safe='')}"


class WriteAdb(FilesAdb):
    """Records what each push carried, read from the temp file while it still exists."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.pushed: list[bytes] = []
        self.push_ok = True

    def push(self, serial, local, remote, timeout=None):
        self.calls.append(("push", serial, Path(local), remote))
        self.transfer_timeouts.append(("push", timeout))
        self.pushed.append(Path(local).read_bytes())
        return self._ok() if self.push_ok else self._failed()


def wsetup(make_client, cmds=None):
    client = make_client()
    sw = client.app.state.sword
    sw.manager.adb = adb = WriteAdb(cmds)
    return client, adb, sw.config.devices[0].name


def audits(client) -> list[str]:
    with client.app.state.sword.sessions() as s:
        msgs = s.scalars(select(LogRow.message).order_by(LogRow.id)).all()
    return [m for m in msgs if m.startswith("audit ")]


def flash(r) -> str:
    from urllib.parse import unquote

    # the cookie jar keeps the quotes a cookie value with spaces gets; the app's cookie parser drops them
    return unquote(r.cookies.get("flash", "").strip('"'))


ROOTQ = ("root", "realpath /sdcard 2>/dev/null")


def upload_sections(folder: str, name: str) -> list[tuple[str, str]]:
    q = shlex.quote(folder)
    return [
        ROOTQ,
        ("folder", f"realpath {q} 2>/dev/null"),
        ("isdir", f"test -d {q} && echo dir"),
        ("dest", f"ls -ld {shlex.quote(folder + '/' + name)} 2>/dev/null"),
    ]


def test_upload_push_and_temp_removed(make_client):
    folder_, name = "/sdcard/Movies", "a b; $(id) `x` ä.mkv"
    data = bytes(range(256)) * 1000
    client, adb, dev = wsetup(make_client, {**real(folder_), **isdir(folder_)})
    r = client.post(f"/devices/{dev}/files/upload", data={"path": folder_}, files={"file": (name, data)})
    assert r.status_code == 303, r.text
    assert location(r) == folder_url(dev, folder_)
    assert flash(r) == f"upload {folder_}/{name}: ok"
    assert kinds(adb) == ["connect", "get_state", "shell", "push"]
    (script,) = shells(adb)
    expect(script, upload_sections(folder_, name))
    assert f"{folder_}/{name}" in words(script)
    push = adb.calls[-1]
    local = push[2]
    # pushed to the real path the root check accepted, from a random temp name
    assert push[3] == f"{rp(folder_)}/{name}"
    assert local.parent == client.app.state.sword.settings.tmp_dir and local.name.startswith("push-")
    assert "mkv" not in local.name
    assert adb.pushed == [data]
    assert adb.transfer_timeouts == [("push", f.transfer_timeout(len(data)))]
    assert tmp_files(client) == []


def test_upload_uses_client_basename_only(make_client):
    folder_ = "/sdcard"
    client, adb, dev = wsetup(make_client, {**real(folder_), **isdir(folder_)})
    for sent in ("C:\\Users\\me\\b.txt", "../../x/b.txt"):
        r = client.post(f"/devices/{dev}/files/upload", data={"path": folder_}, files={"file": (sent, b"z")})
        assert r.status_code == 303
    assert [c[3] for c in adb.calls if c[0] == "push"] == [f"{REAL}/b.txt"] * 2


def test_upload_409_existing_without_overwrite(make_client):
    folder_, name = "/sdcard", "a.txt"
    dest = f"{folder_}/{name}"
    client, adb, dev = wsetup(make_client, {**real(folder_), **isdir(folder_), **lsd(dest)})
    r = client.post(f"/devices/{dev}/files/upload", data={"path": folder_}, files={"file": (name, b"x")})
    assert r.status_code == 409 and dest in r.json()["detail"]
    assert "push" not in kinds(adb)
    assert tmp_files(client) == [] and audits(client) == []
    # overwrite replaces a regular file
    r = client.post(
        f"/devices/{dev}/files/upload", data={"path": folder_, "overwrite": "on"}, files={"file": (name, b"x")}
    )
    assert r.status_code == 303 and adb.calls[-1][3] == f"{REAL}/{name}"
    assert tmp_files(client) == []


@pytest.mark.parametrize("kind", ["d", "l"])
def test_upload_never_overwrites_folder_or_link(make_client, kind):
    # a push onto a link would write through it, wherever it points
    folder_, name = "/sdcard", "a"
    client, adb, dev = wsetup(make_client, {**real(folder_), **isdir(folder_), **lsd(f"{folder_}/{name}", kind)})
    r = client.post(
        f"/devices/{dev}/files/upload", data={"path": folder_, "overwrite": "on"}, files={"file": (name, b"x")}
    )
    assert r.status_code == 409
    assert "push" not in kinds(adb) and tmp_files(client) == []


def test_upload_413_streaming_limit(make_client, monkeypatch):
    monkeypatch.setattr(f, "UPLOAD_LIMIT", 10)
    folder_ = "/sdcard"
    client, adb, dev = wsetup(make_client, {**real(folder_), **isdir(folder_)})
    r = client.post(f"/devices/{dev}/files/upload", data={"path": folder_}, files={"file": ("a", b"x" * 11)})
    assert r.status_code == 413
    assert adb.calls == [] and tmp_files(client) == [] and audits(client) == []
    r = client.post(f"/devices/{dev}/files/upload", data={"path": folder_}, files={"file": ("a", b"x" * 10)})
    assert r.status_code == 303 and adb.pushed == [b"x" * 10]
    assert tmp_files(client) == []


def test_upload_hostile_name_refused(make_client):
    client, adb, dev = wsetup(make_client)
    # (a line break in a file name arrives percent-encoded from browsers and httpx alike)
    for name in ("..", ".", "", "x" * 256, "dir/"):
        r = client.post(f"/devices/{dev}/files/upload", data={"path": "/sdcard"}, files={"file": (name, b"x")})
        assert r.status_code == 400, name
    for path in ("/data", "/sdcard/../data", "a\x00b"):
        r = client.post(f"/devices/{dev}/files/upload", data={"path": path}, files={"file": ("ok", b"x")})
        assert r.status_code == 400, path
    r = client.post(f"/devices/{dev}/files/upload", data={"path": "/sdcard"})
    assert r.status_code == 400
    assert adb.calls == [] and tmp_files(client) == []


def test_upload_folder_outside_root_or_missing(make_client):
    cmds = {**real("/sdcard/evil", "/data"), **isdir("/sdcard/evil"), **real("/sdcard/a.txt")}
    client, adb, dev = wsetup(make_client, cmds)
    r = client.post(f"/devices/{dev}/files/upload", data={"path": "/sdcard/evil"}, files={"file": ("a", b"x")})
    assert r.status_code == 400
    r = client.post(f"/devices/{dev}/files/upload", data={"path": "/sdcard/a.txt"}, files={"file": ("a", b"x")})
    assert r.status_code == 404
    assert "push" not in kinds(adb) and tmp_files(client) == []


def test_upload_push_failure_flashes_and_removes_temp(make_client):
    client, adb, dev = wsetup(make_client, {**real("/sdcard"), **isdir("/sdcard")})
    adb.push_ok = False
    r = client.post(f"/devices/{dev}/files/upload", data={"path": "/sdcard"}, files={"file": ("a", b"x")})
    assert r.status_code == 303 and flash(r) == "upload failed: failed"
    assert audits(client) == ["audit upload /sdcard/a: failed"]
    assert tmp_files(client) == []


BOUNDARY = "sWoRdB0undary"
UPLOAD_CT = f"multipart/form-data; boundary={BOUNDARY}"


def upload_body(name: str, data: bytes, path: str = "/sdcard") -> bytes:
    """A complete multipart body with a `path` field and one `file` part."""
    b = BOUNDARY.encode()
    return (
        b"--" + b + b'\r\nContent-Disposition: form-data; name="path"\r\n\r\n' + path.encode() + b"\r\n"
        b"--" + b + b'\r\nContent-Disposition: form-data; name="file"; filename="' + name.encode() + b'"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n" + data + b"\r\n--" + b + b"--\r\n"
    )


def lock_free(client, dev) -> bool:
    with client.app.state.sword.manager.device_lock(dev) as held:
        return held


def test_upload_complete_handmade_body_pushes(make_client):
    client, adb, dev = wsetup(make_client, {**real("/sdcard"), **isdir("/sdcard")})
    body = upload_body("a.bin", b"x" * 1000)
    r = client.post(f"/devices/{dev}/files/upload", content=body, headers={"content-type": UPLOAD_CT})
    assert r.status_code == 303 and adb.pushed == [b"x" * 1000]


@pytest.mark.parametrize(
    "cut",
    [
        # inside the file data, inside the closing delimiter, right before the final `--`
        lambda body: body[: body.index(b"x" * 1000) + 500],
        lambda body: body[: -len(BOUNDARY) // 2],
        lambda body: body[:-4],
    ],
)
def test_upload_truncated_body_refused(make_client, cut):
    # a body cut off (client or proxy gone) must never be pushed: with "Replace" it would overwrite a good file
    client, adb, dev = wsetup(make_client, {**real("/sdcard"), **isdir("/sdcard"), **lsd("/sdcard/a.bin")})
    body = cut(upload_body("a.bin", b"x" * 1000))
    r = client.post(f"/devices/{dev}/files/upload", content=body, headers={"content-type": UPLOAD_CT})
    assert r.status_code == 400 and "incomplete" in r.json()["detail"]
    assert adb.calls == [] and tmp_files(client) == [] and audits(client) == []


def asgi_upload(client, dev, chunks: list[bytes]) -> list[dict]:
    """POST an upload straight to the app: the body arrives in `chunks`, then the client disconnects."""
    messages = [{"type": "http.request", "body": c, "more_body": True} for c in chunks]
    messages.append({"type": "http.disconnect"})
    sent: list[dict] = []

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"/devices/{dev}/files/upload",
        "raw_path": f"/devices/{dev}/files/upload".encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", UPLOAD_CT.encode()),
            (b"cookie", f"sword_session={client.cookies['sword_session']}".encode()),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
        "state": {},
    }
    asyncio.run(client.app(scope, receive, send))
    return sent


def test_upload_client_disconnect_removes_temp_and_frees_lock(make_client):
    client, adb, dev = wsetup(make_client, {**real("/sdcard"), **isdir("/sdcard")})
    body = upload_body("a.bin", b"x" * (f.CHUNK * 4))
    # one chunk arrives, then the client is gone: no traceback, an empty answer nobody reads
    sent = asgi_upload(client, dev, [body[: f.CHUNK]])
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert all(not m.get("body") for m in sent[1:])
    assert adb.calls == [] and tmp_files(client) == [] and audits(client) == []
    assert lock_free(client, dev)


@pytest.mark.parametrize("method", ["push", "shell"])
def test_upload_adb_exception_removes_temp_and_frees_lock(make_client, method):
    client, adb, dev = wsetup(make_client, {**real("/sdcard"), **isdir("/sdcard")})

    def boom(*a, **kw):
        raise RuntimeError("adb crashed")

    setattr(adb, method, boom)
    with pytest.raises(RuntimeError, match="adb crashed"):
        client.post(f"/devices/{dev}/files/upload", data={"path": "/sdcard"}, files={"file": ("a", b"x")})
    assert tmp_files(client) == []
    assert lock_free(client, dev)


def delete_sections(path: str) -> list[tuple[str, str]]:
    return [
        ROOTQ,
        ("parent", f"realpath {shlex.quote(path.rsplit('/', 1)[0])} 2>/dev/null"),
        ("kind", f"ls -ld {shlex.quote(path)} 2>/dev/null"),
    ]


@pytest.mark.parametrize(("kind", "flags"), [("-", "-f"), ("l", "-f"), ("d", "-rf")])
def test_delete_file_and_folder_commands(make_client, kind, flags):
    path = HOSTILE
    parent = path.rsplit("/", 1)[0]
    # a link resolves elsewhere: the link itself goes, never its target
    cmds = {**real(parent), **real(path, f"{REAL}/elsewhere"), **lsd(path, kind)}
    client, adb, dev = wsetup(make_client, cmds)
    r = client.post(f"/devices/{dev}/files/delete", data={"path": path})
    assert r.status_code == 303
    assert location(r) == folder_url(dev, parent)
    assert kinds(adb) == ["connect", "get_state", "shell", "shell"]
    first, second = shells(adb)
    expect(first, delete_sections(path))
    assert path in words(first)
    assert second == f"rm {flags} -- {shlex.quote(rp(path))}"
    assert words(second) == ["rm", flags, "--", rp(path)]
    assert audits(client) == [f"audit delete {path}: ok"]


def test_delete_missing_404(make_client):
    client, adb, dev = wsetup(make_client, real("/sdcard"))
    assert client.post(f"/devices/{dev}/files/delete", data={"path": "/sdcard/gone"}).status_code == 404
    assert len(shells(adb)) == 1 and audits(client) == []


def test_delete_root_refused(make_client):
    client, adb, dev = wsetup(make_client)
    for path in ("/sdcard", "", "/sdcard/", "/sdcard/x/..", "/sdcard/."):
        assert client.post(f"/devices/{dev}/files/delete", data={"path": path}).status_code == 400, path
    assert adb.calls == []


def test_delete_resolved_root_refused(make_client):
    # /sdcard/up -> /storage/emulated: /sdcard/up/0 is the real root itself
    path = "/sdcard/up/0"
    client, adb, dev = wsetup(make_client, {**real("/sdcard/up", "/storage/emulated"), **lsd(path, "d")})
    assert client.post(f"/devices/{dev}/files/delete", data={"path": path}).status_code == 400
    assert len(shells(adb)) == 1 and audits(client) == []


def test_delete_outside_root_refused(make_client):
    client, adb, dev = wsetup(make_client, {**real("/sdcard/evil", "/data"), **lsd("/sdcard/evil/x")})
    for path in ("/data/x", "../data", "/sdcard/../data", "a\nb"):
        assert client.post(f"/devices/{dev}/files/delete", data={"path": path}).status_code == 400
    assert adb.calls == []
    assert client.post(f"/devices/{dev}/files/delete", data={"path": "/sdcard/evil/x"}).status_code == 400
    assert not [c for c in shells(adb) if c.startswith("rm")]
    assert audits(client) == []


def test_rename_and_move_quote_args(make_client):
    src, new = HOSTILE, "n$(id) 'x' ä"
    parent = src.rsplit("/", 1)[0]
    dst = f"{parent}/{new}"
    client, adb, dev = wsetup(make_client, {**real(parent), **lsd(src)})
    r = client.post(f"/devices/{dev}/files/rename", data={"path": src, "new_name": new})
    assert r.status_code == 303 and location(r) == folder_url(dev, parent)
    first, second = shells(adb)
    expect(
        first,
        [
            ROOTQ,
            ("parent", f"realpath {shlex.quote(parent)} 2>/dev/null"),
            ("kind", f"ls -ld {shlex.quote(src)} 2>/dev/null"),
            ("dest", f"ls -ld {shlex.quote(dst)} 2>/dev/null"),
        ],
    )
    assert words(second) == ["mv", "-n", "--", rp(src), rp(dst)]
    assert second == f"mv -n -- {shlex.quote(rp(src))} {shlex.quote(rp(dst))}"

    target = "/sdcard/to `x`"
    cmds = {**real(parent), **real(target), **isdir(target), **lsd(src, "d")}
    client, adb, dev = wsetup(make_client, cmds)
    r = client.post(f"/devices/{dev}/files/move", data={"path": src, "target": target})
    assert r.status_code == 303 and location(r) == folder_url(dev, parent)
    name = src.rsplit("/", 1)[1]
    first, second = shells(adb)
    expect(
        first,
        [
            ROOTQ,
            ("parent", f"realpath {shlex.quote(parent)} 2>/dev/null"),
            ("target", f"realpath {shlex.quote(target)} 2>/dev/null"),
            ("kind", f"ls -ld {shlex.quote(src)} 2>/dev/null"),
            ("isdir", f"test -d {shlex.quote(target)} && echo dir"),
            ("dest", f"ls -ld {shlex.quote(target + '/' + name)} 2>/dev/null"),
        ],
    )
    assert words(second) == ["mv", "-n", "--", rp(src), f"{rp(target)}/{name}"]
    assert audits(client)[-1] == f"audit move {src} -> {target}/{name}: ok"


def test_rename_refuses_bad_names_and_missing_source(make_client):
    client, adb, dev = wsetup(make_client, real("/sdcard"))
    for new in ("", ".", "..", "a/b", "a\x00", "x" * 256):
        r = client.post(f"/devices/{dev}/files/rename", data={"path": "/sdcard/a", "new_name": new})
        assert r.status_code == 400, new
    assert client.post(f"/devices/{dev}/files/rename", data={"path": "/sdcard", "new_name": "b"}).status_code == 400
    assert adb.calls == []
    r = client.post(f"/devices/{dev}/files/rename", data={"path": "/sdcard/gone", "new_name": "b"})
    assert r.status_code == 404
    assert not [c for c in shells(adb) if c.startswith("mv")]


def test_rename_target_exists_409(make_client):
    client, adb, dev = wsetup(make_client, {**real("/sdcard"), **lsd("/sdcard/a"), **lsd("/sdcard/b")})
    r = client.post(f"/devices/{dev}/files/rename", data={"path": "/sdcard/a", "new_name": "b"})
    assert r.status_code == 409 and "/sdcard/b" in r.json()["detail"]
    assert len(shells(adb)) == 1 and audits(client) == []


@pytest.mark.parametrize("target", ["/sdcard/a", "/sdcard/a/b", "/sdcard/a/b/c"])
def test_move_into_itself_refused(make_client, target):
    cmds = {**real("/sdcard"), **real(target), **isdir(target), **lsd("/sdcard/a", "d")}
    client, adb, dev = wsetup(make_client, cmds)
    r = client.post(f"/devices/{dev}/files/move", data={"path": "/sdcard/a", "target": target})
    assert r.status_code == 400
    assert len(shells(adb)) == 1 and audits(client) == []


def test_move_into_itself_compares_resolved_paths(make_client):
    # /sdcard/link -> /sdcard/a/b: moving a into the link is moving it into itself
    target = "/sdcard/link"
    cmds = {**real("/sdcard"), **real(target, f"{REAL}/a/b"), **isdir(target), **lsd("/sdcard/a", "d")}
    client, adb, dev = wsetup(make_client, cmds)
    assert client.post(f"/devices/{dev}/files/move", data={"path": "/sdcard/a", "target": target}).status_code == 400
    # a sibling sharing the prefix is not inside it
    cmds = {**real("/sdcard"), **real("/sdcard/ab"), **isdir("/sdcard/ab"), **lsd("/sdcard/a", "d")}
    client, adb, dev = wsetup(make_client, cmds)
    r = client.post(f"/devices/{dev}/files/move", data={"path": "/sdcard/a", "target": "/sdcard/ab"})
    assert r.status_code == 303
    assert words(shells(adb)[1]) == ["mv", "-n", "--", f"{REAL}/a", f"{REAL}/ab/a"]


def test_move_target_exists_409(make_client):
    cmds = {**real("/sdcard"), **real("/sdcard/t"), **isdir("/sdcard/t"), **lsd("/sdcard/a"), **lsd("/sdcard/t/a")}
    client, adb, dev = wsetup(make_client, cmds)
    r = client.post(f"/devices/{dev}/files/move", data={"path": "/sdcard/a", "target": "/sdcard/t"})
    assert r.status_code == 409 and "/sdcard/t/a" in r.json()["detail"]
    assert len(shells(adb)) == 1 and audits(client) == []


def test_move_target_must_be_folder_under_root(make_client):
    cmds = {
        **real("/sdcard"),
        **lsd("/sdcard/a"),
        **real("/sdcard/evil", "/data"),
        **isdir("/sdcard/evil"),
        **real("/sdcard/f.txt"),
    }
    client, adb, dev = wsetup(make_client, cmds)
    for target in ("/data", "../x", "a\rb"):
        r = client.post(f"/devices/{dev}/files/move", data={"path": "/sdcard/a", "target": target})
        assert r.status_code == 400
    assert adb.calls == []
    assert (
        client.post(f"/devices/{dev}/files/move", data={"path": "/sdcard/a", "target": "/sdcard/evil"}).status_code
        == 400
    )
    r = client.post(f"/devices/{dev}/files/move", data={"path": "/sdcard/a", "target": "/sdcard/f.txt"})
    assert r.status_code == 404
    assert not [c for c in shells(adb) if c.startswith("mv")]


def test_mkdir_name_rules(make_client):
    folder_ = "/sdcard/Movies"
    client, adb, dev = wsetup(make_client, {**real(folder_), **isdir(folder_), **lsd(f"{folder_}/old", "d")})
    for name in ("", ".", "..", "a/b", "a\x00b", "a\nb", "x" * 256, "ä" * 128):
        assert client.post(f"/devices/{dev}/files/mkdir", data={"path": folder_, "name": name}).status_code == 400
    assert adb.calls == []
    name = "new $(id) 'q'"
    r = client.post(f"/devices/{dev}/files/mkdir", data={"path": folder_, "name": name})
    assert r.status_code == 303 and location(r) == folder_url(dev, folder_)
    first, second = shells(adb)
    expect(first, upload_sections(folder_, name))
    assert words(second) == ["mkdir", "--", f"{rp(folder_)}/{name}"]
    assert second == f"mkdir -- {shlex.quote(rp(folder_) + '/' + name)}"
    r = client.post(f"/devices/{dev}/files/mkdir", data={"path": folder_, "name": "old"})
    assert r.status_code == 409
    assert len([c for c in shells(adb) if c.startswith("mkdir")]) == 1
    assert audits(client) == [f"audit mkdir {folder_}/{name}: ok"]


WRITE_CMDS = {
    **real("/sdcard"),
    **isdir("/sdcard"),
    **lsd("/sdcard/a"),
    **real("/sdcard/t"),
    **isdir("/sdcard/t"),
}


def do_writes(client, dev) -> list:
    return [
        client.post(f"/devices/{dev}/files/upload", data={"path": "/sdcard"}, files={"file": ("u", b"x")}),
        client.post(f"/devices/{dev}/files/delete", data={"path": "/sdcard/a"}),
        client.post(f"/devices/{dev}/files/rename", data={"path": "/sdcard/a", "new_name": "b"}),
        client.post(f"/devices/{dev}/files/move", data={"path": "/sdcard/a", "target": "/sdcard/t"}),
        client.post(f"/devices/{dev}/files/mkdir", data={"path": "/sdcard", "name": "n"}),
    ]


def test_all_writes_409_when_run_active(make_client):
    client, adb, dev = wsetup(make_client, WRITE_CMDS)
    with client.app.state.sword.manager.device_lock(dev) as held:
        assert held
        for r in do_writes(client, dev):
            assert r.status_code == 409 and r.json()["detail"] == f"a run is active on {dev}"
    assert adb.calls == [] and audits(client) == [] and tmp_files(client) == []


def test_all_writes_audited(make_client):
    client, adb, dev = wsetup(make_client, WRITE_CMDS)
    assert [r.status_code for r in do_writes(client, dev)] == [303] * 5
    adb.fail_on.add(f"rm -f -- {REAL}/a")
    r = client.post(f"/devices/{dev}/files/delete", data={"path": "/sdcard/a"})
    assert r.status_code == 303 and flash(r) == "delete failed: failed"
    assert audits(client) == [
        "audit upload /sdcard/u: ok",
        "audit delete /sdcard/a: ok",
        "audit rename /sdcard/a -> /sdcard/b: ok",
        "audit move /sdcard/a -> /sdcard/t/a: ok",
        "audit mkdir /sdcard/n: ok",
        "audit delete /sdcard/a: failed",
    ]
    assert tmp_files(client) == []


def test_all_writes_503_offline(make_client):
    client, adb, dev = wsetup(make_client, WRITE_CMDS)
    adb.states = ["offline"]
    for r in do_writes(client, dev):
        assert r.status_code == 503 and "offline" in r.json()["detail"]
    assert kinds(adb) == ["connect", "get_state"] * 5
    assert audits(client) == [
        "audit upload /sdcard/u: offline",
        "audit delete /sdcard/a: offline",
        "audit rename /sdcard/a -> /sdcard/b: offline",
        "audit move /sdcard/a -> /sdcard/t/a: offline",
        "audit mkdir /sdcard/n: offline",
    ]
    assert tmp_files(client) == []


def test_writes_are_post_only(make_client):
    client, adb, dev = wsetup(make_client)
    for action in ("upload", "delete", "rename", "move", "mkdir"):
        assert client.get(f"/devices/{dev}/files/{action}", params={"path": "/sdcard/a"}).status_code == 405
    assert adb.calls == []


def test_listing_shows_write_forms(make_client):
    ls = DOT + (
        "drwxrwx--x 2 root sdcard_rw 4096 2026-10-20 12:34:56.000000000 +0200 Mo&vies\n"
        "-rw-rw---- 1 root sdcard_rw 5 2026-10-20 12:34:56.000000000 +0200 a<b>.txt\n"
    )
    client, _, dev = setup(make_client, folder("/sdcard/x", ls))
    r = client.get(f"/devices/{dev}/files/live", params={"path": "/sdcard/x"})
    assert r.status_code == 200
    base = f"/devices/{dev}/files"
    for action in ("upload", "delete", "rename", "move", "mkdir"):
        assert f'action="{base}/{action}"' in r.text
    assert 'enctype="multipart/form-data"' in r.text
    assert 'data-confirm="Delete /sdcard/x/a&lt;b&gt;.txt?"' in r.text
    assert 'data-confirm="Delete the folder /sdcard/x/Mo&amp;vies and everything in it?"' in r.text
    # the move dropdown offers the folders of this view
    assert '<option value="/sdcard/x/Mo&amp;vies">' in r.text
    assert "<script" not in r.text
    assert not re.search(r"<[^>]+\son\w+=", r.text)


def asgi_upload_drained(client, dev, chunks: list[bytes], content_type: str = UPLOAD_CT) -> tuple[list[dict], int]:
    """POST an upload straight to the app; the answer and how many body chunks were left unread when it started."""
    messages = [{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)]
    sent: list[dict] = []
    unread_at_start: list[int] = []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            unread_at_start.append(len(messages))
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"/devices/{dev}/files/upload",
        "raw_path": f"/devices/{dev}/files/upload".encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", content_type.encode()),
            (b"accept", b"text/html"),
            (b"cookie", f"sword_session={client.cookies['sword_session']}".encode()),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
        "state": {},
    }
    asyncio.run(client.app(scope, receive, send))
    return sent, unread_at_start[0]


def queue_run(client, dev) -> None:
    from sword.db import Run

    with client.app.state.sword.sessions() as s:
        s.add(Run(trigger="manual", kind="apply", device=dev, status="running"))
        s.commit()


def test_upload_refused_while_busy_reads_the_body_before_answering(make_client):
    # answering with the body unread makes the server reset the connection: the browser never sees the flash
    client, adb, dev = wsetup(make_client, {**real("/sdcard"), **isdir("/sdcard")})
    body = upload_body("a.bin", b"x" * (f.CHUNK * 4))
    chunks = [body[i : i + f.CHUNK] for i in range(0, len(body), f.CHUNK)]
    with client.app.state.sword.manager.device_lock(dev):
        sent, unread = asgi_upload_drained(client, dev, chunks)
    assert unread == 0
    assert sent[0]["status"] == 303  # the form error redirect back, with its flash
    assert adb.calls == [] and tmp_files(client) == []


def test_upload_refused_while_a_run_is_queued(make_client):
    client, adb, dev = wsetup(make_client, {**real("/sdcard"), **isdir("/sdcard")})
    queue_run(client, dev)
    r = client.post(f"/devices/{dev}/files/upload", data={"path": "/sdcard"}, files={"file": ("u", b"x")})
    assert r.status_code == 409 and r.json()["detail"] == f"a run is active on {dev}"
    assert adb.calls == [] and tmp_files(client) == []


def test_upload_malformed_body_is_read_before_answering(make_client):
    client, adb, dev = wsetup(make_client, {**real("/sdcard"), **isdir("/sdcard")})
    sent, unread = asgi_upload_drained(client, dev, [b"y" * f.CHUNK] * 3, content_type="text/plain")
    assert unread == 0 and sent[0]["status"] == 303
    assert adb.calls == [] and tmp_files(client) == []


def test_upload_drain_is_bounded(make_client, monkeypatch):
    import sword.web.routes_devtools as rd

    monkeypatch.setattr(rd, "UPLOAD_BODY_LIMIT", f.CHUNK)
    client, _adb, dev = wsetup(make_client, {**real("/sdcard"), **isdir("/sdcard")})
    with client.app.state.sword.manager.device_lock(dev):
        sent, unread = asgi_upload_drained(client, dev, [b"y" * f.CHUNK] * 5)
    assert unread == 3 and sent[0]["status"] == 303  # read just past the limit, then gave up
