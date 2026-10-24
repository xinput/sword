"""Scheduler: the cron-driven apply and check runs and the daily retention job."""

import logging
import os
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from tzlocal import get_localzone

from sword.config import Config
from sword.db import retention

log = logging.getLogger(__name__)

APPLY_JOB = "apply"
CHECK_JOB = "check"
RETENTION_JOB = "retention"


def _timezone() -> Any:
    tz = os.environ.get("TZ")
    if tz:
        try:
            return ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):  # unknown zone name: fall back to the local one
            log.warning("invalid TZ %r, using the local time zone", tz)
    return get_localzone()


class Scheduler:
    def __init__(self, manager: Any, get_config: Callable[[], Config]):
        self.manager = manager
        self.get_config = get_config
        self.tz = _timezone()
        self._scheduler = BackgroundScheduler(timezone=self.tz)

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
        self._scheduler.add_job(func, CronTrigger.from_crontab(schedule, timezone=self.tz), id=job_id)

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
        with self.manager.session_factory() as session:
            devices = {d.name for d in self.get_config().devices}
            retention(session, s.backups_dir, s.retention_days, s.keep_backups, devices)
