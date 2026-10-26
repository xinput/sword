import os
import re
import shlex
import stat
import subprocess
from pathlib import Path

import pytest

from sword.devtools import files as f
from sword.devtools.dashboard import SECTIONS
from sword.devtools.packages import LIST_SECTIONS, size_command
from sword.state import HOME_CMD

SCRIPT = Path(__file__).parent.parent / "scripts" / "capture-devtools-fixtures.sh"
# commands that change the device; the script is read-only
WRITES = {"rm", "mv", "mkdir", "push", "install", "uninstall", "disable", "enable", "am", "put", "tee", "kill"}
# a path placeholder: the script fills its paths in from shell variables, files.py from its arguments
P = "/P"


def device_commands(text: str) -> list[str]:
    """Every device shell command of the script: the argument of each `capture` line and of each `shell '...'`."""
    cmds = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("capture "):
            # `capture <name> <one quoted command>`: the command is the third word
            cmds.append(shlex.split(s)[2])
        cmds += re.findall(r"\bshell '([^']*)'", s)
    return cmds


def write_commands(text: str) -> list[str]:
    """The device commands that contain a word from WRITES, split on blanks and shell operators."""
    return [c for c in device_commands(text) if WRITES & set(re.split(r"[\s;&|()<>`$]+", c))]


def templates(text: str) -> set[str]:
    """Device commands with each path built from shell variables replaced by the placeholder.

    `$(sq "<prefix>$var<suffix>")` (shlex drops the inner quotes) becomes P + suffix, a plain `$var` becomes P.
    """
    out = set()
    for c in device_commands(text):
        c = re.sub(r"\$\(sq [^)]*?\$\w+([^)$]*)\)", lambda m: P + m[1], c)
        out.add(re.sub(r"\$\{?\w+\}?", P, c))
    return out


def test_script_captures_every_dashboard_and_package_command():
    text = SCRIPT.read_text()
    for cmd in [*SECTIONS.values(), *LIST_SECTIONS.values(), HOME_CMD]:
        # single-quoted, or double-quoted when the command itself holds single quotes
        assert f"'{cmd}'" in text or f'"{cmd}"' in text, cmd


def test_script_captures_the_files_and_apk_size_command_forms():
    found = templates(SCRIPT.read_text())
    q = shlex.quote
    want = {
        f"realpath {f.ROOT} 2>/dev/null",
        f"realpath {q(P)} 2>/dev/null",
        f._isdir(P),
        f"ls -la --full-time {q(P + '/')} 2>&1",
        f._lsd(P),
        f"stat -c {q('%s %F')} {q(P)}",
        size_command(P),
        size_command(P + ".apk").replace(P + ".apk", P),
    }
    # the commands files.py builds, with the placeholder as path
    assert f._lsd(P) == f"ls -ld {P} 2>/dev/null" and f._isdir(P) == f"test -d {P} && echo dir"
    assert want <= found, want - found


def test_read_only_check_detects_writes():
    assert write_commands(SCRIPT.read_text()) == []
    bad = """capture a 'rm -rf /sdcard'
  capture b "ls -la $x; mv $x $y"
capture c 'cat /proc/x|tee /sdcard/y'
x=$(adb_host -s "$SERIAL" shell 'am force-stop a.b')
capture d 'df -k /data /sdcard'
"""
    assert write_commands(bad) == [
        "rm -rf /sdcard",
        "ls -la $x; mv $x $y",
        "cat /proc/x|tee /sdcard/y",
        "am force-stop a.b",
    ]


def test_script_runs_commands_through_the_container_with_the_key():
    text = SCRIPT.read_text()
    assert "KEY=${ADB_KEY_FILE:-/run/secrets/adbkey}" in text
    assert 'docker exec -e "ADB_VENDOR_KEYS=$KEY" sword adb' in text
    assert "set -euo pipefail" in text
    assert SCRIPT.stat().st_mode & stat.S_IXUSR


