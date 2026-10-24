# Rollback device check

Check on a real Shield whether a downgrade works without data loss. All commands in steps 1 and 2 only read. They
run inside the `sword` container (`container_name: sword` in the compose file). The image has `adb` on its PATH.

The app gives adb its key with the `ADB_VENDOR_KEYS` variable. Do the same here. In the homelab setup the key is
`/run/secrets/adbkey`. Elsewhere it is the value of `ADB_KEY_FILE` (default `/data/adbkey`).

Devices (port 5555):

- Lounge: 192.0.2.149
- Study: 192.0.2.58

## 1. Is the build debuggable

```
for host in 192.0.2.149 192.0.2.58; do
  echo "== $host"
  docker exec -e ADB_VENDOR_KEYS=/run/secrets/adbkey sword adb -s $host:5555 shell getprop ro.debuggable
done
```

If a device shows `device unauthorized` or `offline`, run
`docker exec -e ADB_VENDOR_KEYS=/run/secrets/adbkey sword adb connect <host>:5555` first. The TV already trusts this
key. If the TV shows an authorization prompt, the wrong key is in use: do NOT accept it. Check the key path instead.

## 2. Are the apps debuggable

Run for each device and each package: `org.smarttube.stable` and `com.phlox.tvwebbrowser`.

```
for host in 192.0.2.149 192.0.2.58; do
  for pkg in org.smarttube.stable com.phlox.tvwebbrowser; do
    echo "== $host $pkg"
    docker exec -e ADB_VENDOR_KEYS=/run/secrets/adbkey sword adb -s $host:5555 shell "dumpsys package $pkg | grep -m1 'flags=\['"
  done
done
```

## How to read the result

- `ro.debuggable` is `1`, or the `flags=[ ... ]` line of the package contains `DEBUGGABLE`: Android accepts
  `install -r -d`. A rollback works without data loss. "Allow data loss" is not needed.
- `ro.debuggable` is `0` and there is no `DEBUGGABLE` flag: Android refuses the downgrade with
  `INSTALL_FAILED_VERSION_DOWNGRADE`. Expect the data-loss path. A rollback without "Allow data loss" stops and
  changes nothing. With it, the app is uninstalled and installed again, and its data is deleted.
- No output for a package: it is not installed on that device.

## 3. TV Bro downgrade test (one step)

Only with explicit OK. This deletes TV Bro data (bookmarks, settings).

It proves the data-loss path on the real device. Use one device. Pick the one where TV Bro matters less.

1. Open "Roll back" for TV Bro in S.W.O.R.D.
2. Choose one older version and one device. Keep "Block the currently installed version(s)" on.
3. Tick "Allow data loss if Android refuses the downgrade". Start the rollback.
4. Open the run. Expected: `install -d` is refused with `INSTALL_FAILED_VERSION_DOWNGRADE`, then
   `uninstall_pkg:com.phlox.tvwebbrowser` and `install_apk:tvbro` are ok.
5. Check the version on the device:

```
docker exec -e ADB_VENDOR_KEYS=/run/secrets/adbkey sword adb -s 192.0.2.149:5555 shell "dumpsys package com.phlox.tvwebbrowser | grep -m1 versionName"
```

6. Set up bookmarks and settings in TV Bro again. To allow the newer version again, remove it from the blocked
   versions on the apps page.
