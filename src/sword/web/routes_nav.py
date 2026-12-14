"""Navigation pages (the phone "More" list) and the template helpers of the shell pages.

The helpers are registered as template globals and filters here, so a page that shows change counts or
schedule times computes them the same way wherever it renders.
"""

import json
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from sword.cronexpr import describe_cron
from sword.db import DeviceStatus
from sword.web import labels
from sword.web.deps import AppState, local, render, templates
from sword.web.routes_devices import pending_steps, plan_failed

router = APIRouter()


@router.get("/more")
def more(request: Request) -> Response:
    return render(request, "more.html")


def device_changes(st: AppState, name: str) -> dict | None:
    """What Apply would change on a device: total, drift and updates, one count for every page.

    From the latest usable plan or check (the steps Apply runs); without one, from the last stored drift status.
    `None` when it is not known.
    """
    with st.sessions() as s:
        plan, steps = pending_steps(s, st, name)
        row = s.get(DeviceStatus, name)
        if plan is not None and not plan_failed(plan):
            drift, updates = labels.split_changes(steps)
        elif row is not None and row.reachable:
            drift, updates = len(json.loads(row.drift)), len(json.loads(row.updates))
        else:
            return None
    total = drift + updates
    return {
        "total": total,
        "drift": drift,
        "updates": updates,
        "label": labels.plural(total, "change"),
        "split": labels.change_split(drift, updates),
    }


def change_badge(badge: dict, changes: dict | None) -> dict:
    """The drift badge labelled with the total change count ("21 changes") instead of only the drift part."""
    if changes and changes["total"] and badge.get("css") in ("drift", "updates"):
        return {**badge, "label": changes["label"]}
    return badge


def apply_all_confirm(st: AppState) -> str | None:
    """The question before Apply all: what each device would get, from its latest plan."""
    if st.config is None or not st.config.devices:
        return None
    parts = []
    for d in st.config.devices:
        ch = device_changes(st, d.name)
        parts.append(f"{d.name}: {ch['label'] if ch else 'not planned yet'}.")
    n = len(st.config.devices)
    return f"Apply to {labels.plural(n, 'device')}? {' '.join(parts)} A backup is taken first."


def sched_time(value: datetime | None, off: str = "off") -> str:
    """A schedule time with its zone, the same on every page: Mon, 7 Dec · 04:00 CET."""
    if value is None:
        return off
    return value.strftime("%a, %-d %b · %H:%M %Z").strip()


def sched_zone(st: AppState) -> str:
    """The zone the schedule runs in, by name (e.g. Europe/Berlin)."""
    tz = getattr(st.scheduler, "tz", None)
    return str(getattr(tz, "key", None) or tz or "local time")


def ago(value: Any) -> str:
    """Relative time for lists: just now, 5 min ago, 3 h ago, 2 d ago."""
    if not value:
        return "–"
    secs = int((datetime.now(UTC) - local(value).astimezone(UTC)).total_seconds())
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60} min ago"
    if secs < 86400:
        return f"{secs // 3600} h ago"
    return f"{secs // 86400} d ago"


def duration(run: Any) -> str:
    """How long a run took: 850 ms, 12 s, 3 min 4 s; empty while it runs."""
    if not run.started_at or not run.finished_at:
        return ""
    ms = int((local(run.finished_at) - local(run.started_at)).total_seconds() * 1000)
    if ms < 1000:
        return f"{max(ms, 0)} ms"
    s = ms // 1000
    return f"{s} s" if s < 60 else f"{s // 60} min {s % 60} s"


templates.env.globals.update(
    device_changes=device_changes,
    change_badge=change_badge,
    apply_all_confirm=apply_all_confirm,
    describe_cron=describe_cron,
    sched_zone=sched_zone,
    group_changes=labels.group_changes,
)
templates.env.filters.update(sched=sched_time, ago=ago, duration=duration)
