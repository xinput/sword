# S.W.O.R.D.

S.W.O.R.D. is a self-hosted web app that keeps a fleet of Android TV devices (NVIDIA Shield, Chromecast with Google
TV and other Android TV boxes) in the state you want, over ADB on your network: which apps are installed and kept up
to date, which preinstalled apps are disabled, which settings, keyboard and launcher are set.

*Describe your TVs once. Plan, apply, check, roll back.*

![Overview with two TVs, drift badges and recent runs](docs/screenshots/overview.png)

## Why

Android TV boxes drift. A firmware update re-enables the bloat you disabled, a sideloaded app needs updating by hand
on every box, the keyboard switches back, the launcher you picked loses to the stock one. Fixing that over `adb shell`
on three TVs, again after every update, gets old.

S.W.O.R.D. keeps the desired state in one YAML file, organised in profiles that devices share. It reads each device,
shows exactly what it would change, and changes only that, with a backup first and live progress. A schedule applies
the profile weekly, drift checks tell you (optionally through ntfy) when a device no longer matches, and sideloaded
apps are updated from GitHub releases or a URL, with rollback to an older version when a release breaks something.

It grew out of a shell script for a few NVIDIA Shields and still reads that script's backups.

## Screenshots

The screenshots use two simulated NVIDIA Shields fed with recorded device output; the
[Screenshots workflow](.github/workflows/screenshots.yml) makes them.

| | |
|---|---|
| ![Device page with what Apply would change](docs/screenshots/device.png) | ![Plan run with every step before and after](docs/screenshots/run.png) |
| ![Live view: foreground app, RAM, network, storage and temperatures](docs/screenshots/live.png) | ![Package explorer of a device](docs/screenshots/packages.png) |
| ![Debloat tab of a profile: keep, disable or remove per package](docs/screenshots/debloat.png) | ![App catalog with sources, versions and rollback](docs/screenshots/apps.png) |
| ![Activity with the runs of all devices](docs/screenshots/activity.png) | ![System: schedule, drift checks and ntfy](docs/screenshots/system.png) |

On a phone, S.W.O.R.D. installs as an app with a bottom tab bar:

<p align="center">
  <img src="docs/screenshots/mobile-overview.png" alt="Overview on a phone" width="250">
  <img src="docs/screenshots/mobile-device.png" alt="Device page on a phone" width="250">
  <img src="docs/screenshots/mobile-run.png" alt="Run page on a phone" width="250">
</p>

## Features

- **Profiles:** apps to install, packages to disable or uninstall, Android settings (`global`, `secure`, `system`),
  keyboard and launcher. Child profiles change a shared profile without copying it.
- **Plan and apply:** a preview of every step before anything runs, live progress, a backup of the device before the
  first change, and restore from any backup.
- **Sideloaded apps:** latest release from GitHub (asset patterns per ABI, archives supported) or a direct URL, a
  versioned APK cache, blocked versions and rollback. Runtime permissions are granted and kept; a running app is
  force-stopped before it is updated, so it cannot lose its settings mid-write.
- **Schedules and drift checks:** a cron schedule for applies, a separate one for read-only checks, and ntfy messages
  for drift, updates and unreachable devices.
- **Device tools:** a live view (foreground app, RAM, storage, Wi-Fi, temperatures), a package explorer with launch,
  force-stop and debloat choices, and a file browser for `/sdcard` with upload and download.
- **Config editor:** forms for profiles, apps and devices, plus import and export of the YAML file. Every save is
  validated, atomic and keeps a `.bak` copy.
- **Login:** one admin account, claimed on first start with a one-time code; API token for scripts; CSRF and
  DNS-rebinding protection.
- **Installable web app:** dark, phone-friendly UI that installs on a phone or desktop (PWA).
- **Docker:** one container, images for `amd64` and `arm64`.

## Self-hosting with Docker Compose

You need:

- a machine with Docker and Docker Compose on the same network as the TVs (a Raspberry Pi 4/5 works);
- network access from that machine to each TV on TCP port 5555;
- Android TV devices with developer options turned on (see step 4).

