"""Live device access for the devtools pages: connect check, sectioned shell reads, audit rows."""

import re
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from sword.adb import serial as adb_serial
from sword.config import Device
from sword.db import LogRow

MARK = "@@SWORD@@"


class DeviceOffline(Exception):
    def __init__(self, device: str, reason: str):
        super().__init__(f"{device}: {reason}")
        self.device = device
        self.reason = reason


def open_device(adb: Any, device: Device) -> str:
    """Connect to the device and return its serial; raise DeviceOffline unless adb reports state `device`."""
    ser = adb_serial(device.host, device.port)
    adb.connect(ser, timeout=10)
    state = adb.get_state(ser, timeout=10)
    if state != "device":
        raise DeviceOffline(device.name, state or "unreachable")
    return ser


def run_sections(adb: Any, serial: str, sections: dict[str, str], timeout: float = 10) -> dict[str, str]:
    """Run all commands in one `adb shell` call and return name -> output ("" for a section that printed nothing).

    Each command is preceded by `echo @@SWORD@@<name>@@`; the commands are joined with `;` so one failing command
    does not stop the rest. Commands are passed to the device shell as they are: the caller quotes every argument
    (shlex.quote) and uses fixed section names (letters, digits, underscore).
    """
    script = "; ".join(f"echo {MARK}{name}@@; {cmd}" for name, cmd in sections.items())
    out = adb.shell(serial, script, timeout=timeout).stdout
    pattern = re.compile(re.escape(MARK) + r"(\w+)@@\n?")
    parts = pattern.split(out)
    found = {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}
    return {name: found.get(name, "") for name in sections}


def audit(session_factory: sessionmaker[Session], device: str, action: str, target: str, error: str | None) -> None:
    """Record a device write in the log: `audit <action> <target>: ok` or `: <error>`."""
    with session_factory() as session:
        session.add(
            LogRow(
                level="info" if error is None else "error",
                device=device,
                message=f"audit {action} {target}: {'ok' if error is None else error}",
            )
        )
        session.commit()
