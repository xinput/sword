# S.W.O.R.D.

Web app that manages Android TV devices over ADB: inspect a device, plan and apply a desired state (apps, settings,
disabled packages), and back up and restore apps and settings. The desired state lives in one YAML file that you
edit in the UI.

There is no built-in login. Run it behind an authenticating reverse proxy (for example Authentik) and do not expose
it to the internet.

## Features (v1)

- Device overview with current state read over ADB.
- Plan and apply: preview every change before it runs, with live progress.
- Backups and restore per device, with retention.
- Scheduled runs (cron expression in the config) and optional ntfy notifications.
- App releases fetched from GitHub, cached for one hour.
- YAML config editor with validation, atomic save and `.bak` copy. A first start creates an empty config.

## Quick start

```
cp docker-compose.example.yml docker-compose.yml
mkdir data
# put your ADB key at ./adbkey (see below)
docker compose up -d
```

Open http://localhost:8000. Health check: `GET /healthz`. A full example config is in
`examples/config.shield.yaml` (also inside the image at `/app/examples`).

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `SWORD_DATA` | `/data` | Data directory. |
| `ADB_KEY_FILE` | `/data/adbkey` | Path to the ADB private key. |
| `NTFY_TOKEN` | unset | ntfy access token. The variable name is configurable with `ntfy.token_env` in the config. |
| `GITHUB_TOKEN` | unset | Optional. Raises the GitHub API rate limit. |
| `SWORD_RETENTION_DAYS` | `180` | Days to keep run history. |
| `SWORD_KEEP_BACKUPS` | `50` | Newest backups to keep per device. The oldest backup is always kept as well: it is the baseline for a restore to the profile's original values. |
| `TZ` | `UTC` | Time zone for schedule times. |

Secrets are read from the environment only. They are never written to the config, the database or the logs.

## Volume layout

```
/data
  config.yaml        desired state
  config.yaml.bak    previous version
  sword.db           run history
  backups/<device>/<YYYYmmdd-HHMMSS>.txt
  cache/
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
- Each device shows one badge: in sync, N drifted, N updates, unreachable or not checked. Drift wins over updates.
  The badge links to the run that wrote the status.
- The runs page hides empty check runs. Use the toggle to show them.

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
