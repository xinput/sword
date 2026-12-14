"""Read the current state of a device over ADB."""

import re
import shlex
from dataclasses import dataclass, field

from sword.adb import Adb, FakeAdb
from sword.config import Config, Profile

HOME_CMD = "cmd package resolve-activity --brief -c android.intent.category.HOME -a android.intent.action.MAIN"


class StateError(Exception):
    pass


@dataclass(frozen=True)
class DeviceState:
    model: str
    firmware: str
    android: str
    abi: str
    known: frozenset[str]
    installed: frozenset[str]
    disabled: frozenset[str]
    versions: dict[str, str | None]
    settings: dict[tuple[str, str], str | None]
    imes: list[str]
    default_ime: str | None
    home: str | None
    # app id -> permissions granted on the device, for the profile apps that configure permissions
    granted: dict[str, frozenset[str]] = field(default_factory=dict)
    # app id -> installed versionCode, when dumpsys shows one; compared before the versionName
    version_codes: dict[str, int | None] = field(default_factory=dict)


def parse_packages(text: str) -> frozenset[str]:
    return frozenset(
        line.strip().removeprefix("package:") for line in text.splitlines() if line.strip().startswith("package:")
    )


def parse_version_name(dumpsys: str) -> str | None:
    for line in dumpsys.splitlines():
        s = line.strip()
        if s.startswith("versionName="):
            return s.removeprefix("versionName=").strip() or None
    return None


def parse_version_code(dumpsys: str) -> int | None:
    """The first `versionCode=` in `dumpsys package` (the installed one; an updated system app lists it first)."""
    for line in dumpsys.splitlines():
        s = line.strip()
        if s.startswith("versionCode="):
            num = s.removeprefix("versionCode=").split(maxsplit=1)[0] if len(s) > len("versionCode=") else ""
            return int(num) if num.isdigit() else None
    return None


_GRANTED_RE = re.compile(r"^\s*([A-Za-z0-9_.]+):\s*granted=true\b")


def parse_granted_permissions(dumpsys: str) -> frozenset[str]:
    """Permissions with `granted=true` in `dumpsys package <pkg>` (install and runtime permissions alike)."""
    return frozenset(m.group(1) for line in dumpsys.splitlines() if (m := _GRANTED_RE.match(line)))


def short_component(component: str | None) -> str | None:
    """`pkg/pkg.Class` -> `pkg/.Class` (the form `resolve-activity --brief` prints); other forms unchanged."""
    if not component or "/" not in component:
        return component
    pkg, cls = component.split("/", 1)
    if cls.startswith(f"{pkg}."):
        cls = cls[len(pkg) :]
    return f"{pkg}/{cls}"


def parse_home(text: str) -> str | None:
    """HOME activity from `resolve-activity --brief`; None when no single launcher is the default.

    Without a default HOME the resolver activity of package `android` is printed, or "No activity found".
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or "/" not in lines[-1]:
        return None
    home = lines[-1]
    return None if home.split("/", 1)[0] == "android" else home


def setting_value(text: str) -> str | None:
    """A setting value as `settings get` reads it back: trimmed, with "" and "null" meaning unset (None).

    The planner compares desired values through this too, so a profile value of "" or "null" is not drift forever.
    """
    v = text.strip()
    return None if v in ("", "null") else v


_value = setting_value  # the old private name, still imported by sword.devtools


def read_state(
    adb: Adb | FakeAdb, serial: str, config: Config, profile: Profile, timeout: float | None = None
) -> DeviceState:
    def sh(cmd: str, *args: str) -> str:
        """Run `cmd` (split on spaces) plus `args`, each passed as one shell-quoted argument."""
        r = adb.shell(serial, *cmd.split(), *(shlex.quote(a) for a in args), timeout=timeout)
        if not r.ok:
            full = " ".join((cmd, *args))
            raise StateError(f"command failed: {full}: {(r.stderr or r.stdout).strip()}")
        return r.stdout

    model = sh("getprop ro.product.model").strip()
    firmware = sh("getprop ro.build.display.id").strip()
    android = sh("getprop ro.build.version.release").strip()
    abi = sh("getprop ro.product.cpu.abi").strip()
    known = parse_packages(sh("pm list packages -u"))
    installed = parse_packages(sh("pm list packages"))
    disabled = parse_packages(sh("pm list packages -d"))
    versions: dict[str, str | None] = {}
    granted: dict[str, frozenset[str]] = {}
    codes: dict[str, int | None] = {}
    for a in profile.apps:
        app = config.apps[a]
        # a package removed for the user still has a versionName in dumpsys: it is not installed, so no version
        dumpsys = sh(f"dumpsys package {app.package}") if app.package in installed else None
        versions[a] = parse_version_name(dumpsys) if dumpsys is not None else None
        codes[a] = parse_version_code(dumpsys) if dumpsys is not None else None
        if app.permissions:
            granted[a] = parse_granted_permissions(dumpsys) if dumpsys is not None else frozenset()
    settings = {(s.ns, s.key): setting_value(sh("settings get", s.ns, s.key)) for s in profile.settings}
    imes = [ln.strip() for ln in sh("ime list -a -s").splitlines() if ln.strip()]
    default_ime = setting_value(sh("settings get secure default_input_method"))
    home = parse_home(sh(HOME_CMD))
    return DeviceState(
        model,
        firmware,
        android,
        abi,
        known,
        installed,
        disabled,
        versions,
        settings,
        imes,
        default_ime,
        home,
        granted,
        codes,
    )