FAKE_DOCKER = r"""#!/bin/sh
# fake `docker exec -e ADB_VENDOR_KEYS=<key> sword adb [-s serial] <cmd...>`: logs the key and shell commands
printf 'key %s\n' "$3" >>"$FAKE_LOG"
shift 5
[ "$1" = "-s" ] && shift 2
case "$1" in
connect) echo connected ;;
get-state) echo device ;;
shell)
  printf 'shell %s\n' "$2" >>"$FAKE_LOG"
  case "$2" in
  'getprop ro.product.device') printf 'darcy\r\n' ;;
  'realpath /sdcard 2>/dev/null') printf '/storage/emulated/0\r\n' ;;
  'dumpsys wifi | grep -m1 mWifiInfo') echo 'cmd: Failure calling service wifi' >&2; exit 1 ;;
  'dumpsys package com.android.vending')
    printf '    codePath=/data/app/com.android.vending-Xk==\n    codePath=/system/priv-app/Phonesky\n' ;;
  "ls -la --full-time '/storage/emulated/0/' 2>&1")
    printf 'total 8\n'
    printf 'drwxrwx--x 2 root sdcard_rw 4096 2026-10-20 12:34:56.000000000 +0200 .\n'
    printf 'drwxrwx--x 2 root sdcard_rw 4096 2026-10-20 12:34:56.000000000 +0200 ..\n'
    printf 'drwxrwx--x 2 root sdcard_rw 4096 2026-10-20 12:34:56.000000000 +0200 My Movies\n'
    printf -- "-rw-rw---- 1 root sdcard_rw 5 2026-10-20 12:34:56.000000000 +0200 it's a.txt\n" ;;
  *) echo out ;;
  esac ;;
esac
"""


@pytest.fixture
def fake_docker(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    return bin_dir, tmp_path / "log.txt"


def run_script(tmp_path, bin_dir, log, **env):
    environ = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_LOG": str(log), **env}
    return subprocess.run(
        ["bash", str(SCRIPT), "tv", "5555", str(tmp_path / "out")],
        env=environ,
        capture_output=True,
        text=True,
        check=False,
    )


def test_script_run_against_fake_container(tmp_path, fake_docker):
    bin_dir, log = fake_docker
    r = run_script(tmp_path, bin_dir, log, ADB_KEY_FILE="/data/adbkey")
    assert r.returncode == 0, r.stderr
    lines = log.read_text().splitlines()
    assert {ln for ln in lines if ln.startswith("key ")} == {"key ADB_VENDOR_KEYS=/data/adbkey"}
    shells = [ln[len("shell ") :] for ln in lines if ln.startswith("shell ")]
    # a failed capture warns on stderr and the script goes on
    assert "warning: dashboard-wifi: the command failed: dumpsys wifi | grep -m1 mWifiInfo" in r.stderr
    assert "stat -c %s /data/app/com.android.vending-Xk==/*.apk" in [c.replace("'", "") for c in shells]
    # the real root from realpath, not a fixed path; one folder and one file from that listing
    assert "test -d '/storage/emulated/0' && echo dir" in shells
    assert "ls -ld '/sdcard/My Movies' 2>/dev/null" in shells
    assert "realpath '/sdcard/My Movies' 2>/dev/null" in shells
    assert "ls -ld '/sdcard/it'\\''s a.txt' 2>/dev/null" in shells
    assert "stat -c '%s %F' '/storage/emulated/0/it'\\''s a.txt'" in shells
    assert not write_commands("\n".join(f"capture x {shlex.quote(c)}" for c in shells))
    out = tmp_path / "out" / "darcy"
    assert (out / "files-stat.txt").read_text() == "out\n"


def test_script_default_key_and_unexpected_root(tmp_path, fake_docker):
    bin_dir, log = fake_docker
    FAKE = FAKE_DOCKER.replace("printf '/storage/emulated/0\\r\\n'", "printf '/data\\r\\n'")
    (bin_dir / "docker").write_text(FAKE)
    r = run_script(tmp_path, bin_dir, log)
    assert r.returncode == 1 and "unexpected /sdcard target: '/data'" in r.stderr
    lines = log.read_text().splitlines()
    assert {ln for ln in lines if ln.startswith("key ")} == {"key ADB_VENDOR_KEYS=/run/secrets/adbkey"}
    assert not [ln for ln in lines if ln.startswith("shell ls -la")]
