from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text

from sword.db import (
    AuthSession,
    BackupRow,
    DeviceStatus,
    LogRow,
    Run,
    Snapshot,
    StepRow,
    abort_running,
    init_db,
    retention,
)


@pytest.fixture
def sm(tmp_path: Path):
    maker = init_db(tmp_path / "sword.db")
    yield maker
    maker.kw["bind"].dispose()


def _now() -> datetime:
    return datetime.now(UTC)


def test_create_and_query(sm, tmp_path: Path):
    with sm() as s:
        run = Run(trigger="manual", kind="apply", device="tv", status="running")
        run.steps.append(StepRow(seq=0, step_id="s1", action="set_ime", target="x/.Ime", status="planned"))
        s.add(run)
        s.add(Snapshot(device="tv", model="m", packages={"a": True}, app_versions={"a": "1"}, settings={"k": "v"}))
        s.add(LogRow(level="INFO", message="hi", run_id=None))
        s.commit()
        got = s.scalars(select(Run)).one()
        assert got.id is not None and got.started_at is not None
        assert got.steps[0].step_id == "s1"
        assert s.scalars(select(Snapshot)).one().packages == {"a": True}
        assert s.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert s.execute(text("PRAGMA journal_mode")).scalar() == "wal"


def test_abort_running(sm, tmp_path: Path):
    with sm() as s:
        s.add_all(
            [
                Run(trigger="manual", kind="apply", device="a", status="running"),
                Run(trigger="manual", kind="apply", device="b", status="ok"),
            ]
        )
        s.commit()
        assert abort_running(s) == 1
        a, b = s.scalars(select(Run).order_by(Run.id)).all()
        assert a.status == "aborted" and a.finished_at is not None
        assert b.status == "ok"


def test_retention_rows(sm, tmp_path: Path):
    old = _now() - timedelta(days=200)
    with sm() as s:
        r_old = Run(trigger="schedule", kind="apply", device="tv", status="ok", started_at=old)
        r_old.steps.append(StepRow(seq=0, step_id="s", action="a", target="t", status="ok"))
        r_new = Run(trigger="schedule", kind="apply", device="tv", status="ok")
        s.add_all([r_old, r_new])
        s.add_all([LogRow(ts=old, level="INFO", message="old"), LogRow(level="INFO", message="new")])
        s.add_all([Snapshot(device="tv", taken_at=old), Snapshot(device="tv")])
        s.commit()
        retention(s, tmp_path / "backups", days=180, keep_backups=50)
        assert [r.id for r in s.scalars(select(Run))] == [r_new.id]
        assert s.scalars(select(StepRow)).all() == []
        assert [x.message for x in s.scalars(select(LogRow))] == ["new"]
        assert len(s.scalars(select(Snapshot)).all()) == 1


def test_retention_backups(sm, tmp_path: Path):
    bdir = tmp_path / "backups"
    names = [f"20260101-00000{i}.txt" for i in range(5)]
    for dev in ("tv", "other"):
        (bdir / dev).mkdir(parents=True)
        for n in names:
            (bdir / dev / n).write_text("x")
    (bdir / "tv" / "notes.md").write_text("keep")
    with sm() as s:
        for n in names:
            s.add(BackupRow(device="tv", path=str(bdir / "tv" / n)))
        s.commit()
        retention(s, bdir, days=180, keep_backups=2)
        # the oldest backup is the baseline of profile restores: always kept on top of the newest keep_backups
        assert sorted(p.name for p in (bdir / "tv").iterdir()) == [
            "20260101-000000.txt",
            "20260101-000003.txt",
            "20260101-000004.txt",
            "notes.md",
        ]
        assert len(list((bdir / "other").iterdir())) == 3
        assert sorted(r.path for r in s.scalars(select(BackupRow))) == [
            str(bdir / "tv" / "20260101-000000.txt"),
            str(bdir / "tv" / "20260101-000003.txt"),
            str(bdir / "tv" / "20260101-000004.txt"),
        ]


def test_retention_missing_backups_dir(sm, tmp_path: Path):
    with sm() as s:
        retention(s, tmp_path / "nope", days=1, keep_backups=1)


