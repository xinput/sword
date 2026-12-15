from datetime import UTC, datetime

import pytest

from sword.config import ConfigError, parse
from sword.cronexpr import cron_trigger, describe_cron
from sword.scheduler import Scheduler

MONDAY = datetime(2026, 12, 14, tzinfo=UTC)  # a Monday


def _weekdays(expr: str, n: int = 7) -> list[str]:
    t = cron_trigger(expr, UTC)
    out, prev, now = [], None, MONDAY
    for _ in range(n):
        nxt = t.get_next_fire_time(prev, now)
        out.append(nxt.strftime("%a"))
        prev, now = nxt, nxt.replace(microsecond=1)
    return out


@pytest.mark.parametrize(
    ("expr", "days"),
    [
        ("0 4 * * 0", {"Sun"}),
        ("0 4 * * 7", {"Sun"}),
        ("0 4 * * 1", {"Mon"}),
        ("0 4 * * 6", {"Sat"}),
        ("0 4 * * 1-5", {"Mon", "Tue", "Wed", "Thu", "Fri"}),
        ("0 4 * * 5-7", {"Fri", "Sat", "Sun"}),
        ("0 4 * * 0,3", {"Sun", "Wed"}),
        ("0 4 * * */2", {"Sun", "Tue", "Thu", "Sat"}),
        ("0 4 * * 1/2", {"Mon", "Wed", "Fri"}),
        ("0 4 * * sun", {"Sun"}),
        ("0 4 * * fri-sun", {"Fri", "Sat", "Sun"}),
        ("0 4 * * *", {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}),
    ],
)
def test_day_of_week_uses_cron_numbering(expr, days):
    assert set(_weekdays(expr, 14)) == days


@pytest.mark.parametrize("expr", ["0 4 * * 8", "0 4 * * 5-1", "0 4 * * x", "0 4 * *", "61 4 * * *", "0 4 * * */0"])
def test_invalid_expressions_raise(expr):
    with pytest.raises(ValueError):
        cron_trigger(expr)


def test_config_validation_uses_cron_semantics():
    with pytest.raises(ConfigError):
        parse("schedule: '0 4 * * 8'\n")
    assert parse("schedule: '0 4 * * 7'\n").schedule == "0 4 * * 7"


def test_scheduler_fires_sunday_for_day_zero(tmp_settings):
    from sword.config import Config

    class Mgr:
        settings = tmp_settings

    sch = Scheduler(Mgr(), lambda: Config(schedule="0 4 * * 0"))
    sch.reload()
    assert sch.next_run().strftime("%A") == "Sunday"


@pytest.mark.parametrize(
    ("expr", "text"),
    [
        ("0 4 * * 0", "Every Sunday at 04:00"),
        ("0 4 * * 7", "Every Sunday at 04:00"),
        ("30 2 * * *", "Every day at 02:30"),
        ("0 */6 * * *", "Every 6 hours"),
        ("15 */6 * * *", "Every 6 hours at minute 15"),
        ("0 * * * *", "Every hour"),
        ("*/15 * * * *", "Every 15 minutes"),
        ("0 4 * * 1-5", "Every weekday at 04:00"),
        ("0 4 * * 6,0", "Every Saturday and Sunday at 04:00"),
        ("0 4 * * 1,3", "Every Monday and Wednesday at 04:00"),
        ("0 3 1 * *", "Monthly on day 1 at 03:00"),
        ("0 4 1 6 *", "0 4 1 6 *"),
        ("not cron", "not cron"),
        ("0 4 * * 9", "0 4 * * 9"),
    ],
)
def test_describe_cron(expr, text):
    assert describe_cron(expr) == text


@pytest.mark.parametrize(
    ("expr", "text"),
    [
        ("0 4 * * 0-6", "Every day at 04:00"),
        ("0 4 * * 0-7", "Every day at 04:00"),
        ("0 4 * * mon-sun", "Every day at 04:00"),
        ("0 0,12 * * *", "Every day at 00:00 and 12:00"),
        ("30 12,0,6 * * *", "Every day at 00:30, 06:30 and 12:30"),
        ("0 6,18 * * 1-5", "Every weekday at 06:00 and 18:00"),
        ("0 4 1 * 1", "0 4 1 * 1"),
        ("@daily", "@daily"),
        ("@hourly", "@hourly"),
        ("@weekly", "@weekly"),
    ],
)
def test_describe_cron_more(expr, text):
    assert describe_cron(expr) == text


def test_day_of_month_and_day_of_week_are_ored_like_cron():
    # cron: the 1st of each month AND every Monday; APScheduler alone would need a Monday the 1st (2027-02-01)
    t = cron_trigger("0 4 1 * 1", UTC)
    start = datetime(2026, 12, 15, tzinfo=UTC)  # a Tuesday
    fires, prev, now = [], None, start
    for _ in range(4):
        nxt = t.get_next_fire_time(prev, now)
        fires.append(nxt.date().isoformat())
        prev, now = nxt, nxt.replace(microsecond=1)
    assert fires == ["2026-12-21", "2026-12-28", "2027-01-01", "2027-01-04"]


def test_restricted_day_with_star_step_dow_stays_and():
    # a field starting with `*` is unrestricted in cron, so `*/2` day of week does not trigger OR semantics
    t = cron_trigger("0 4 1 * */1", UTC)
    nxt = t.get_next_fire_time(None, datetime(2026, 12, 15, tzinfo=UTC))
    assert nxt.date().isoformat() == "2027-01-01"


def test_validation_and_description_ignore_an_invalid_tz(monkeypatch):
    from zoneinfo import ZoneInfoNotFoundError

    def bad_zone():  # what tzlocal raises for TZ=Bogus/Zone (tzlocal caches the zone, so setting TZ is not enough)
        raise ZoneInfoNotFoundError("tzlocal() does not support non-zoneinfo timezones like Bogus/Zone")

    monkeypatch.setenv("TZ", "Bogus/Zone")
    monkeypatch.setattr("apscheduler.triggers.cron.get_localzone", bad_zone)
    assert parse("schedule: '0 4 * * 0'\n").schedule == "0 4 * * 0"
    assert describe_cron("0 4 * * 0") == "Every Sunday at 04:00"
    with pytest.raises(ConfigError):
        parse("schedule: '0 4 * * 9'\n")