### 1. Create an ADB key

S.W.O.R.D. talks to the TVs with an ADB key pair, and each TV is told once to trust that key. Use a key of its own,
not the one on your laptop:

```bash
mkdir sword && cd sword
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/k" --entrypoint adb \
  ghcr.io/xinput/sword:latest keygen /k/adbkey
chmod 600 adbkey
```

This writes `adbkey` and `adbkey.pub`. If you already have the Android platform tools, `adb keygen adbkey` does the
same. Keep `adbkey` private: anyone with it can control every TV that trusts it.

### 2. Start S.W.O.R.D.

```bash
curl -o docker-compose.yml https://raw.githubusercontent.com/xinput/sword/main/docker-compose.example.yml
mkdir data && sudo chown 1000:1000 data adbkey
docker compose up -d
```

The container runs as uid/gid 1000, so `./data` must be writable for it and `adbkey` readable. Before the first start,
edit `docker-compose.yml`:

- `TZ`: your time zone (for example `America/New_York`). Schedules run in it.
- `SWORD_ALLOWED_HOSTS`: every host name or IP address you open S.W.O.R.D. with, for example
  `sword.example.com,192.168.1.10,localhost`. Requests for any other host name are refused, which blocks DNS
  rebinding attacks from web pages you visit.

### 3. Claim your install

Open `http://<your-host>:8000`. A new install has no account yet, so every page goes to the setup page, which asks
for a one-time setup code. Read it from the log:

```bash
docker logs sword 2>&1 | grep "setup code"
```

<img src="docs/screenshots/setup.png" alt="Setup page asking for the one-time code" width="560">

Enter the code, pick a username and a password of at least 12 characters, and you are logged in. The code only
works once. It proves that you control the host, so nobody else on your network can claim the install first.

### 4. Pair the TVs

On each TV:

1. Settings › Device Preferences › About: select **Build** seven times to turn on developer options.
2. Settings › Device Preferences › Developer options: turn on **Network debugging** (on some models **USB
   debugging** plus **ADB over network**). Note the TV's IP address; give it a fixed DHCP lease in your router.
3. In S.W.O.R.D., open **Devices**, add the TV with its name, IP address and a profile.
4. Run **Check** on the device. The TV shows "Allow network debugging?" with the key's fingerprint: tick **Always
   allow from this computer** and confirm.

Once a device answers, its page shows live data and what Apply would change.

### 5. First steps

1. **Start from the example:** `examples/config.shield.yaml` (also inside the image at `/app/examples/`) is a full
   configuration for NVIDIA Shields: debloat list, protected packages, SmartTube, a keyboard and a launcher. Import it
   under System › Export and import, then edit devices, profiles and apps in the UI. Or build a profile from scratch
   under Profiles.
2. **Plan, then apply:** **Plan** on a device lists every step and changes nothing. **Apply** runs the steps,
   after a backup. The run page shows each step live.
3. **Schedule it:** System › Schedule takes a cron expression for applies (for example `0 4 * * 0`, Sundays at
   04:00) and one for read-only drift checks.
