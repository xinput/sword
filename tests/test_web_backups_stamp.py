from datetime import timedelta, timezone

from sword.web import deps, routes_backups


def test_stamp_shows_local_time(monkeypatch):
    monkeypatch.setattr(deps, "_localzone", lambda: timezone(timedelta(hours=1)))
    assert routes_backups._stamp("20261202-051500Z.txt") == "2026-12-02 06:15:00"
    assert routes_backups._stamp("20261202-051500.txt") == "2026-12-02 05:15:00"  # older names: local already
    assert routes_backups._stamp("notes.txt") == "notes"
