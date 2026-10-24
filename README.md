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