4. **Get notified:** System › Notifications takes an [ntfy](https://ntfy.sh) topic URL. Put the token in the
   environment as `NTFY_TOKEN`, never in the config.
5. **Scripts:** System › Account creates an API token for `curl` and automation. See
   [Login in detail](#login-in-detail).

### Behind a reverse proxy (recommended for HTTPS)

S.W.O.R.D. works over plain HTTP on your LAN. Installing it as an app on a phone needs HTTPS, and anything reachable
from the internet should have it. With Caddy:

```text
sword.example.com {
    reverse_proxy localhost:8000
}
```

Then set in `docker-compose.yml`:

- `SWORD_ALLOWED_HOSTS` to include `sword.example.com`;
- `FORWARDED_ALLOW_IPS` to the proxy's address as seen from the container, so the failed-login limit counts the real
  client address. Never `*` while port 8000 is also reachable directly: clients could then pick their own address.
- `SWORD_SECURE_COOKIES: "true"` if the proxy talks plain HTTP to S.W.O.R.D.

S.W.O.R.D. must be served at the root of its host name (`https://sword.example.com/`), not under a sub-path.

### Update

```bash
docker compose pull && docker compose up -d
```

The database and cache update themselves on start. Release notes are on the
[releases page](https://github.com/xinput/sword/releases).

### Back up

Everything lives in `./data`: `config.yaml` (and its `.bak`), `sword.db` (run history, account and sessions),
`backups/` (one file per device state) and `cache/` (downloaded APKs, safe to lose). Stop the container and copy the
folder, or copy `config.yaml` and `backups/` while it runs. System › Export downloads `config.yaml` too. Back up
`adbkey` separately: without it, every TV has to trust a new key.

### Environment variables

The defaults work for a home install. Secrets are read from the environment only; they are never written to the
config, the database or the logs.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SWORD_DATA` | `/data` | Data directory. |
| `ADB_KEY_FILE` | `/data/adbkey` | Path to the ADB private key. |
| `NTFY_TOKEN` | unset | ntfy access token. The variable name is configurable with `ntfy.token_env` in the config; it must start with `NTFY_`, so the config cannot point it at another secret such as `GITHUB_TOKEN`. |
| `GITHUB_TOKEN` | unset | Optional. Raises the GitHub API rate limit. |
| `SWORD_RETENTION_DAYS` | `180` | Days to keep run history. |
| `SWORD_KEEP_BACKUPS` | `50` | Newest backups to keep per device. The oldest backup is always kept as well: it is the baseline for a restore to the profile's original values. |
| `SWORD_ALLOWED_HOSTS` | `*` | Host names the web UI answers to, comma-separated, for example `sword.example.com,192.168.1.10`. A name starting with `.` also allows its subdomains. Set it: with `*`, a web page can reach sword through DNS rebinding. |
| `SWORD_SECURE_COOKIES` | `auto` | `auto` sets the `Secure` flag on the session cookie when the request is HTTPS. `true` always sets it (use it behind a proxy that hides HTTPS from sword). |
| `FORWARDED_ALLOW_IPS` | uvicorn default (`127.0.0.1`) | Proxy addresses whose `X-Forwarded-For` uvicorn trusts, so the login limit counts the real client IP. Not a sword variable. Never `*` while the port is also reachable directly. |
| `TZ` | `UTC` | Time zone for schedule times. |

Secrets are read from the environment only. They are never written to the config, the database or the logs.

### Troubleshooting

- **The device stays "unreachable":** check from the host with `nc -zv <tv-ip> 5555`. Network debugging turns itself
  off after some firmware updates, and a TV that changed its IP address needs a fixed lease.
- **"unauthorized" or no prompt on the TV:** the TV has not accepted the key yet. Wake the TV, run Check again and
  confirm the prompt with "Always allow". If you replaced `adbkey`, revoke the old authorizations under Developer
  options › Revoke debugging authorizations and confirm again.
- **`400 unknown host; add it to SWORD_ALLOWED_HOSTS`:** the address in your browser is not in
  `SWORD_ALLOWED_HOSTS`. Add it (host name or IP, without port) and restart.
- **`403 cross-site request refused`:** a form was sent from another site, or a browser extension rewrote the request.
  Open S.W.O.R.D. directly and try again.
- **Lost the setup code or the password:** `docker exec -it sword python -m sword.auth set-password`. It works without
  a running server, creates the account if none exists, and ends all sessions.
- **The container restarts or cannot write:** `docker logs sword`. Most often `./data` is not owned by uid 1000.
- **"Too many attempts. Try again in N seconds." on the login page:** five failed logins from your address; wait up to 30 seconds. Behind a proxy
  without `FORWARDED_ALLOW_IPS`, everyone shares the proxy's address.

## Reference

## Web UI

The sidebar (on a phone: the bottom bar with Overview, Devices, Activity and More) has these sections:

| Section | What it shows |
|---|---|
| **Overview** (`/`) | One card per device: status, live facts, why it drifted, Check / Plan / Apply. Recent activity and profile counts. |
| **Devices** | The device list. A device has the tabs Overview (what Apply would change, live tiles, facts), Live, Packages, Files, History and Settings (edit, room, remove). |
| **Profiles** | A profile has the tabs Debloat, Apps, Settings and Keyboard & launcher. |
| **Apps** | App catalog, sources, rollback and blocked versions. |
| **Activity** | Runs and logs of all devices, with filters. |
| **Backups** | Saved device states and restore. |
| **System** | Schedule, drift checks, ntfy, protected packages, temporary keyboards, import and export. |

Plan steps show in plain words (for example "Set keyboard to LeanKey"); the action code stays visible on the run
page. Old addresses redirect to the new ones, so bookmarks keep working: `/runs` → `/activity`, `/logs` →
`/activity/logs`, `/config` → `/system`, `/debloat?profile=X` → `/profiles/X/debloat`, `/settings?profile=X` →
`/profiles/X/settings`, `/devices/<name>/dashboard` → `/devices/<name>/live`.

### Install as an app (PWA)

Open S.W.O.R.D. over HTTPS (for example through the reverse proxy at `https://sword.example.com`) and choose
"Install" or "Add to Home Screen" in the browser. Browsers only offer this over HTTPS, so a plain
`http://<host>:8015` address works as a web page but does not install. The service worker caches only the app shell
(styles, scripts, fonts, icons and an offline page), never device pages, run streams or downloads. A new release takes
over on the next load.

The icons in `src/sword/web/static/icons/` are generated from `assets/sword-logo.png` and committed. After a logo
change, run `uv run --with pillow python scripts/make_icons.py`. Fonts (Inter, Space Grotesk, JetBrains Mono) are
self-hosted under the SIL Open Font License (`src/sword/web/static/fonts/OFL.txt`).

## Login in detail

sword has one admin account. Everything except the login pages, `/healthz`, the static files under `/static/` and the PWA files needs a session.

**First start.** A new install has no account. sword writes a one-time setup code to the container log (a WARNING
line) and to `/data/setup-code`. Open the web UI, enter the code, and choose a username and a password of at least 12
characters. The code is deleted when the account exists. A restart before that makes a new code. Why a code: whoever
reaches a new public install first would otherwise own it.

```
docker logs sword 2>&1 | grep "setup code"
docker exec sword cat /data/setup-code
```

**Sessions.** A login lasts 30 days and each use extends it. The cookie is `HttpOnly` and `SameSite=Lax`, and it is
`Secure` on HTTPS (see `SWORD_SECURE_COOKIES`). "Log out" is in the sidebar (on a phone: More). The System page
changes the password and ends other sessions.

**Failed logins.** After 5 failures in 15 minutes from one IP address, that address gets one attempt per 30 seconds.
sword never locks the account.

**API token.** For scripts: the System page has "Create API token". The token is shown once. Send it as a header:

```
curl -H "Authorization: Bearer <token>" http://localhost:8000/config/export
```

It gives the same access as a session, except for the account routes (password, other sessions, the token itself),
which need a login. A password change on the System page keeps the token. "Revoke" removes it.

**Forgot the password.** Run this on the host. It needs no running server, ends all sessions and revokes the API token:

```
docker exec -it sword python -m sword.auth set-password              # asks twice; creates the admin if none exists
docker exec sword python -m sword.auth set-password --random         # prints a generated password
docker exec -it sword python -m sword.auth set-password --username NAME
docker exec sword python -m sword.auth logout-all                    # ends all sessions and revokes the token, keeps the password
```

**Behind a reverse proxy.** sword sees the proxy's address as the client, so the failed-login count is shared by
everyone. Set `FORWARDED_ALLOW_IPS` to the proxy's address (uvicorn then trusts its `X-Forwarded-For`), and sword uses
the real client address. Do not set `FORWARDED_ALLOW_IPS=*` when the port is also reachable directly: any client can
then send a forged `X-Forwarded-For` and pick its own address. Set `SWORD_ALLOWED_HOSTS` too. If sword is served over
HTTPS through a proxy that talks plain HTTP to it, set `SWORD_SECURE_COOKIES=true`.

### Upgrading from a version without login

An existing install has no account, so after the update it starts unclaimed: every page redirects to `/setup`, and
API calls (including scripts and `curl`) get `401`. After the update, read the setup code (see First start), create
the account, and create an API token for your scripts. Runs that the schedule starts are not affected.

## Volume layout

```
/data
  config.yaml        desired state
  config.yaml.bak    previous version
  sword.db           run history
  backups/<device>/<YYYYmmdd-HHMMSS>.txt
  cache/apk/<app>/<version>__<abi>.apk   cached APKs, with an index.json per app
  adbkey             ADB private key (mount read-only)
```

The container runs as uid/gid 1000. Make `./data` writable for that user.

## Child profiles

A profile can extend another profile, so a device can differ from a shared profile without a full copy. A profile
without `extends` is a base profile and uses plain lists. A profile with `extends` is a child profile.

```yaml
profiles:
  workshop:
    extends: shield
    apps:      {add: [kodi], remove: [plezy]}
    disable:   {add: [com.example.app], remove: [com.google.android.katniss]}
    uninstall: {add: [], remove: []}
    settings:
      set:    [{ns: global, key: window_animation_scale, value: "1"}]
      remove: [{ns: global, key: default_dns_server}]
    keyboard: null
    launcher: null
```

Rules:

- `extends` must name a base profile. A child cannot extend another child.
- A child uses only the delta forms. `apps`, `disable` and `uninstall` take `{add: [...], remove: [...]}`.
  `settings` takes `{set: [...], remove: [{ns, key}]}`. Every key is optional.
- A base profile with a delta form, or a child with a plain list, is an error.
- A `remove` entry must exist in the parent. An `add` entry must not exist in the parent. An item cannot be in both.
- `settings.set` replaces a parent setting with the same `ns` and `key`, or adds a new one.
- Order: parent items, minus `remove`, then `add`.
- `keyboard` and `launcher` have three states. Omit the key to inherit the parent's value. Set `null` for none.
  Set a value to override.
- All normal checks run on the resolved profile. Errors name the child.

In the UI, open a profile to see the resolved result. A child marks each row as inherited, added, removed or
overridden. Edits on a child write deltas. Use "Copy" on the profile page to copy a profile. "Independent" writes a
full copy. "Extends" writes an empty child of a base profile. You cannot delete a base profile while a child extends
it.

## Drift checks

A check reads the device and runs the planner, but changes nothing and writes no backup. Anything the plan would
change is drift. A newer app version for an installed app is an update, not drift.

```yaml
schedule: "0 4 * * 0"            # apply
drift_schedule: "0 */6 * * *"    # check only; empty or missing = no checks
notify_updates: false            # default false
```

- `drift_schedule` is a cron expression. Without it, no scheduled checks run. "Check now" on the device page checks
  one device at any time.
- A check skips a device that another run is using.
- "What Apply would change" on the device page comes from the newest plan or check. An apply, restore or
  rollback retires it: its steps are no longer what is left to do, so the panel falls back to the last check's
  findings until the device is read again. A run that never reached the device leaves the plan in place.
- Each device shows one badge: in sync, N drifted, N updates, unreachable or not checked. Drift wins over updates.
  The badge links to the run that wrote the status.
- The runs page hides empty check runs. Use the toggle to show them.
- Some keyboards are only temporary. Android switches to the Google TV remote's input bridge when someone types on
  the TV from a phone, and it often stays active. While a keyboard from `temporary_imes` is active, the switch back
  to the profile keyboard is not drift: the device stays in sync, no message is sent, and the device page shows a
  note. Plans and applies still switch back. Default list, written only when you change it; `[]` turns this off:

  ```yaml
  temporary_imes:
    - com.google.android.tv.remote.service/.ImeBridgeService
  ```

ntfy messages (needs `ntfy` in the config) are sent from checks and from the re-plan after a scheduled apply. Manual
plans send nothing. Each message goes out once per change:

| Event | Message | Priority |
| --- | --- | --- |
| New or changed drift | `<device>: N drifted` with up to 5 steps | default |
| Drift gone after a drift message | `<device>: back in sync` | low |
| New or changed updates, with `notify_updates: true` | `<device>: N updates` | low |
| Device becomes unreachable | `<device>: unreachable` | default |
| Device is reachable again | `<device>: reachable again` | low |

A failed send is retried on the next check.

## App updates and permissions

### The app is force-stopped before an update

An `adb install -r` of a running app kills its process. Apps that write their settings to plain files without a
temp file (SmartTube is one: account and settings blobs under `files/global_prefs/`) can be killed in the middle
of a write and come up with empty files, so the settings are back to default and the account is gone.

S.W.O.R.D. therefore runs `am force-stop <package>` right before it installs over an installed app. A fresh
install does not force-stop anything, and a force-stop that fails never fails the install: the step stays `ok`
and its output names the failure.

### Granted permissions (`permissions`)

Runtime permissions that an app needs are not granted by a sideloaded install. List them per app and S.W.O.R.D.
grants them with `pm grant` and keeps them granted:

```yaml
apps:
  smarttube:
    name: SmartTube
    package: org.smarttube.stable
    source:
      github: yuliskov/SmartTube
      assets: ["_stable_.*_{abi}\\.apk$", "_stable_.*_universal\\.apk$"]
    permissions:
      - android.permission.READ_EXTERNAL_STORAGE
      - android.permission.WRITE_EXTERNAL_STORAGE
```

- The plan reads the granted permissions from `dumpsys package <package>` and adds one `Grant <permission>` step
  per permission that is missing. Nothing is planned when they are all granted.
- A grant that follows an install in the same run waits for that install.
- `pm grant` fails for a permission the app does not request, or that is not a runtime permission. Only that step
  fails; the rest of the run goes on.
- The entries must be permission names (`android.permission.X`, or an app's own `org.example.app.X`). Duplicates
  are config errors.
- The app form has no field for them: edit them in the config editor. An edit in the form keeps them.

## Rollback and blocked versions

### Blocked versions (`skip`)

An app can list versions that must never be installed. Use the APK's version name (`versionName`), exactly as the
apps page and the plan show it. A GitHub release tag is not compared.

```yaml
apps:
  tvbro:
    name: TV Bro
    package: com.phlox.tvwebbrowser
    source:
      github: truefedex/tv-bro
      assets: ["generic-geckoExcluded\\.apk$"]
    skip: ["1.2.3"]
```

- A blocked version is never installed, neither by apply nor by rollback. A rollback whose downloaded APK turns
  out to be a blocked version is refused before any install.
- For an app that is not installed, the planner installs the newest version that is not blocked instead.
- If the newest release is blocked, an installed app stays where it is. The plan shows a warning:
  `<app> <version> skipped (blocked), staying on <current>`. If every known version is blocked and the app is not
  installed, the warning is `<app>: every known version is blocked`.
- `skip` is not allowed on Play Store apps. Duplicate or empty entries are config errors.
- The apps page lists the blocked versions of each app. Remove one there to unblock it.

### APK cache

Every APK that is downloaded or installed is kept in `cache/apk/<app>/<version>__<abi>.apk`. An `index.json` per app
holds the source URL, checksum and download time. The index is only derived data: S.W.O.R.D. rebuilds it from the
files if it is missing or broken. A cached file is checked against its checksum before use. A file that fails is
deleted.

- The daily job (03:30) keeps the 3 newest versions per app in this versioned cache and deletes the rest.
- It never deletes the version that a device runs now (from the latest snapshot of each device), nor the newest
  version that is not blocked. So more than 3 versions can stay.
- Once, at the first start of v2, the flat v1 cache files (`cache/apk/<hash>.apk`) are moved into this layout.
  Files that match no app in the config, or cannot be read, are dropped. The marker `cache/apk/.v1-migrated` records
  that this is done. While `config.yaml` is invalid the migration waits.
- Downloads land first in a staging file `cache/apk/<sha>.apk` (named after the URL) and are copied into the
  versioned cache. The staging files are kept separately: the 3-version limit does not apply to them, and the daily
  job does not delete them.

### GitHub release history

For a GitHub app, S.W.O.R.D. lists the last 15 releases (drafts left out) that have an asset for the device's ABI.
The list is cached for one hour, like the latest release. Pre-releases are listed and marked, but they are never
picked from GitHub automatically. A pre-release that is already in the cache (from a manual rollback) is a cached
version like any other: if the latest release is blocked and the app is missing on a device, the planner takes the
newest unblocked cached version, and that can be such a pre-release.

### Roll back an app

Open "Roll back" on the apps page. Play Store apps have no such link.

1. Pick the target version. Cached versions come first, then history releases that are not cached yet. Blocked
   versions are not offered. If GitHub is not reachable, only cached versions are shown.
2. Pick the devices. Preselected are the devices whose profile has the app and that have it installed. The
   versions installed on these devices are not offered as a target. A device without the app is refused: there is
   nothing to roll back, and an apply installs it.
3. "Block the currently installed version(s)" is on by default. It adds the installed version of each chosen device
   to `skip`, so the next apply does not undo the rollback. Turn it off to roll back once only.
4. "Allow data loss" is off by default. See below.

One run starts per device. Only manual rollbacks exist, a schedule never rolls back. With ntfy configured, one
summary goes out for the whole batch.

A rollback is refused, before any change, when the app:

- is a Play Store app,
- is protected (including `com.nvidia.ota`),
- is a system package on the device,
- already runs the target version,
- is not installed on the device, or
- turns out to be a blocked version after the download (refused before any install).

The run takes a backup first. Then it installs the target with `adb install -r -d`. This works without data loss
only if Android allows the downgrade (for example a debuggable build). If Android answers
`INSTALL_FAILED_VERSION_DOWNGRADE`, the run stops with an explanation and nothing is removed.

With "Allow data loss" on, and only for that error, the run uninstalls the app and installs the target again. The
app's data is deleted: settings, logins, bookmarks. Any other install error (signature, storage, offline) never
leads to an uninstall. If the reinstall fails, the app stays uninstalled and the next apply installs the newest
unblocked version. If the uninstall result could not be read, the message says the app "may now be uninstalled".

If the app is the profile's launcher, the stock launcher is enabled again before the uninstall, so the TV always
has a home screen. The next apply disables it again. After the rollback, the keyboard (IME) and launcher (HOME) are
set again when the app is the profile's keyboard or launcher.

To see on a real device which path to expect, follow `docs/rollback-device-check.md`.

## Device tools

Open a device and use the tabs Live, Packages and Files. They read the device live over ADB. Each page opens at
once and loads its data after that. If the device is offline, a banner shows the reason. The Live tab also shows
the age of the latest snapshot.

- **Live** shows screen state, foreground app, uptime, RAM, network, Wi-Fi, storage and CPU/GPU temperatures. It
  refreshes every 10 seconds. A value the device does not report shows "unavailable".
- **Packages** lists every package with its kind (user or system) and state (enabled, disabled or removed). Search by
  package or app name and filter by status. A package page shows version, install times, paths, permissions and
  launcher activities. It has "Launch" and "Force-stop" buttons (force-stop asks first). It also has a choice
  keep, disable or uninstall, which is saved to the device's profile in `config.yaml`, not to the device.
  Protected packages and the current keyboard and launcher cannot be force-stopped, disabled or uninstalled. The
  keyboard and launcher apps of the profile cannot be set to disable or uninstall either. If the device reports
  neither its current keyboard nor its current launcher, force-stop is refused.
- **Files** browses `/sdcard` and nothing else. You can open a text file, download a file, upload a file (with an
  option to replace an existing file), create a folder, rename, move and delete. Delete asks first.

### Writes

Launch, force-stop and every Files change are device writes. Rules:

- A write never waits for the device lock. While a plan, apply, check or backup holds it, the write is refused with
  `409` ("a run is active on <device>"). Reads take no lock.
- A write on an offline device is refused with `503`.
- Each write that was tried on the device adds a line to Logs: `audit <action> <target>: ok`, or the error. A
  write on an offline device is audited with the reason. A refused write is not audited: a bad name or path
  (`400`), a missing file or folder (`404`), a name that exists (`409`) or a busy device lock (`409`).
- Rename and move use `mv -n` and never overwrite. Upload replaces a file only with the option set, and never a
  folder or a link.
- Every path is resolved on the device first. A symlink below `/sdcard` that leads outside it is shown but not
  opened, and a write never follows it. Deleting a link removes the link, not its target.

### Limits

- Upload and download: 2 GiB each (`413` above).
- The file viewer shows a file up to 1 MiB as text. A larger file, or one that is not UTF-8, is offered as a download.
- A file or folder name is at most 255 bytes. It cannot be empty, `.` or `..`, and cannot contain `/`, NUL or line breaks.
- `/sdcard` itself cannot be renamed, moved or deleted.

### Refresh the test fixtures

The parsers are tested against real output from a Shield. To capture new output, run on the host that runs the
`sword` container:

```
scripts/capture-devtools-fixtures.sh <host> [port] [outdir]
```

The default port is 5555 and the default folder is `./fixtures`. The script runs every command with
`docker exec -e ADB_VENDOR_KEYS=$ADB_KEY_FILE sword adb ...` and writes one file per command to
`<outdir>/<model>/<name>.txt`, where the model comes from `ro.product.device` (`darcy`, `mdarcy`). `ADB_KEY_FILE` is
the key path inside the container and defaults to `/run/secrets/adbkey`. If you mount the key at `/data/adbkey` (as
in `docker-compose.example.yml`), run `ADB_KEY_FILE=/data/adbkey scripts/capture-devtools-fixtures.sh <host>`.
The script only reads. The TV must already trust the key. The script never confirms an authorization prompt: if the
TV shows one, it stops. A command that fails prints a warning and the script goes on. Check the files for private
data (SSID, MAC addresses, file names) before you commit them. A test checks that the script runs the same
dashboard, package and file commands as the code.

## Moving from shield.sh

Copy the old `shield.sh` backups (`~/shield-backups/<ip>-<ts>.txt`) into `backups/<device>/` and rename each one to
`YYYYmmdd-HHMMSS.txt` with its own timestamp, for example:

```
mkdir -p data/backups/Lounge
cp ~/shield-backups/192.0.2.10-20250301-101500.txt data/backups/Lounge/20250301-101500.txt
```

S.W.O.R.D. reads the old backup format. The oldest file per device becomes the baseline for "restore to profile"
(the values before the first change) and is never removed by retention. Do this before the first run, so the
baseline is the stock state and not the first S.W.O.R.D. backup.

## Development

```
uv sync
uv run pytest
uv run pytest -m e2e   # needs: uv run playwright install chromium
uv run ruff check . && uv run ruff format --check .
uv run uvicorn --factory sword.web.app:create_app --reload
```

Releases are automatic: after a merge to `main` passes CI, the Release workflow bumps the patch version, tags it and
dispatches the image build. Never bump the version by hand.

## Credits and license

S.W.O.R.D. is free software under the [GNU General Public License v3.0](LICENSE) or later.

- The Shield debloat and protected-package lists in `examples/` build on
  [CleanYourTV](https://github.com/Gathin23/cleanyourtv) (MIT).
- Fonts: Inter, Space Grotesk and JetBrains Mono, self-hosted under the SIL Open Font License
  (`src/sword/web/static/fonts/OFL.txt`).
- [htmx](https://htmx.org) (BSD-2-Clause) is bundled in `src/sword/web/static/`.
