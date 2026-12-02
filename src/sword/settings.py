from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(populate_by_name=True, extra="ignore")

    data_dir: Path = Field(Path("/data"), validation_alias=AliasChoices("data_dir", "SWORD_DATA"))
    adb_key_file: Path = Field(Path("/data/adbkey"), validation_alias=AliasChoices("adb_key_file", "ADB_KEY_FILE"))
    github_token: str | None = Field(None, validation_alias=AliasChoices("github_token", "GITHUB_TOKEN"))
    retention_days: int = Field(180, validation_alias=AliasChoices("retention_days", "SWORD_RETENTION_DAYS"))
    keep_backups: int = Field(50, validation_alias=AliasChoices("keep_backups", "SWORD_KEEP_BACKUPS"))
    # Host names the web UI answers to (comma-separated, `.example.com` includes subdomains). `*` answers any
    # name, which leaves sword open to DNS rebinding; see sword.web.guard.
    allowed_hosts: str = Field("*", validation_alias=AliasChoices("allowed_hosts", "SWORD_ALLOWED_HOSTS"))
    # Secure flag of the session cookie: `auto` sets it when the request scheme is https, `true` always.
    secure_cookies: Literal["auto", "true"] = Field(
        "auto", validation_alias=AliasChoices("secure_cookies", "SWORD_SECURE_COOKIES")
    )

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.yaml"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "sword.db"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"
