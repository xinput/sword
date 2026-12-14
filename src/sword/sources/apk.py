"""APK helpers: manifest info, signer, native ABIs and member extraction from archives."""

import hashlib
import logging
import re
import tarfile
import zipfile
import zlib
from dataclasses import dataclass
from fnmatch import translate
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from pyaxmlparser import APK

from .models import ABI_RES, SourceError, abi_regex

logging.getLogger("pyaxmlparser").setLevel(logging.ERROR)

# what reading a zip can raise besides BadZipFile: an unsupported compression method (NotImplementedError),
# an encrypted member (RuntimeError), a damaged stream (zlib.error, EOFError)
ZIP_ERRORS = (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError)


@dataclass(frozen=True)
class ApkInfo:
    package: str
    version_name: str
    label: str = ""  # app name from the manifest, "" when missing or not resolvable
    version_code: int | None = None
    # SHA-256 of the signing certificate(s) (v3/v2 block, else v1 META-INF), None for an unsigned APK
    signer: str | None = None


def apk_info(path: Path) -> ApkInfo:
    try:
        apk = APK(str(path))
        package, version = apk.package, apk.version_name
    except Exception as e:
        raise SourceError(f"cannot read APK manifest of {path.name}: {e}") from e
    if not package or not version:
        raise SourceError(f"APK {path.name} has no package or versionName in its manifest")
    return ApkInfo(
        package=package, version_name=version, label=_label(apk), version_code=_code(apk), signer=signer_digest(apk)
    )


def _label(apk: APK) -> str:
    try:
        label = str(apk.application or "").strip()
    except Exception:  # noqa: BLE001 - a missing or broken resource table only costs the label
        return ""
    return "" if label.startswith("@") else label


def _code(apk: APK) -> int | None:
    try:
        return int(str(apk.version_code).strip())
    except Exception:  # noqa: BLE001 - an unreadable versionCode only costs the versionCode comparison
        return None


def signer_digest(apk: APK) -> str | None:
    """SHA-256 (hex) of the signing certificates, sorted and comma-joined; None when unsigned or unreadable.

    The v3/v2 signing block is what Android verifies on current devices; v1 (META-INF) only when there is none.
    """
    certs: list[bytes] = []
    for read in (apk.get_certificates_der_v3, apk.get_certificates_der_v2):
        try:
            certs = list(read())
        except Exception:  # noqa: BLE001 - a missing or broken block: try the next scheme
            certs = []
        if certs:
            break
    if not certs:
        try:
            certs = [apk.get_certificate_der(name) for name in apk.get_signature_names()]
        except Exception:  # noqa: BLE001 - a broken v1 signature: unknown signer
            certs = []
    if not certs:
        return None
    return ",".join(sorted({hashlib.sha256(bytes(c)).hexdigest() for c in certs}))


def native_abis(path: Path) -> set[str]:
    """ABIs with native code in the APK (`lib/<abi>/`); empty for a universal (Java-only) APK."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    except (OSError, *ZIP_ERRORS) as e:
        raise SourceError(f"cannot read {path.name}: {e}") from e
    return {p[1] for n in names if len(p := n.split("/")) > 2 and p[0] == "lib" and p[1]}


def extract_member(archive: Path, pattern: str, dest: Path, abi: str | None = None) -> None:
    """Copy the file whose basename matches the fnmatch `pattern` out of a .tar.gz or .zip.

    `{abi}` in the pattern stands for the device ABI (and matches no other ABI). Among several matches a file
    named for `abi` wins, then one named for no ABI, then the first. macOS metadata (`__MACOSX/`, `._*`) never
    matches, and split APK bundles (.apks/.xapk) are refused: one split alone does not install.
    """
    try:
        _extract_member(archive, pattern, dest, abi)
    except (OSError, tarfile.TarError, *ZIP_ERRORS) as e:
        # a truncated download or a full disk fails this step, not the whole run
        raise SourceError(f"cannot extract {pattern!r} from the downloaded archive: {e}") from e


MAX_MEMBER = 2 * 2**30  # an archive member larger than this is a zip bomb, not an APK
SPLIT_RE = re.compile(r"(?i)^(split_.*|config\..*)\.apk$|^toc\.pb$")


def _copy_capped(src: BinaryIO, out: BinaryIO) -> None:
    total = 0
    while chunk := src.read(1 << 20):
        total += len(chunk)
        if total > MAX_MEMBER:
            raise SourceError(f"the archive member is larger than {MAX_MEMBER // 2**20} MiB")
        out.write(chunk)


def _member_regex(pattern: str, abi: str | None) -> re.Pattern[str]:
    if "{abi}" in pattern and abi is None:
        raise SourceError(f"extract pattern {pattern!r} uses {{abi}} but the device ABI is unknown")
    parts = [translate(p).removeprefix("(?s:").removesuffix(r")\Z") for p in pattern.split("{abi}")]
    return re.compile("(?s:" + f"(?:{abi_regex(abi or '')})".join(parts) + r")\Z")


def _is_junk(name: str) -> bool:
    p = PurePosixPath(name)
    return "__MACOSX" in p.parts or p.name.startswith("._")


def _pick(names: list[str], pattern: str, abi: str | None) -> str | None:
    regex = _member_regex(pattern, abi)
    if any(SPLIT_RE.match(PurePosixPath(n).name) for n in names if not _is_junk(n)):
        raise SourceError("the archive is a split APK bundle (.apks/.xapk); only a single (universal) APK installs")
    matches = [n for n in names if not _is_junk(n) and regex.match(PurePosixPath(n).name)]
    if not matches:
        return None

    def rank(n: str) -> int:
        base = PurePosixPath(n).name
        named = {a for a, rx in ABI_RES.items() if re.search(rx, base)}
        return 0 if abi in named else 1 if not named else 2

    return min(matches, key=rank)  # min is stable: the first of equal rank


def _extract_member(archive: Path, pattern: str, dest: Path, abi: str | None) -> None:
    if tarfile.is_tarfile(archive):
        with tarfile.open(archive) as tar:
            members = {m.name: m for m in tar if m.isfile()}
            name = _pick(list(members), pattern, abi)
            if name is not None:
                src = tar.extractfile(members[name])
                if src is not None:
                    with src, dest.open("wb") as out:
                        _copy_capped(src, out)
                    return
    elif zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            infos = {i.filename: i for i in z.infolist() if not i.is_dir()}
            name = _pick(list(infos), pattern, abi)
            if name is not None:
                with z.open(infos[name]) as src, dest.open("wb") as out:
                    _copy_capped(src, out)
                return
    else:
        raise SourceError(f"download is not a .tar.gz or .zip archive but extract {pattern!r} is set")
    raise SourceError(f"no file matching {pattern!r} in the downloaded archive")
