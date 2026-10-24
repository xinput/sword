# S.W.O.R.D.

Web app that manages Android TV devices over ADB: inspect, back up and restore apps and settings.

## Development

```
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run uvicorn --factory sword.web.app:create_app --reload
```

Configuration comes from the environment: `SWORD_DATA` (default `/data`), `ADB_KEY_FILE`, `GITHUB_TOKEN`,
`SWORD_RETENTION_DAYS`, `SWORD_KEEP_BACKUPS`.
