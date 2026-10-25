"""Package explorer: the package list and one package's details from sectioned shell reads, pure parsers."""

import logging
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

from sword.config import Device
from sword.devtools.live import open_device, run_sections
from sword.state import HOME_CMD, parse_home
from sword.state import _value as parse_setting

log = logging.getLogger(__name__)

# the live keyboard and launcher, read with the same commands as sword.state.read_state
LIVE_SECTIONS: dict[str, str] = {
    "ime": "settings get secure default_input_method",
    "home": HOME_CMD,
}
# fixed strings, no user input; a package removed for user 0 is in `-u` but not in the plain list
LIST_SECTIONS: dict[str, str] = {
    "full": "pm list packages -f -U -u",
    "installed": "pm list packages",
    "disabled": "pm list packages -d",
    "system": "pm list packages -s",
    **LIVE_SECTIONS,
}
STATUSES = ("user", "system", "enabled", "disabled", "removed")
# image partitions of Android 9; `-s` leaves out removed packages, so their path tells whether they are system apps
SYSTEM_PREFIXES = ("/system/", "/vendor/", "/product/", "/oem/")
# User 0 `enabled=` of dumpsys package (PackageManager.COMPONENT_ENABLED_STATE_*)
ENABLED_STATES = {
    "0": "default",
    "1": "enabled",
    "2": "disabled",
    "3": "disabled by user",
    "4": "disabled until used",
}


@dataclass
class PackageRow:
    package: str
    path: str
    uid: int | None
    system: bool
    disabled: bool
    removed: bool
    app_name: str | None = None
    role: str | None = None

    @property
    def statuses(self) -> tuple[str, str]:
        """(kind, state): `user`/`system`, then `removed`, `disabled` or `enabled`."""
        state = "removed" if self.removed else "disabled" if self.disabled else "enabled"
        return ("system" if self.system else "user", state)


@dataclass
class PackageList:
    rows: list[PackageRow]
    ime: str | None
    home: str | None


@dataclass
class PackageInfo:
    package: str
    version_name: str | None = None
    version_code: int | None = None
    first_install: str | None = None
    last_update: str | None = None
    code_path: str | None = None
    data_dir: str | None = None
    enabled: str | None = None
    requested_permissions: list[str] = field(default_factory=list)
    granted_permissions: list[str] = field(default_factory=list)
    launcher_activities: list[tuple[str, str]] = field(default_factory=list)
    apk_size: int | None = None


def _names(text: str) -> set[str]:
    return {ln.strip().removeprefix("package:") for ln in text.splitlines() if ln.strip().startswith("package:")}


def parse_package_lists(full: str, disabled: str, system: str, installed: str) -> list[PackageRow]:
    """Rows from `pm list packages -f -U -u` (`package:<path>=<pkg> uid:<n>`) and the plain, `-d`, `-s` lists.

    The path may contain `=` (`/data/app/<pkg>-<base64>==/base.apk`): the package is the part after the last one.
    """
    dis, sys_, inst = _names(disabled), _names(system), _names(installed)
    rows = []
    for line in full.splitlines():
        m = re.fullmatch(r"package:(.+)=([\w.]+)(?:\s+uid:(\d+))?", line.strip())
        if m is None:
            log.debug("skipped pm list line %r", line)
            continue
        path, pkg = m.group(1), m.group(2)
        removed = pkg not in inst
        rows.append(
            PackageRow(
                pkg,
                path,
                int(m.group(3)) if m.group(3) else None,
                pkg in sys_ or (removed and path.startswith(SYSTEM_PREFIXES)),
                pkg in dis,
                removed,
            )
        )
    return sorted(rows, key=lambda r: r.package)


def filter_rows(rows: list[PackageRow], q: str, statuses: set[str]) -> list[PackageRow]:
    """Text search over package and app name (any case); statuses OR within kind and state, AND across them."""
    needle = q.strip().lower()
    kinds = statuses & {"user", "system"}
    states = statuses & {"enabled", "disabled", "removed"}
    out = []
    for r in rows:
        kind, state = r.statuses
        if needle and needle not in r.package.lower() and needle not in (r.app_name or "").lower():
            continue
        if (kinds and kind not in kinds) or (states and state not in states):
            continue
        out.append(r)
    return out


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _package_block(text: str, pkg: str) -> list[str] | None:
    """Lines of the first `  Package [<pkg>]` block (the installed one, not the one under Hidden system packages)."""
    lines = text.splitlines()
    head = re.compile(r"  Package \[" + re.escape(pkg) + r"\] \(")
    for i, line in enumerate(lines):
        if head.match(line):
            block = []
            for ln in lines[i + 1 :]:
                if ln.strip() and _indent(ln) <= 2:
                    break
                block.append(ln)
            return block
    return None


