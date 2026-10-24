#!/usr/bin/env bash
# Capture the read-only device outputs that the devtools tests use as fixtures.
#
# Usage: scripts/capture-devtools-fixtures.sh <host> [port] [outdir]
#   host    IP or name of the TV (required)
#   port    ADB port (default 5555)
#   outdir  base folder (default ./fixtures); files go to <outdir>/<model>/<name>.txt
#
# Every command runs inside the running "sword" container with the key S.W.O.R.D. already uses:
#   docker exec -e ADB_VENDOR_KEYS=/run/secrets/adbkey sword adb -s <host>:<port> shell '<cmd>'
# The TV must already trust that key. This script never answers an authorization prompt on the TV and never asks
# you to: if the TV shows one, the script stops. Only read commands run (getprop, df, cat, dumpsys, pm list, ls,
# stat, readlink, settings get, cmd package resolve-activity). Nothing is written to the device.
#
# The commands below must stay equal to the ones in src/sword/devtools/{dashboard,packages,files}.py;
# tests/test_capture_script.py checks the dashboard and package commands.
set -euo pipefail

if [ $# -lt 1 ] || [ $# -gt 3 ]; then
  echo "usage: $0 <host> [port] [outdir]" >&2
  exit 2
fi
HOST=$1
PORT=${2:-5555}
OUTDIR=${3:-fixtures}
SERIAL="$HOST:$PORT"

adb_host() {
  docker exec -e ADB_VENDOR_KEYS=/run/secrets/adbkey sword adb "$@"
}

adb_host connect "$SERIAL" >/dev/null
state=$(adb_host -s "$SERIAL" get-state 2>&1 || true)
if [ "$state" != "device" ]; then
  echo "$SERIAL is not ready (state: $state). Is the key authorized on the TV? Not capturing." >&2
  exit 1
fi

model=$(adb_host -s "$SERIAL" shell 'getprop ro.product.device' | tr -d '\r\n ')
case "$model" in
  '' | *[!A-Za-z0-9_.-]*)
    echo "unexpected model name: '$model'" >&2
    exit 1
    ;;
esac
dir="$OUTDIR/$model"
mkdir -p "$dir"
echo "capturing $SERIAL ($model) into $dir"

# capture <file name> <device shell command>: output goes to <dir>/<name>.txt, CR removed
capture() {
  local name=$1 cmd=$2
  if adb_host -s "$SERIAL" shell "$cmd" 2>&1 | tr -d '\r' >"$dir/$name.txt"; then
    echo "  $name.txt"
  fi
}

# dashboard.SECTIONS
capture dashboard-df 'df -k /data /sdcard'
capture dashboard-thermal 'for z in /sys/class/thermal/thermal_zone*; do cat $z/type $z/temp; done'
capture dashboard-activity 'dumpsys activity activities'
capture dashboard-uptime 'cat /proc/uptime /proc/loadavg'
capture dashboard-meminfo 'cat /proc/meminfo'
capture dashboard-ip 'ip -o addr show'
capture dashboard-wifi 'dumpsys wifi'
capture dashboard-power 'dumpsys power'

# packages.LIST_SECTIONS
capture packages-full 'pm list packages -f -U -u'
capture packages-installed 'pm list packages'
capture packages-disabled 'pm list packages -d'
capture packages-system 'pm list packages -s'
capture packages-ime 'settings get secure default_input_method'
capture packages-home 'cmd package resolve-activity --brief -c android.intent.category.HOME -a android.intent.action.MAIN'

# packages.read_package for one package that every Shield has
capture packages-dumpsys-vending 'dumpsys package com.android.vending'

# files: the root link, the listing of its real folder and a stat, as files.py runs them
capture files-readlink-root 'readlink -f /sdcard'
capture files-ls 'ls -la --full-time /storage/emulated/0/ 2>&1'
capture files-stat "stat -c '%s %F' /storage/emulated/0"

echo "done. Review the files for private data (SSID, MAC, account names, file names) before you commit them."
