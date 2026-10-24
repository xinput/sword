import shlex
import stat
from pathlib import Path

from sword.devtools.dashboard import SECTIONS
from sword.devtools.packages import LIST_SECTIONS
from sword.state import HOME_CMD

SCRIPT = Path(__file__).parent.parent / "scripts" / "capture-devtools-fixtures.sh"
# commands that change the device; the script is read-only
WRITES = {"rm", "mv", "mkdir", "push", "install", "uninstall", "disable", "enable", "am", "put", "tee", "kill"}


def test_script_captures_every_dashboard_and_package_command():
    text = SCRIPT.read_text()
    for cmd in [*SECTIONS.values(), *LIST_SECTIONS.values(), HOME_CMD]:
        assert f"'{cmd}'" in text, cmd


def test_script_runs_commands_through_the_container_with_the_key():
    text = SCRIPT.read_text()
    assert "docker exec -e ADB_VENDOR_KEYS=/run/secrets/adbkey sword adb" in text
    assert "set -euo pipefail" in text
    assert SCRIPT.stat().st_mode & stat.S_IXUSR


def test_script_has_no_write_commands():
    for line in SCRIPT.read_text().splitlines():
        if line.startswith("capture "):
            command = line.split(" ", 2)[2]
            assert not WRITES & set(shlex.split(command)), line
