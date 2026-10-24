from pathlib import Path

import pytest

from sword.settings import Settings


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, adb_key_file=tmp_path / "adbkey")