def test_retention_skips_symlinks(sm, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    for i in range(3):
        (outside / f"20260101-00000{i}.txt").write_text("x")
    bdir = tmp_path / "backups"
    (bdir / "real").mkdir(parents=True)
    (bdir / "linked").symlink_to(outside, target_is_directory=True)
    target = outside / "20260101-000000.txt"
    (bdir / "real" / "20260101-000001.txt").symlink_to(target)
    (bdir / "real" / "20260101-000002.txt").write_text("x")  # oldest real file: the kept baseline
    (bdir / "real" / "20260101-000003.txt").write_text("x")
    with sm() as s:
        retention(s, bdir, days=180, keep_backups=0)
    assert len(list(outside.iterdir())) == 3
    assert (bdir / "real" / "20260101-000001.txt").is_symlink()
    assert (bdir / "real" / "20260101-000002.txt").exists()
    assert not (bdir / "real" / "20260101-000003.txt").exists()


def test_retention_keeps_oldest_backup_and_its_row(sm, tmp_path: Path):
    bdir = tmp_path / "backups"
    (bdir / "tv").mkdir(parents=True)
    names = [f"2026010{i}-000000.txt" for i in range(1, 4)]
    old = _now() - timedelta(days=400)
    with sm() as s:
        run = Run(trigger="manual", kind="backup", device="tv", status="ok", started_at=old)
        s.add(run)
        s.commit()
        for n in names:
            (bdir / "tv" / n).write_text("x")
            s.add(BackupRow(device="tv", path=str(bdir / "tv" / n), run_id=run.id if n == names[0] else None))
        s.commit()
        retention(s, bdir, days=180, keep_backups=1)
        assert sorted(p.name for p in (bdir / "tv").iterdir()) == [names[0], names[2]]
        rows = {r.path: r for r in s.scalars(select(BackupRow))}
        assert sorted(rows) == [str(bdir / "tv" / names[0]), str(bdir / "tv" / names[2])]
        assert s.scalars(select(Run)).all() == []  # the old run is gone, its baseline backup row is not


def test_retention_deletes_status_of_unknown_devices(sm, tmp_path: Path):
    with sm() as s:
        s.add_all([DeviceStatus(device="tv", checked_at=_now()), DeviceStatus(device="gone", checked_at=_now())])
        s.commit()
        retention(s, tmp_path / "backups", days=180, keep_backups=50, devices={"tv"})
        assert [d.device for d in s.scalars(select(DeviceStatus))] == ["tv"]
        retention(s, tmp_path / "backups", days=180, keep_backups=50)  # no set: keep everything
        assert len(s.scalars(select(DeviceStatus)).all()) == 1


def test_engine_waits_for_the_write_lock(tmp_path):
    sm = init_db(tmp_path / "x.db")
    engine = sm.kw["bind"]
    raw = engine.raw_connection()
    try:
        # sqlite3 exposes the busy timeout through this pragma, in milliseconds
        assert raw.cursor().execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        raw.close()
        engine.dispose()  # an undisposed pool leaves the connection for GC; CI runs with -W error


def test_retention_purges_expired_sessions(sm, tmp_path: Path):
    now = _now().replace(tzinfo=None)
    with sm() as s:
        s.add_all(
            [
                AuthSession(token_hash="old", created_at=now, last_seen=now, expires_at=now - timedelta(seconds=1)),
                AuthSession(token_hash="live", created_at=now, last_seen=now, expires_at=now + timedelta(days=1)),
            ]
        )
        s.commit()
        retention(s, tmp_path / "backups", days=180, keep_backups=50)
        assert [r.token_hash for r in s.scalars(select(AuthSession))] == ["live"]


def test_retention_keeps_newest_snapshot_of_a_long_offline_device(sm, tmp_path: Path):
    older = _now() - timedelta(days=300)
    old = _now() - timedelta(days=200)
    with sm() as s:
        s.add_all(
            [
                Snapshot(device="away", taken_at=older, app_versions={"x": "1"}),
                Snapshot(device="away", taken_at=old, app_versions={"x": "2"}),
                Snapshot(device="tv", taken_at=old),
                Snapshot(device="tv"),
            ]
        )
        s.commit()
        retention(s, tmp_path / "backups", days=180, keep_backups=50)
        left = [(x.device, x.app_versions) for x in s.scalars(select(Snapshot).order_by(Snapshot.id))]
    assert left == [("away", {"x": "2"}), ("tv", {})]
