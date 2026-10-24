from fastapi.testclient import TestClient

from sword.settings import Settings
from sword.web.app import create_app


def test_healthz(tmp_settings: Settings) -> None:
    response = TestClient(create_app(tmp_settings)).get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_create_app_creates_data_dirs(tmp_settings: Settings) -> None:
    create_app(tmp_settings)
    assert tmp_settings.backups_dir.is_dir()
    assert tmp_settings.cache_dir.is_dir()


def test_settings_paths(tmp_settings: Settings) -> None:
    root = tmp_settings.data_dir
    assert tmp_settings.config_path == root / "config.yaml"
    assert tmp_settings.db_path == root / "sword.db"
    assert tmp_settings.backups_dir == root / "backups"
    assert tmp_settings.cache_dir == root / "cache"


def test_settings_env(monkeypatch) -> None:
    monkeypatch.setenv("SWORD_DATA", "/x")
    monkeypatch.setenv("SWORD_RETENTION_DAYS", "7")
    monkeypatch.setenv("ADB_KEY_FILE", "/k")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    s = Settings()
    assert (str(s.data_dir), s.retention_days, str(s.adb_key_file), s.github_token) == ("/x", 7, "/k", "t")
    assert s.keep_backups == 50