def _list_under(block: list[str], header: str) -> list[str]:
    """Items indented below `header` (e.g. `requested permissions:`), up to the next line at its level or above."""
    for i, line in enumerate(block):
        if line.strip() == header:
            items = []
            for ln in block[i + 1 :]:
                if not ln.strip() or _indent(ln) <= _indent(line):
                    break
                items.append(ln.strip())
            return items
    return []


def _launchers(text: str, pkg: str) -> list[tuple[str, str]]:
    """Activities of `pkg` with a LEANBACK_LAUNCHER or LAUNCHER category in the Activity Resolver Table."""
    found: list[tuple[str, str]] = []
    in_table = False
    current: str | None = None
    for line in text.splitlines():
        if line and not line[0].isspace():
            in_table = line.startswith("Activity Resolver Table:")
            continue
        if not in_table:
            continue
        m = re.match(r"\s+[0-9a-f]+ (\S+/\S+) filter [0-9a-f]+", line)
        if m:
            current = m.group(1) if m.group(1).startswith(f"{pkg}/") else None
            continue
        m = re.match(r'\s+Category: "android\.intent\.category\.(LEANBACK_LAUNCHER|LAUNCHER)"', line)
        if m and current is not None and (current, m.group(1)) not in found:
            found.append((current, m.group(1)))
    return found


def parse_dumpsys_package(text: str, pkg: str) -> PackageInfo | None:
    """Details from `dumpsys package <pkg>` (Android 9); None when the output has no block for the package."""
    block = _package_block(text, pkg)
    if block is None:
        return None
    joined = "\n".join(block)

    def value(key: str) -> str | None:
        m = re.search(rf"^\s+{key}=(.*)$", joined, re.MULTILINE)
        return (m.group(1).strip() or None) if m else None

    code = re.search(r"^\s+versionCode=(\d+)", joined, re.MULTILINE)
    enabled = None
    user = re.search(r"^\s+User 0:.*$", joined, re.MULTILINE)
    if user:
        if re.search(r"\binstalled=false\b", user.group(0)):
            enabled = "not installed for user 0"
        elif m := re.search(r"\benabled=(\d+)", user.group(0)):
            enabled = ENABLED_STATES.get(m.group(1), m.group(1))
    granted = [
        ln.split(":", 1)[0]
        for header in ("install permissions:", "runtime permissions:")
        for ln in _list_under(block, header)
        if re.search(r":\s*granted=true\b", ln)
    ]
    return PackageInfo(
        package=pkg,
        version_name=value("versionName"),
        version_code=int(code.group(1)) if code else None,
        first_install=value("firstInstallTime"),
        last_update=value("lastUpdateTime"),
        code_path=value("codePath"),
        data_dir=value("dataDir"),
        enabled=enabled,
        requested_permissions=_list_under(block, "requested permissions:"),
        granted_permissions=granted,
        launcher_activities=_launchers(text, pkg),
    )


def size_command(code_path: str) -> str:
    """`stat` of the APK file, or of every APK in the code path folder (base.apk and splits, or <name>.apk of a
    system app); the glob stays outside the quotes so the device shell expands it."""
    if code_path.endswith(".apk"):
        return f"stat -c %s {shlex.quote(code_path)}"
    return f"stat -c %s {shlex.quote(code_path)}/*.apk"


def parse_size(text: str) -> int | None:
    sizes = [int(ln) for ln in (ln.strip() for ln in text.splitlines()) if ln.isdigit()]
    return sum(sizes) if sizes else None


def read_packages(adb: Any, device: Device) -> PackageList:
    """One shell call for all lists and the live keyboard/launcher; raises DeviceOffline."""
    # every `pm` call starts a VM on the device: allow twice the default for the one call
    s = run_sections(adb, open_device(adb, device), LIST_SECTIONS, timeout=20)
    return PackageList(
        parse_package_lists(s["full"], s["disabled"], s["system"], s["installed"]),
        parse_setting(s["ime"]),
        parse_home(s["home"]),
    )


def read_package(adb: Any, device: Device, pkg: str) -> PackageInfo | None:
    """dumpsys, then the APK size from the code path it printed; None when the device does not know `pkg`.

    `pkg` must already match PACKAGE_RE. Raises DeviceOffline.
    """
    ser = open_device(adb, device)
    text = run_sections(adb, ser, {"dumpsys": f"dumpsys package {shlex.quote(pkg)}"}, timeout=20)["dumpsys"]
    info = parse_dumpsys_package(text, pkg)
    if info is not None and info.code_path:
        info.apk_size = parse_size(run_sections(adb, ser, {"size": size_command(info.code_path)})["size"])
    return info


def read_live(adb: Any, serial: str) -> tuple[str | None, str | None]:
    """(IME id, HOME activity) in one shell call, as read_state reads them."""
    s = run_sections(adb, serial, LIVE_SECTIONS)
    return parse_setting(s["ime"]), parse_home(s["home"])
