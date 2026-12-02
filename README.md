# S.W.O.R.D.

Web app that manages Android TV devices over ADB: inspect a device, plan and apply a desired state (apps, settings,
disabled packages), and back up and restore apps and settings. The desired state lives in one YAML file that you
edit in the UI.

S.W.O.R.D. has a built-in login with one admin account. For exposure to the internet, put it behind a reverse proxy
with TLS (HTTPS); the proxy is not needed for authentication any more. sword refuses changes sent from other web
sites (CSRF), and answers only the host names in `SWORD_ALLOWED_HOSTS` once that is set. See [Login](#login).

## Features (v1)

- Device overview with current state read over ADB.
- Plan and apply: preview every change before it runs, with live progress.
- Backups and restore per device, with retention.
- Device tools: live view, package explorer and file browser per device (see below).
- Scheduled runs (cron expression in the config) and optional ntfy notifications.
- App updates force-stop the app first; configured runtime permissions are granted and kept.
- App releases fetched from GitHub, cached for one hour.
- Versioned APK cache, blocked app versions and rollback to an older version (see below).
- YAML config editor with validation, atomic save and `.bak` copy. A first start creates an empty config.
- Dark, phone-friendly web UI that installs as an app (PWA, see below).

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

## Quick start

```
cp docker-compose.example.yml docker-compose.yml
mkdir data
# put your ADB key at ./adbkey (see below)
docker compose up -d
```

Open http://localhost:8000. Health check: `GET /healthz`. A full example config is in
`examples/config.shield.yaml` (also inside the image at `/app/examples`).

## Login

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

### Upgrading to the login

An existing install has no account, so after the update it starts unclaimed: every page redirects to `/setup`, and
API calls (including scripts and `curl`) get `401`. After the update, read the setup code (see First start), create
the account, and create an API token for your scripts. Runs that the schedule starts are not affected.

## Environment variables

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

## ADB key and device setup

Mount an ADB private key at `/data/adbkey` (or point `ADB_KEY_FILE` at another path). Accept the key once on each
device: enable "Allow network debugging" (ADB over network, TCP 5555) in the developer options, then confirm the
authorization prompt for this key. The container needs network access to the devices on TCP 5555.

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
