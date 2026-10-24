"""Device backups: package state, launcher and settings saved as text files, one per run."""

import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sword.adb import Adb, FakeAdb
from sword.state import HOME_CMD, parse_home, parse_packages

SETTING_NAMESPACES = ("global", "secure", "system")


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class BackupData:
    known: frozenset[str]
    installed: frozenset[str] | None  # None: old-format backup without a `pm list packages` section
    disabled: frozenset[str]
    home: str | None
    settings: dict[tuple[str, str], str]


def _check_name(device_name: str) -> None:
    if not device_name or "/" in device_name or "\\" in device_name or device_name.startswith("."):
        raise ValueError(f"invalid device name for backups: {device_name!r}")


def write_backup(
    adb: Adb | FakeAdb, serial: str, device_name: str, backups_dir: Path, now: datetime | None = None
) -> Path:
    _check_name(device_name)

    def sh(cmd: str) -> str:
        r = adb.shell(serial, *cmd.split())
        if not r.ok:
            raise BackupError(f"command failed: {cmd}: {(r.stderr or r.stdout).strip()}")
        return r.stdout

    parts = [f"# {sh('getprop ro.product.model').strip()} {sh('getprop ro.build.display.id').strip()}"]
    for title, cmd in (
        ("pm list packages -u", "pm list packages -u"),
        ("pm list packages", "pm list packages"),
        ("pm list packages -d", "pm list packages -d"),
        ("home activity", HOME_CMD),
        *((f"settings list {ns}", f"settings list {ns}") for ns in SETTING_NAMESPACES),
    ):
        out = sh(cmd).strip("\n")
        parts.append(f"## {title}")
        if out:
            parts.append(out)
    text = "\n".join(parts) + "\n"

    d = backups_dir / device_name
    d.mkdir(parents=True, exist_ok=True)
    target = d / f"{(now or datetime.now()).strftime('%Y%m%d-%H%M%S')}.txt"
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".backup-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


def _sections(text: str) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    cur: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("## "):
            cur = out.setdefault(line[3:].strip(), [])
        elif cur is not None:
            cur.append(line)
    return {k: "\n".join(v) for k, v in out.items()}


def parse_backup(path: Path) -> BackupData:
    sec = _sections(path.read_text())
    settings: dict[tuple[str, str], str] = {}
    for ns in SETTING_NAMESPACES:
        for line in sec.get(f"settings list {ns}", "").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip():
                settings[(ns, key.strip())] = value
    return BackupData(
        known=parse_packages(sec.get("pm list packages -u", "")),
        installed=parse_packages(sec["pm list packages"]) if "pm list packages" in sec else None,
        disabled=parse_packages(sec.get("pm list packages -d", "")),
        home=parse_home(sec.get("home activity", "")),
        settings=settings,
    )


def list_backups(backups_dir: Path, device_name: str) -> list[Path]:
    """Backup files of a device, newest first."""
    _check_name(device_name)
    d = backups_dir / device_name
    if not d.is_dir():
        return []
    return sorted((p for p in d.glob("*.txt") if p.is_file()), key=lambda p: p.name, reverse=True)


def oldest_values(
    backups_dir: Path, device_name: str, keys: list[tuple[str, str]] | set[tuple[str, str]]
) -> dict[tuple[str, str], str | None]:
    """Value of each setting in the oldest backup that has it (None if no backup does)."""
    result: dict[tuple[str, str], str | None] = {k: None for k in keys}
    pending = set(result)
    for path in reversed(list_backups(backups_dir, device_name)):
        if not pending:
            break
        settings = parse_backup(path).settings
        for k in list(pending):
            if k in settings:
                result[k] = settings[k]
                pending.discard(k)
    return result
