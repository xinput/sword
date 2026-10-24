"""Generate the tiny test APK fixture (unsigned zip with a binary AXML manifest) and test.tar.gz.

Usage: python make_apk.py   (writes test.apk and test.tar.gz next to this file)
No Android SDK needed: the manifest is encoded by hand.
"""

import io
import struct
import tarfile
import zipfile
from pathlib import Path

PACKAGE = "org.example.test"
VERSION_NAME = "1.2.3"
ANDROID_URI = "http://schemas.android.com/apk/res/android"
NONE = 0xFFFFFFFF

TYPE_STRING = 0x03
TYPE_INT_DEC = 0x10


def _string_pool(strings: list[str]) -> bytes:
    blobs = []
    for s in strings:
        raw = s.encode("utf-16-le")
        blobs.append(struct.pack("<H", len(s)) + raw + b"\x00\x00")
    offsets, pos = [], 0
    for b in blobs:
        offsets.append(pos)
        pos += len(b)
    data = b"".join(blobs)
    data += b"\x00" * (-len(data) % 4)
    header_size = 28
    strings_start = header_size + 4 * len(strings)
    size = strings_start + len(data)
    head = struct.pack("<HHIIIIII", 0x0001, header_size, size, len(strings), 0, 0, strings_start, 0)
    return head + b"".join(struct.pack("<I", o) for o in offsets) + data


def _resource_map(ids: list[int]) -> bytes:
    return struct.pack("<HHI", 0x0180, 8, 8 + 4 * len(ids)) + b"".join(struct.pack("<I", i) for i in ids)


def _node(kind: int, body: bytes, line: int = 1) -> bytes:
    return struct.pack("<HHIII", kind, 16, 16 + len(body), line, NONE) + body


def build_manifest() -> bytes:
    # resource-mapped attribute names come first so the resource map lines up with indices 0..1
    strings = ["versionCode", "versionName", "android", ANDROID_URI, "package", "manifest", PACKAGE, VERSION_NAME]
    s = {v: i for i, v in enumerate(strings)}
    attrs = [
        # ns, name, raw value, (size, res0, type, data)
        (NONE, s["package"], s[PACKAGE], TYPE_STRING, s[PACKAGE]),
        (s[ANDROID_URI], s["versionCode"], NONE, TYPE_INT_DEC, 1),
        (s[ANDROID_URI], s["versionName"], s[VERSION_NAME], TYPE_STRING, s[VERSION_NAME]),
    ]
    attr_bytes = b"".join(struct.pack("<IIIHBBI", ns, name, raw, 8, 0, typ, data) for ns, name, raw, typ, data in attrs)
    start_ns = _node(0x0100, struct.pack("<II", s["android"], s[ANDROID_URI]))
    start_el = _node(
        0x0102,
        struct.pack("<IIHHHHHH", NONE, s["manifest"], 0x14, 0x14, len(attrs), 0, 0, 0) + attr_bytes,
    )
    end_el = _node(0x0103, struct.pack("<II", NONE, s["manifest"]))
    end_ns = _node(0x0101, struct.pack("<II", s["android"], s[ANDROID_URI]))
    body = _string_pool(strings) + _resource_map([0x0101021B, 0x0101021C]) + start_ns + start_el + end_el + end_ns
    return struct.pack("<HHI", 0x0003, 8, 8 + len(body)) + body


def build_apk() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in (("AndroidManifest.xml", build_manifest()),):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    return buf.getvalue()


def main() -> None:
    here = Path(__file__).parent
    apk = build_apk()
    (here / "test.apk").write_bytes(apk)
    with tarfile.open(here / "test.tar.gz", "w:gz") as t:
        info = tarfile.TarInfo("test.apk")
        info.size = len(apk)
        info.mtime = 1767225600
        t.addfile(info, io.BytesIO(apk))


if __name__ == "__main__":
    main()
