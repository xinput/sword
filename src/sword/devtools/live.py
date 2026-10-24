"""Live device access for the devtools pages: connect check, sectioned shell reads, audit rows."""

import logging
import re
import secrets
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from sword.adb import serial as adb_serial
from sword.config import Device
from sword.db import LogRow

log = logging.getLogger(__name__)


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

    Each command is preceded by `echo <marker><name>@@`; the commands are joined with `;` so one failing command
    does not stop the rest. The marker carries a random nonce per call, so device output (a file name, say) cannot
    fake a section; only the first marker of each known name counts. Commands are passed to the device shell as
    they are: the caller quotes every argument (shlex.quote) and uses section names of letters, digits, underscore.
    Raises DeviceOffline when the shell call itself fails (timeout, adb error): then not even the first marker shows.
    """
    mark = f"@@SWORD{secrets.token_hex(8)}@@"
    script = "; ".join(f"echo {mark}{name}@@; {cmd}" for name, cmd in sections.items())
    r = adb.shell(serial, script, timeout=timeout)
    parts = re.split(re.escape(mark) + r"(\w+)@@\n?", r.stdout)
    if sections and (r.exit_code == -1 or len(parts) < 3):
        reason = (r.stderr or r.stdout).strip().splitlines()
        raise DeviceOffline(serial, reason[0] if reason else f"adb shell failed (exit {r.exit_code})")
    found: dict[str, str] = {}
    for i in range(1, len(parts) - 1, 2):
        if parts[i] in sections:
            found.setdefault(parts[i], parts[i + 1])
    return {name: found.get(name, "") for name in sections}


def audit(session_factory: sessionmaker[Session], device: str, action: str, target: str, error: str | None) -> None:
    """Record a device write in the log: `audit <action> <target>: ok` or `: <error>`.

    Never raises: a log failure must not turn a successful device write into an error page.
    """
    # newlines in a path or an adb error would split the entry
    target = target.replace("\r", "\\r").replace("\n", "\\n")
    result = "ok" if error is None else error.replace("\r", "\\r").replace("\n", "\\n")
    try:
        with session_factory() as session:
            session.add(
                LogRow(
                    level="info" if error is None else "error",
                    device=device,
                    message=f"audit {action} {target}: {result}",
                )
            )
            session.commit()
    except Exception:
        log.exception("cannot write audit row for %s %s on %s", action, target, device)
