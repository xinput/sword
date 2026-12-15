"""Download helper and conditional-request state for direct URL sources."""

import contextlib
import json
import os
import tempfile
import time
from pathlib import Path

import httpx

from .apk import extract_member
from .models import SourceError

# far above any TV app; stops a wrong URL or an endless response from filling the disk
MAX_DOWNLOAD = 2 * 2**30
# wall-clock limit of one download: the client timeout is per read, so a server trickling bytes never hits it
DOWNLOAD_DEADLINE = 15 * 60.0


def download(
    client: httpx.Client,
    url: str,
    dest: Path,
    extract: str | None,
    headers: dict[str, str] | None = None,
    abi: str | None = None,
):
    """GET `url` into `dest` (extracting a member for `abi` if `extract`). Returns response headers, or None on 304."""
    try:
        return _download(client, url, dest, extract, headers, abi)
    except OSError as e:
        # a full disk or a permission problem fails this step, not the whole run
        raise SourceError(f"download of {url} failed: {e}") from e


def _download(
    client: httpx.Client, url: str, dest: Path, extract: str | None, headers: dict[str, str] | None, abi: str | None
):
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".dl.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        try:
            with client.stream("GET", url, headers=headers or {}) as resp:
                if resp.status_code == 304:
                    return None
                if resp.status_code != 200:
                    raise SourceError(f"download of {url} failed: HTTP {resp.status_code}")
                deadline = time.monotonic() + DOWNLOAD_DEADLINE
                with os.fdopen(fd, "wb") as f:
                    fd = -1
                    size = 0
                    for chunk in resp.iter_bytes():
                        size += len(chunk)
                        if size > MAX_DOWNLOAD:
                            raise SourceError(f"download of {url} is larger than {MAX_DOWNLOAD // 2**20} MiB")
                        if time.monotonic() > deadline:
                            raise SourceError(
                                f"download of {url} took longer than {int(DOWNLOAD_DEADLINE // 60)} min; giving up"
                            )
                        f.write(chunk)
                resp_headers = resp.headers
        except httpx.HTTPError as e:
            raise SourceError(f"download of {url} failed: {e}") from e
        if extract:
            out = tmp.with_suffix(".out")
            try:
                extract_member(tmp, extract, out, abi)
                os.replace(out, dest)
            except SourceError as e:
                raise SourceError(f"{url}: {e}") from e
            finally:
                out.unlink(missing_ok=True)  # gone after the replace; left over only by a failure
        else:
            os.replace(tmp, dest)
        return resp_headers
    finally:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
