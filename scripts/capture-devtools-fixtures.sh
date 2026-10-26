#!/usr/bin/env bash
# Capture the read-only device outputs that the devtools tests use as fixtures.
#
# Usage: scripts/capture-devtools-fixtures.sh <host> [port] [outdir]
#   host    IP or name of the TV (required)
#   port    ADB port (default 5555)
#   outdir  base folder (default ./fixtures); files go to <outdir>/<model>/<name>.txt
#
# Every command runs inside the running "sword" container with the key S.W.O.R.D. already uses:
#   docker exec -e ADB_VENDOR_KEYS=$ADB_KEY_FILE sword adb -s <host>:<port> shell '<cmd>'
# ADB_KEY_FILE is the key path inside the container, /run/secrets/adbkey by default. A setup that mounts the key at
# /data/adbkey (docker-compose.example.yml, the image default) runs: ADB_KEY_FILE=/data/adbkey scripts/...
# The TV must already trust that key. This script never answers an authorization prompt on the TV and never asks
# you to: if the TV shows one, the script stops. Only read commands run (getprop, df, cat, dumpsys, pm list, ls,
# stat, test, realpath, settings get, cmd package resolve-activity). Nothing is written to the device.
# A capture command that fails prints a warning to stderr; the script goes on with the next one.
#
# The commands below must stay equal to the ones in src/sword/devtools/{dashboard,packages,files}.py;
# tests/test_capture_script.py checks them.
set -euo pipefail

if [ $# -lt 1 ] || [ $# -gt 3 ]; then
  echo "usage: $0 <host> [port] [outdir]" >&2
  exit 2
fi
HOST=$1
PORT=${2:-5555}
OUTDIR=${3:-fixtures}
SERIAL="$HOST:$PORT"
KEY=${ADB_KEY_FILE:-/run/secrets/adbkey}

adb_host() {
  docker exec -e "ADB_VENDOR_KEYS=$KEY" sword adb "$@"
}

# sq <text>: <text> in single quotes for the device shell
sq() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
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
  else
    echo "warning: $name: the command failed: $cmd" >&2
  fi
}

# first_entry <type char> <ls file>: the name of the first entry of that type in a captured `ls -la --full-time`
first_entry() {
  sed -n -E "s/^$1[^ ]* +[0-9]+ +[^ ]+ +[^ ]+ +[0-9]+ +[0-9-]+ +[0-9:.]+ +[+-][0-9]{4} //p" "$2" |
    grep -v -x -F -e . -e .. | head -n 1 || true
}

# dashboard.SECTIONS
capture dashboard-df 'df -k /data /sdcard'
capture dashboard-thermal 'dumpsys hardware_properties'
capture dashboard-activity "dumpsys activity activities | grep -m1 -E '(^| )(m|top)?ResumedActivity[:=]'"
capture dashboard-uptime 'cat /proc/uptime'
capture dashboard-meminfo 'cat /proc/meminfo'
capture dashboard-ip 'ip -o addr show'
capture dashboard-wifi 'dumpsys wifi | grep -m1 mWifiInfo'
capture dashboard-power 'dumpsys power | grep -m1 mWakefulness='

# packages.LIST_SECTIONS
capture packages-full 'pm list packages -f -U -u'
capture packages-installed 'pm list packages'
capture packages-disabled 'pm list packages -d'
capture packages-system 'pm list packages -s'
capture packages-ime 'settings get secure default_input_method'
capture packages-home 'cmd package resolve-activity --brief -c android.intent.category.HOME -a android.intent.action.MAIN'

# packages.read_package for one package that every Shield has, and packages.size_command for its APK
capture packages-dumpsys-vending 'dumpsys package com.android.vending'
code=$(sed -n 's/^ *codePath=//p' "$dir/packages-dumpsys-vending.txt" | head -n 1)
if [ -z "$code" ]; then
  echo "warning: packages-apk-size: no codePath in packages-dumpsys-vending.txt" >&2
elif [ "${code%.apk}" != "$code" ]; then
  capture packages-apk-size "stat -c %s $(sq "$code")"
else
  capture packages-apk-size "stat -c %s $(sq "$code")/*.apk"
fi

# files: the root link and the commands files.py runs on its real folder, one folder and one file in it
capture files-realpath-root 'realpath /sdcard 2>/dev/null'
root=$(tr -d '\n' <"$dir/files-realpath-root.txt")
case "$root" in
  /storage/emulated/[0-9] | /storage/emulated/[0-9][0-9] | /storage/self/primary) ;;
  *)
    echo "unexpected /sdcard target: '$root'; not capturing the files commands" >&2
    exit 1
    ;;
esac
rq=$(sq "$root")
capture files-test-d "test -d $rq && echo dir"
capture files-ls "ls -la --full-time $(sq "$root/") 2>&1"
folder=$(first_entry d "$dir/files-ls.txt")
file=$(first_entry - "$dir/files-ls.txt")
if [ -n "$folder" ]; then
  capture files-realpath-folder "realpath $(sq "/sdcard/$folder") 2>/dev/null"
  capture files-lsd-folder "ls -ld $(sq "/sdcard/$folder") 2>/dev/null"
else
  echo "warning: no folder in $root to capture ls -ld of" >&2
fi
if [ -n "$file" ]; then
  capture files-lsd-file "ls -ld $(sq "/sdcard/$file") 2>/dev/null"
  capture files-stat "stat -c '%s %F' $(sq "$root/$file")"
else
  echo "warning: no file in $root to capture ls -ld and stat of" >&2
fi

echo "done. Review the files for private data (SSID, MAC, account names, file names) before you commit them."
