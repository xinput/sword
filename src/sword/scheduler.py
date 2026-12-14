"""Scheduler: the cron-driven apply and check runs and the daily retention job."""

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from tzlocal import get_localzone

from sword.config import Config
from sword.cronexpr import cron_trigger
from sword.db import Snapshot, retention

log = logging.getLogger(__name__)

APPLY_JOB = "apply"
CHECK_JOB = "check"
RETENTION_JOB = "retention"
KEEP_CACHED_VERSIONS = 3


def _timezone() -> Any:
    tz = os.environ.get("TZ")
    if tz:
        try:
            return ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):  # unknown zone name: fall back to the local one
            log.warning("invalid TZ %r, using the local time zone", tz)
    try:
        return get_localzone()
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
        # tzlocal reads TZ too, so an invalid TZ breaks it the same way. The C library parses such a
        # TZ as UTC, which is what every rendered timestamp then uses: schedule in UTC so they agree.
        log.warning("cannot read the local time zone (%s), scheduling in UTC", e)
        return UTC


MISFIRE_GRACE = 3600  # seconds


class Scheduler:
    def __init__(self, manager: Any, get_config: Callable[[], Config]):
        self.manager = manager
        self.get_config = get_config
        self.tz = _timezone()
        # APScheduler's default grace is 1 s: a job that fires late (busy process, host back from suspend) is
        # dropped with only a warning. Run it up to an hour late instead, once, however many times it was missed.
        self._scheduler = BackgroundScheduler(
            timezone=self.tz, job_defaults={"misfire_grace_time": MISFIRE_GRACE, "coalesce": True}
        )

    def start(self) -> None:
        self._scheduler.add_job(
            self._retention,
            CronTrigger(hour=3, minute=30, timezone=self.tz),
            id=RETENTION_JOB,
            replace_existing=True,
        )
        self.reload()
        self._scheduler.start()

    @property
    def running(self) -> bool:
        return self._scheduler.running

    def reload(self) -> None:
        """Make the apply and check jobs match config.schedule and config.drift_schedule (after every save)."""
        config = self.get_config()
        self._set_job(APPLY_JOB, self._apply, config.schedule)
        self._set_job(CHECK_JOB, self._check, config.drift_schedule)

    def _set_job(self, job_id: str, func: Callable[[], None], schedule: str | None) -> None:
        # remove first: replace_existing does not replace a job still pending before start()
        if self._scheduler.get_job(job_id):
            self._scheduler.remove_job(job_id)
        if not schedule:
            return
        self._scheduler.add_job(func, cron_trigger(schedule, self.tz), id=job_id)

    def _next(self, job_id: str) -> datetime | None:
        job = self._scheduler.get_job(job_id)
        if job is None:
            return None
        return job.trigger.get_next_fire_time(None, datetime.now(self.tz))

    def next_run(self) -> datetime | None:
        return self._next(APPLY_JOB)

    def next_check(self) -> datetime | None:
        return self._next(CHECK_JOB)

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    def _apply(self) -> None:
        self.manager.start_all("apply", "schedule")

    def _check(self) -> None:
        self.manager.start_all("check", "schedule")

    def _retention(self) -> None:
        s = self.manager.settings
        config = self.get_config()
        with self.manager.session_factory() as session:
            devices = {d.name for d in config.devices}
            retention(session, s.backups_dir, s.retention_days, s.keep_backups, devices)
            installed = []
            for name in sorted(devices):
                snap = session.scalars(
                    select(Snapshot)
                    .where(Snapshot.device == name)
                    .order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
                ).first()
                if snap is not None:
                    installed.append(snap.app_versions or {})
        cache = self.manager.sources.cache
        for app_id, app in config.apps.items():
            # never the version a device runs, nor the newest unblocked one (the fallback when the latest is blocked)
            protect = {v for versions in installed if isinstance(v := versions.get(app_id), str)}
            try:
                newest = next((e.version for e in cache.entries(app_id) if e.version not in app.skip), None)
                if newest is not None:
                    protect.add(newest)
                cache.prune(app_id, KEEP_CACHED_VERSIONS, protect)
            except OSError as e:
                log.warning("cannot prune the APK cache of %s: %s", app_id, e)
        try:
            removed = self.manager.sources.prune_downloads()
            if removed:
                log.info("removed %d stale APK download(s)", removed)
        except OSError as e:
            log.warning("cannot prune stale APK downloads: %s", e)
