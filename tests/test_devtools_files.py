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
    """The `readlink -f` reply for `path`: its place under the real root unless `target` is given."""
    return {f"readlink -f {shlex.quote(path)}": (target or REAL + path[len(f.ROOT) :]) + "\n"}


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
        f"readlink -f {REAL}/media; test -d {REAL}/media && echo dir": f"{REAL}/Movies\ndir\n",
        f"readlink -f {REAL}/evil; test -d {REAL}/evil && echo dir": "/data\ndir\n",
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
    link_cmd = f"readlink -f {shlex.quote(link)}; test -d {shlex.quote(link)} && echo dir"
    client, adb, dev = setup(make_client, folder(path, ls))
    r = client.get(f"/devices/{dev}/files/live", params={"path": path})
    assert r.status_code == 200
    first, second, third = shells(adb)
    marks = [re.search(r"echo (@@SWORD\w+?@@)", c).group(1) for c in (first, second, third)]
    assert (
        first == f"echo {marks[0]}root@@; readlink -f /sdcard; echo {marks[0]}real@@; readlink -f {shlex.quote(path)}"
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
        f"readlink -f {REAL}/media; test -d {REAL}/media && echo dir": f"{REAL}/Movies\ndir\n",
        f"readlink -f {REAL}/evil; test -d {REAL}/evil && echo dir": "/data\ndir\n",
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
    # toybox `readlink -f` prints the path when only its last component is missing; `test -d` prints nothing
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
    adb.cmds["readlink -f /sdcard"] = "/\n"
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
        (folder("/sdcard/locked", "ls: denied\n"), "/sdcard/locked", 403, "cannot list /sdcard/locked: ls: denied"),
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
    client, _, dev = setup(make_client, folder("/sdcard", "ls: denied\n"))
    r = client.get(f"/devices/{dev}/files/live", headers=HX)
    assert r.status_code == 200 and f'href="/devices/{dev}/files?path=%2Fsdcard"' in r.text


def test_listing_offline_htmx_200(make_client):
    client, adb, dev = setup(make_client)
    adb.states = ["offline"]
    r = client.get(f"/devices/{dev}/files/live", headers=HX)
    assert r.status_code == 200 and "offline" in r.text
