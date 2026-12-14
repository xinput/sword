"""Cron expressions with standard cron semantics, and a plain-English description of them.

APScheduler's `CronTrigger.from_crontab` numbers the day of week from Monday (0 = Monday, 6 = Sunday), while
cron numbers it from Sunday (0 and 7 = Sunday, 1 = Monday). `0 4 * * 0` would fire on Mondays. This module
translates the day-of-week field to day names, which mean the same in both, before building the trigger.
"""

from datetime import tzinfo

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


def cron_trigger(expr: str, tz: tzinfo | None = None) -> CronTrigger:
    """A trigger for a 5-field cron expression, with cron's day-of-week numbering (0 and 7 = Sunday)."""
    minute, hour, day, month, dow = _split(expr)
    days = _days(dow)
    day_of_week = "*" if days is None else ",".join(_NAMES[d] for d in days)
    return CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week=day_of_week, timezone=tz)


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
    names = [_LONG[d] for d in (*[d for d in days if d != 0], *[d for d in days if d == 0])]  # Monday first
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def describe_cron(expr: str) -> str:
    """Plain English for a cron expression ("Every Sunday at 04:00"); the expression itself when not describable."""
    try:
        cron_trigger(expr)
        minute, hour, day, month, dow = _split(expr)
        days = _days(dow)
    except ValueError:
        return expr
    m, h = _num(minute, 59), _num(hour, 23)
    if month != "*":
        return expr
    if day == "*" and days is None:
        if m is not None and h is not None:
            return f"Every day at {h:02d}:{m:02d}"
        if m is not None and (n := _every(hour)) is not None:
            unit = "hour" if n == 1 else f"{n} hours"
            return f"Every {unit}" + (f" at minute {m}" if m else "")
        if m is not None and hour == "*":
            return "Every hour" + (f" at minute {m}" if m else "")
        if hour == "*" and (n := _every(minute)) is not None:
            return "Every minute" if n == 1 else f"Every {n} minutes"
        return expr
    if m is None or h is None:
        return expr
    at = f"at {h:02d}:{m:02d}"
    if day == "*" and days is not None:
        return f"Every {_day_list(days)} {at}"
    if (d := _num(day, 31)) is not None and d >= 1 and days is None:
        return f"Monthly on day {d} {at}"
    return expr
