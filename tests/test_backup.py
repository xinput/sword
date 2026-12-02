import os
from datetime import datetime
from pathlib import Path

import pytest

from sword.adb import FakeAdb, Result
from sword.backup import BackupData, BackupError, list_backups, oldest_values, parse_backup, write_backup
from sword.state import HOME_CMD

SER = "dev:5555"


def make_adb() -> FakeAdb:
    adb = FakeAdb()
    adb.replies = {
        "getprop ro.product.model": "SHIELD Android TV\n",
        "getprop ro.build.display.id": "9.1.1\n",
        "pm list packages -u": "package:a\npackage:b\npackage:c\n",
        "pm list packages -d": "package:b\n",
        "pm list packages": "package:a\npackage:b\n",
        HOME_CMD: "priority=0 preferredOrder=0\ncom.home/.Main\n",
        "settings list global": "k1=v1\nk2=a=b\n",
        "settings list secure": "s=1\n",
        "settings list system": "",
    }
    return adb


def test_round_trip(tmp_path: Path):
    p = write_backup(make_adb(), SER, "shield", tmp_path, now=datetime(2026, 1, 2, 3, 4, 5))
    assert p == tmp_path / "shield" / "20260102-030405Z.txt"
    text = p.read_text()
    assert text.splitlines()[0] == "# SHIELD Android TV 9.1.1"
    heads = [ln for ln in text.splitlines() if ln.startswith("## ")]
    assert heads == [
        "## pm list packages -u",
        "## pm list packages",
        "## pm list packages -d",
        "## home activity",
        "## settings list global",
        "## settings list secure",
        "## settings list system",
    ]
    b = parse_backup(p)
    assert b == BackupData(
        known=frozenset({"a", "b", "c"}),
        installed=frozenset({"a", "b"}),
        disabled=frozenset({"b"}),
        home="com.home/.Main",
        settings={("global", "k1"): "v1", ("global", "k2"): "a=b", ("secure", "s"): "1"},
    )
    assert list(tmp_path.glob("shield/*.tmp")) == []


def test_default_filename_format(tmp_path: Path):
    p = write_backup(make_adb(), SER, "shield", tmp_path)
    assert p.parent == tmp_path / "shield"
    datetime.strptime(p.stem, "%Y%m%d-%H%M%SZ")
    assert p.suffix == ".txt"


def test_old_format_parses(tmp_path: Path):
    f = tmp_path / "old.txt"
    f.write_text(
        "# SHIELD 9.1\n## pm list packages -u\npackage:a\npackage:b\n## pm list packages -d\npackage:b\n"
        "## home activity\ncom.h/.M\n## settings list global\nx=1\n## settings list secure\n## settings list system\n"
    )
    b = parse_backup(f)
    assert b.installed is None
    assert b.known == {"a", "b"}
    assert b.disabled == {"b"}
    assert b.home == "com.h/.M"
    assert b.settings == {("global", "x"): "1"}


def test_failure_raises_and_leaves_nothing(tmp_path: Path):
    adb = make_adb()
    adb.replies["pm list packages -d"] = Result(False, "", "boom", 1)
    with pytest.raises(BackupError):
        write_backup(adb, SER, "shield", tmp_path)
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


@pytest.mark.parametrize("name", ["a/b", "a\\b", ".hidden", "..", ""])
def test_bad_device_name(tmp_path: Path, name: str):
    with pytest.raises(ValueError):
        write_backup(make_adb(), SER, name, tmp_path)


def _file(d: Path, name: str, body: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_text(body)
    return f


def test_list_backups_newest_first(tmp_path: Path):
    d = tmp_path / "shield"
    for n in ("20260101-000000.txt", "20260301-000000.txt", "20260201-000000.txt"):
        _file(d, n, "")
    _file(d, "notes.md", "")
    assert [p.name for p in list_backups(tmp_path, "shield")] == [
        "20260301-000000.txt",
        "20260201-000000.txt",
        "20260101-000000.txt",
    ]
    assert list_backups(tmp_path, "none") == []


def test_oldest_values(tmp_path: Path):
    d = tmp_path / "shield"
    _file(d, "20260101-000000.txt", "## settings list global\nk=old\n")
    _file(d, "20260201-000000.txt", "## settings list global\nk=new\nj=2\n")
    got = oldest_values(tmp_path, "shield", [("global", "k"), ("global", "j"), ("global", "zz")])
    # j first showed up after the oldest backup (sword set it), so a restore deletes it
    assert got == {("global", "k"): "old", ("global", "j"): None, ("global", "zz"): None}


def test_oldest_values_no_backups(tmp_path: Path):
    assert oldest_values(tmp_path, "x", [("global", "k")]) == {("global", "k"): None}
    assert os.listdir(tmp_path) == []


def test_backup_name_is_utc():
    from datetime import UTC, timedelta, timezone

    from sword.backup import backup_name

    berlin_summer = timezone(timedelta(hours=2))
    assert backup_name(datetime(2026, 7, 1, 12, 0, 0, tzinfo=berlin_summer)) == "20260701-100000Z.txt"
    assert backup_name(datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)) == "20260701-120000Z.txt"
