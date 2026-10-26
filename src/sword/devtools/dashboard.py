"""Live device dashboard: one sectioned shell read and pure parsers over each section's output."""

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from sword.config import Config, Device
from sword.devtools.live import open_device, run_sections

log = logging.getLogger(__name__)

# fixed strings, no user input; the thermal loop relies on the device shell's globbing and $z
SECTIONS: dict[str, str] = {
    "df": "df -k /data /sdcard",
    # /sys/class/thermal is not readable for the adb shell user on the Shields; the HAL service is
    "thermal": "dumpsys hardware_properties",
    # the dumpsys outputs are large (up to ~500 KB for wifi): keep only the one line each parser needs
    "activity": "dumpsys activity activities | grep -m1 -E '(^| )(m|top)?ResumedActivity[:=]'",
    # /proc/loadavg is not readable for the adb shell user on the Shields
    "uptime": "cat /proc/uptime",
    "meminfo": "cat /proc/meminfo",
    "ip": "ip -o addr show",
    "wifi": "dumpsys wifi | grep -m1 mWifiInfo",
    "power": "dumpsys power | grep -m1 mWakefulness=",
}


@dataclass
class Mount:
    mount: str
    used_kb: int
    free_kb: int
    total_kb: int


@dataclass
class Thermal:
    zone_type: str
    celsius: float


@dataclass
class Foreground:
    package: str
    activity: str
    app_name: str | None = None


@dataclass
class Net:
    iface: str
    ipv4: str


@dataclass
class Wifi:
    ssid: str
    rssi: int


@dataclass
class Dashboard:
    mounts: list[Mount] = field(default_factory=list)
    thermals: list[Thermal] = field(default_factory=list)
    foreground: Foreground | None = None
    uptime_s: float | None = None
    mem_total_kb: int | None = None
    mem_available_kb: int | None = None
    nets: list[Net] = field(default_factory=list)
    wifi: Wifi | None = None
    wakefulness: str | None = None


def parse_df(text: str) -> list[Mount]:
    mounts = []
    pending: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        # toybox wraps a long filesystem name onto its own line: join it with the numbers on the next line
        if len(parts) == 1:
            pending = parts
            continue
        parts = pending + parts if len(parts) == 5 else parts
        pending = []
        # header and error lines have no numeric size columns
        if len(parts) < 6 or not (parts[1].isdigit() and parts[2].isdigit() and parts[3].isdigit()):
            log.debug("skipped df line %r", line)
            continue
        mounts.append(Mount(" ".join(parts[5:]), int(parts[2]), int(parts[3]), int(parts[1])))
    return mounts


def parse_thermal(text: str) -> list[Thermal]:
    """One row per sensor kind with readings in `dumpsys hardware_properties` (`CPU temperatures: [57.0, ...]`),
    at its hottest reading; kinds without readings are left out."""
    zones = []
    for kind, values in re.findall(r"^(\w+) temperatures: \[([^\]]*)\]", text, re.MULTILINE):
        temps = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", values)]
        if temps and max(temps) >= 0:
            zones.append(Thermal(kind, max(temps)))
    return zones


def parse_foreground(text: str, config: Config | None = None) -> Foreground | None:
    m = re.search(r"(?:^|\s)(?:m|top)?ResumedActivity[:=][^\n]*?\bu\d+\s+([\w.]+)/([\w.$]+)", text)
    if m is None:
        return None
    package, activity = m.group(1), m.group(2)
    name = next((a.name for a in config.apps.values() if a.package == package), None) if config else None
    return Foreground(package, activity, name)


def parse_uptime(text: str) -> float | None:
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s+\d+(?:\.\d+)?\s*$", text.splitlines()[0]) if text.strip() else None
    return float(m.group(1)) if m else None


def parse_meminfo(text: str) -> tuple[int | None, int | None]:
    """(MemTotal, MemAvailable) in kB."""
    vals = {k: int(v) for k, v in re.findall(r"^(MemTotal|MemAvailable):\s+(\d+)\s*kB", text, re.MULTILINE)}
    return vals.get("MemTotal"), vals.get("MemAvailable")


def parse_ip(text: str) -> list[Net]:
    nets = []
    for m in re.finditer(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)", text, re.MULTILINE):
        if m.group(1) != "lo":
            nets.append(Net(m.group(1), m.group(2)))
    return nets


def parse_wifi(text: str) -> Wifi | None:
    """The connected network from the `mWifiInfo` line; None when Wi-Fi is off or disconnected (Ethernet).

    Android 8/9 print the SSID with or without quotes; the text up to `, BSSID:` is the SSID, so commas survive.
    """
    m = re.search(r"mWifiInfo SSID: (.*?), BSSID: .*?Supplicant state: COMPLETED.*?RSSI: (-?\d+)", text)
    if m is None:
        return None
    ssid = m.group(1)
    if len(ssid) >= 2 and ssid.startswith('"') and ssid.endswith('"'):
        ssid = ssid[1:-1]
    if ssid in ("", "<unknown ssid>", "0x"):
        return None
    return Wifi(ssid, int(m.group(2)))


def parse_power(text: str) -> str | None:
    m = re.search(r"mWakefulness=(\w+)", text)
    return m.group(1) if m else None


def read_dashboard(adb: Any, device: Device, config: Config | None) -> Dashboard:
    """One shell call for all sections; raises DeviceOffline when the device cannot be reached."""
    # dumpsys output is big and slow on a busy device: allow twice the default for the one call
    sections = run_sections(adb, open_device(adb, device), SECTIONS, timeout=20)
    total, avail = parse_meminfo(sections["meminfo"])
    return Dashboard(
        mounts=parse_df(sections["df"]),
        thermals=parse_thermal(sections["thermal"]),
        foreground=parse_foreground(sections["activity"], config),
        uptime_s=parse_uptime(sections["uptime"]),
        mem_total_kb=total,
        mem_available_kb=avail,
        nets=parse_ip(sections["ip"]),
        wifi=parse_wifi(sections["wifi"]),
        wakefulness=parse_power(sections["power"]),
    )


def fmt_uptime(seconds: float | None) -> str:
    if seconds is None:
        return "–"
    minutes = int(seconds // 60)
    days, rest = divmod(minutes, 1440)
    return f"{days}d {rest // 60}h {rest % 60}m"


def fmt_celsius(value: float) -> str:
    return f"{value:.1f} °C"


def fmt_kb(kb: int | None) -> str:
    if kb is None:
        return "–"
    mib = kb / 1024
    return f"{mib / 1024:.1f} GiB" if mib >= 1024 else f"{mib:.0f} MiB"
