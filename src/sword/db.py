"""History database (SQLite): runs, steps, snapshots, backups, logs, plus retention."""

import re
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    delete,
    event,
    func,
    select,
    update,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

Trigger = Literal["schedule", "manual"]
Kind = Literal["plan", "check", "apply", "backup", "restore", "rollback"]
RunStatus = Literal["running", "ok", "changed", "partial", "failed", "unreachable", "aborted"]
StepStatus = Literal["ok", "skipped", "failed", "planned"]

_BACKUP_NAME = re.compile(r"^\d{8}-\d{6}Z?\.txt$")


def _now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    trigger: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16))
    device: Mapped[str] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    summary: Mapped[str] = mapped_column(Text, default="")

    steps: Mapped[list["StepRow"]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="StepRow.seq", passive_deletes=True
    )


class StepRow(Base):
    __tablename__ = "steps"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    step_id: Mapped[str] = mapped_column(String(256), default="")
    action: Mapped[str] = mapped_column(String(32))
    target: Mapped[str] = mapped_column(String(512), default="")
    before: Mapped[str | None] = mapped_column(Text, default=None)
    after: Mapped[str | None] = mapped_column(Text, default=None)
    status: Mapped[str] = mapped_column(String(16))
    output: Mapped[str] = mapped_column(Text, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)

    run: Mapped[Run] = relationship(back_populates="steps")


class Snapshot(Base):
    __tablename__ = "snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    device: Mapped[str] = mapped_column(String(128), index=True)
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    model: Mapped[str] = mapped_column(String(128), default="")
    firmware: Mapped[str] = mapped_column(String(128), default="")
    android: Mapped[str] = mapped_column(String(32), default="")
    abi: Mapped[str] = mapped_column(String(64), default="")
    packages: Mapped[Any] = mapped_column(JSON, default=dict)
    app_versions: Mapped[Any] = mapped_column(JSON, default=dict)
    settings: Mapped[Any] = mapped_column(JSON, default=dict)
    ime: Mapped[str | None] = mapped_column(String(256), default=None)
    home: Mapped[str | None] = mapped_column(String(256), default=None)


class BackupRow(Base):
    __tablename__ = "backups"

    id: Mapped[int] = mapped_column(primary_key=True)
    device: Mapped[str] = mapped_column(String(128), index=True)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"), default=None)
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    path: Mapped[str] = mapped_column(String(1024))


class LogRow(Base):
    __tablename__ = "logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    level: Mapped[str] = mapped_column(String(16))
    run_id: Mapped[int | None] = mapped_column(Integer, default=None)
    device: Mapped[str | None] = mapped_column(String(128), default=None)
    message: Mapped[str] = mapped_column(Text)


class DeviceStatus(Base):
    """Derived state of one device: what the last plan found. Never desired state."""

    __tablename__ = "device_status"

    device: Mapped[str] = mapped_column(String(128), primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    reachable: Mapped[bool] = mapped_column(Boolean, default=True)
    drift: Mapped[str] = mapped_column(Text, default="[]")  # JSON lists of {step_id, action, target, before, after}
    updates: Mapped[str] = mapped_column(Text, default="[]")
    warnings: Mapped[str] = mapped_column(Text, default="[]")  # JSON list of strings
    drift_fp: Mapped[str] = mapped_column(String(64), default="")
    update_fp: Mapped[str] = mapped_column(String(64), default="")
    notified_drift_fp: Mapped[str] = mapped_column(String(64), default="")
    notified_update_fp: Mapped[str] = mapped_column(String(64), default="")
    notified_reachable: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_id: Mapped[int | None] = mapped_column(Integer, default=None)


class Admin(Base):
    """The single admin account; the fixed id 1 makes first-start creation atomic. Times are naive UTC."""

    __tablename__ = "admin"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    username: Mapped[str] = mapped_column(String(128))
    password_hash: Mapped[str] = mapped_column(String(256))
    api_token_hash: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: _now().replace(tzinfo=None))
    password_changed_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: _now().replace(tzinfo=None))


class AuthSession(Base):
    """A login session, keyed by the SHA-256 of its token. Times are naive UTC."""

    __tablename__ = "sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    last_seen: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    user_agent: Mapped[str] = mapped_column(String(200), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")


def init_db(path: Path) -> sessionmaker[Session]:
    # up to 32 run threads write log and step rows at once; sqlite3's default 5 s wait for the write lock is short
    # enough that a burst (or the nightly retention) fails a step write mid-apply, after the device changed
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


def abort_running(session: Session) -> int:
    res = session.execute(update(Run).where(Run.status == "running").values(status="aborted", finished_at=_now()))
    session.commit()
    return res.rowcount


def retention(
    session: Session, backups_dir: Path, days: int, keep_backups: int, devices: AbstractSet[str] | None = None
) -> None:
    cutoff = _now() - timedelta(days=days)
    # one commit per table: a single transaction over all of them holds the write lock long enough to stall runs
    session.execute(delete(Run).where(Run.started_at < cutoff))
    session.commit()
    session.execute(delete(LogRow).where(LogRow.ts < cutoff))
    session.commit()
    # keep each device's newest snapshot however old: for a device offline for long it is the only record of the
    # APK versions it runs, which the APK cache pruning must not delete
    newest = (
        select(
            Snapshot.id,
            func.row_number()
            .over(partition_by=Snapshot.device, order_by=(Snapshot.taken_at.desc(), Snapshot.id.desc()))
            .label("rank"),
        )
    ).subquery()
    keep = select(newest.c.id).where(newest.c.rank == 1)
    session.execute(delete(Snapshot).where(Snapshot.taken_at < cutoff, Snapshot.id.not_in(keep)))
    session.commit()
    session.execute(delete(AuthSession).where(AuthSession.expires_at < _now().replace(tzinfo=None)))
    session.commit()
    if devices is not None:
        session.execute(delete(DeviceStatus).where(DeviceStatus.device.not_in(devices)))
    if backups_dir.is_dir():
        for dev_dir in backups_dir.iterdir():
            if dev_dir.is_symlink() or not dev_dir.is_dir():
                continue
            files = sorted(
                (p for p in dev_dir.iterdir() if not p.is_symlink() and p.is_file() and _BACKUP_NAME.match(p.name)),
                key=lambda p: p.name,
            )
            # the oldest backup is the baseline that a profile restore reads: never delete it
            doomed = files[1 : max(1, len(files) - keep_backups)]
            for p in doomed:
                p.unlink(missing_ok=True)
            if doomed:
                session.execute(delete(BackupRow).where(BackupRow.path.in_([str(p) for p in doomed])))
    session.commit()
