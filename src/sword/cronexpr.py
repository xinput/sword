"""Cron expressions with standard cron semantics, and a plain-English description of them.

APScheduler's `CronTrigger.from_crontab` numbers the day of week from Monday (0 = Monday, 6 = Sunday), while
cron numbers it from Sunday (0 and 7 = Sunday, 1 = Monday). `0 4 * * 0` would fire on Mondays. This module
translates the day-of-week field to day names, which mean the same in both, before building the trigger.

APScheduler also requires both the day of month and the day of week to match, while cron fires when either matches
if both are restricted (neither starts with `*`): `0 4 1 * 1` is the 1st of each month and every Monday. Such an
expression becomes an OrTrigger of one trigger per field.
"""

from datetime import UTC, tzinfo

from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger

# index = cron day number (0 = Sunday)
_NAMES = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_LONG = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def _day(token: str) -> int:
    t = token.strip().lower()
    if t in _NAMES:
        return _NAMES.index(t)
    if not t.isdigit():
        raise ValueError(f"invalid day of week {token!r}")
    n = int(t)
    if n > 7:
        raise ValueError(f"day of week {n} is out of range 0-7")
    return n  # 0 and 7 are both Sunday; callers reduce modulo 7


def _days(field: str) -> list[int] | None:
    """The cron days (0 = Sunday) a day-of-week field selects, in order; None for `*` (every day)."""
    if field == "*":
        return None
    days: set[int] = set()
    for part in field.split(","):
        rng, _, step_s = part.partition("/")
        if step_s:
            if not step_s.isdigit() or int(step_s) == 0:
                raise ValueError(f"invalid step in day of week {part!r}")
            step = int(step_s)
        else:
            step = 1
        if rng == "*":
            lo, hi = 0, 6
        elif "-" in rng:
            a, _, b = rng.partition("-")
            lo, hi = _day(a), _day(b)
            if hi == 0 and lo > 0:
                hi = 7  # `fri-sun`: Sunday at the end of a range is day 7
            if hi < lo:
                raise ValueError(f"day of week range {rng!r} runs backwards")
        else:
            lo = _day(rng)
            hi = max(lo, 6) if step_s else lo  # `1/2`: from Monday to the end of the week, every 2nd day
        days.update(d % 7 for d in range(lo, hi + 1, step))
    if not days:
        raise ValueError(f"day of week {field!r} selects no day")
    return sorted(days)


def _split(expr: str) -> list[str]:
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError(f"wrong number of fields; got {len(fields)}, expected 5")
    return fields


def cron_trigger(expr: str, tz: tzinfo = UTC) -> BaseTrigger:
    """A trigger for a 5-field cron expression with cron semantics, in zone `tz` (UTC unless given).

    The day of week is numbered as in cron (0 and 7 = Sunday). When both the day of month and the day of week are
    restricted, the trigger fires on a day matching either, as cron does. The default zone is explicit so that
    validating or describing an expression never looks up the machine's zone (an invalid TZ would raise).
    """
    minute, hour, day, month, dow = _split(expr)
    days = _days(dow)
    day_of_week = "*" if days is None else ",".join(_NAMES[d] for d in days)
    if day.startswith("*") or dow.startswith("*"):
        return CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week=day_of_week, timezone=tz)
    return OrTrigger(
        [
            CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week="*", timezone=tz),
            CronTrigger(minute=minute, hour=hour, day="*", month=month, day_of_week=day_of_week, timezone=tz),
        ]
    )


def _num(s: str, hi: int) -> int | None:
    return int(s) if s.isdigit() and int(s) <= hi else None


def _every(s: str) -> int | None:
    """N of `*/N`."""
    if s.startswith("*/") and s[2:].isdigit() and int(s[2:]) > 0:
        return int(s[2:])
    return None


def _day_list(days: list[int]) -> str:
    if days == [1, 2, 3, 4, 5]:
        return "weekday"
    if days == [0, 6]:
        return "Saturday and Sunday"
    return _and([_LONG[d] for d in (*[d for d in days if d != 0], *[d for d in days if d == 0])])  # Monday first


def _hours(field: str) -> list[int] | None:
    """The hours of a plain hour list (`4`, `0,12`), in order; None for anything else."""
    hours: set[int] = set()
    for part in field.split(","):
        h = _num(part, 23)
        if h is None:
            return None
        hours.add(h)
    return sorted(hours)


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def describe_cron(expr: str) -> str:
    """Plain English for a cron expression ("Every Sunday at 04:00"); the expression itself when not describable.

    Callers rely on an undescribable expression coming back unchanged.
    """
    try:
        cron_trigger(expr)
        minute, hour, day, month, dow = _split(expr)
        days = _days(dow)
    except ValueError:
        return expr
    if not day.startswith("*") and not dow.startswith("*"):
        return expr  # either day matches (cron's OR); not described
    if days is not None and len(days) == 7:
        days = None  # `0-6`, `0-7`, `*/1`: every day
    m, hours = _num(minute, 59), _hours(hour)
    if month != "*":
        return expr
    if day == "*" and days is None:
        if m is not None and hours is not None:
            return "Every day at " + _and([f"{h:02d}:{m:02d}" for h in hours])
        if m is not None and (n := _every(hour)) is not None:
            unit = "hour" if n == 1 else f"{n} hours"
            return f"Every {unit}" + (f" at minute {m}" if m else "")
        if m is not None and hour == "*":
            return "Every hour" + (f" at minute {m}" if m else "")
        if hour == "*" and (n := _every(minute)) is not None:
            return "Every minute" if n == 1 else f"Every {n} minutes"
        return expr
    if m is None or hours is None:
        return expr
    at = "at " + _and([f"{h:02d}:{m:02d}" for h in hours])
    if day == "*" and days is not None:
        return f"Every {_day_list(days)} {at}"
    if (d := _num(day, 31)) is not None and d >= 1 and days is None:
        return f"Monthly on day {d} {at}"
    return expr
