"""APK helpers: manifest info and member extraction from archives."""

import logging
import tarfile
import zipfile
import zlib
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from pyaxmlparser import APK

from .models import SourceError

logging.getLogger("pyaxmlparser").setLevel(logging.ERROR)


@dataclass(frozen=True)
class ApkInfo:
    package: str
    version_name: str
    label: str = ""  # app name from the manifest, "" when missing or not resolvable


def apk_info(path: Path) -> ApkInfo:
    try:
        apk = APK(str(path))
        package, version = apk.package, apk.version_name
    except Exception as e:
        raise SourceError(f"cannot read APK manifest of {path.name}: {e}") from e
    if not package or not version:
        raise SourceError(f"APK {path.name} has no package or versionName in its manifest")
    return ApkInfo(package=package, version_name=version, label=_label(apk))


def _label(apk: APK) -> str:
    try:
        label = str(apk.application or "").strip()
    except Exception:  # noqa: BLE001 - a missing or broken resource table only costs the label
        return ""
    return "" if label.startswith("@") else label


def extract_member(archive: Path, pattern: str, dest: Path) -> None:
    """Copy the first file whose basename matches the fnmatch `pattern` out of a .tar.gz or .zip."""
    try:
        _extract_member(archive, pattern, dest)
    except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile, zlib.error) as e:
        # a truncated download or a full disk fails this step, not the whole run
        raise SourceError(f"cannot extract {pattern!r} from the downloaded archive: {e}") from e


MAX_MEMBER = 2 * 2**30  # an archive member larger than this is a zip bomb, not an APK


def _copy_capped(src: BinaryIO, out: BinaryIO) -> None:
    total = 0
    while chunk := src.read(1 << 20):
        total += len(chunk)
        if total > MAX_MEMBER:
            raise SourceError(f"the archive member is larger than {MAX_MEMBER // 2**20} MiB")
        out.write(chunk)


def _extract_member(archive: Path, pattern: str, dest: Path) -> None:
    if tarfile.is_tarfile(archive):
        with tarfile.open(archive) as tar:
            for member in tar:
                if member.isfile() and fnmatch(PurePosixPath(member.name).name, pattern):
                    src = tar.extractfile(member)
                    if src is not None:
                        with src, dest.open("wb") as out:
                            _copy_capped(src, out)
                        return
    elif zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                if not info.is_dir() and fnmatch(PurePosixPath(info.filename).name, pattern):
                    with z.open(info) as src, dest.open("wb") as out:
                        _copy_capped(src, out)
                    return
    else:
        raise SourceError(f"download is not a .tar.gz or .zip archive but extract {pattern!r} is set")
    raise SourceError(f"no file matching {pattern!r} in the downloaded archive")
