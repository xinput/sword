"""Navigation pages (the phone "More" list) and the template helpers of the shell pages.

The helpers are registered as template globals and filters here, so a page that shows change counts or
schedule times computes them the same way wherever it renders.
"""

import json
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy import select

from sword.cronexpr import describe_cron
from sword.db import DeviceStatus, StepRow
from sword.web import labels
from sword.web.deps import AppState, local, render, templates
from sword.web.routes_devices import pending_steps, plan_failed

router = APIRouter()


@router.get("/more")
def more(request: Request) -> Response:
    return render(request, "more.html")


def _temporary_imes(st: AppState) -> tuple[str, ...]:
    return tuple(st.config.temporary_imes) if st.config is not None else labels.DEFAULT_TEMP


def device_changes(st: AppState, name: str) -> dict | None:
    """What Apply would change on a device: total, drift, updates and temporary steps, one count for every page.

    From the latest usable plan or check (the steps Apply runs); without one, from the last stored drift status.
    A step that only switches back from a temporary keyboard counts as a change but is neither drift nor update
    (as in sword.drift.classify). `None` when it is not known.
    """
    names = labels.names_for(st.config)
    temporary_imes = _temporary_imes(st)
    with st.sessions() as s:
        plan, steps = pending_steps(s, st, name)
        row = s.get(DeviceStatus, name)
        if plan is not None and not plan_failed(plan):
            drift, updates, temporary = labels.split_changes(steps, temporary_imes)
            kinds = {"drift": 0, "update": 1, "temporary": 2}
            items: list = sorted(steps, key=lambda i: kinds[labels.change_kind(i, temporary_imes)])
        elif row is not None and row.reachable:
            stored_drift, stored_updates = json.loads(row.drift), json.loads(row.updates)
            drift, updates, temporary = len(stored_drift), len(stored_updates), 0
            items = stored_drift + stored_updates
        else:
            return None
    total = drift + updates + temporary
    if total and total == temporary:
        apply_label = "Switch keyboard back"
    elif total:
        apply_label = f"Apply {labels.plural(total, 'change')}"
    else:
        apply_label = "Apply"
    return {
        "total": total,
        "drift": drift,
        "updates": updates,
        "temporary": temporary,
        "label": labels.plural(total, "change"),
        # the kinds, shown under the count only when there is more than one kind
        "kinds": labels.change_split(drift, updates, temporary),
        "split": labels.change_split(drift, updates, temporary)
        if sum(map(bool, (drift, updates, temporary))) > 1
        else "",
        "apply_label": apply_label,
        "reason": labels.drift_reason(items, names, total),
    }


def change_badge(badge: dict, changes: dict | None) -> dict:
    """The drift badge labelled with the total change count ("21 changes") instead of only the drift part.

    A device whose stored status says in sync but whose latest plan still has drift or updates gets the count
    too; only a temporary keyboard step leaves it in sync.
    """
    if not changes or not changes["total"]:
        return badge
    if badge.get("css") in ("drift", "updates"):
        return {**badge, "label": changes["label"]}
    if badge.get("css") == "ok" and changes["drift"] + changes["updates"]:
        return {**badge, "label": changes["label"], "css": "drift" if changes["drift"] else "updates"}
    return badge


def apply_all_confirm(st: AppState) -> str | None:
    """The question before Apply all: what each device with changes would get; the others are summed up."""
    if st.config is None or not st.config.devices:
        return None
    parts, in_sync, unknown = [], [], []
    for d in st.config.devices:
        ch = device_changes(st, d.name)
        if ch is None:
            unknown.append(d.name)
        elif not ch["total"]:
            in_sync.append(d.name)
        else:
            what = labels.SWITCH_BACK if ch["total"] == ch["temporary"] else ch["label"]
            parts.append(f"{d.name}: {what}.")
    if in_sync:
        parts.append(f"{_join(in_sync)} {'is' if len(in_sync) == 1 else 'are'} in sync.")
    if unknown:
        parts.append(f"{_join(unknown)}: not planned yet.")
    n = len(st.config.devices)
    return f"Apply to {labels.plural(n, 'device')}? {' '.join(parts)} A backup is taken first."


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def run_line(st: AppState, run: Any, steps: list | None = None) -> str:
    """A run's outcome in plain words (labels.run_result); reads its planned steps when `steps` is not given."""
    if steps is None:
        steps = []
        if run.kind in ("plan", "check") and run.status not in labels.UNFINISHED:
            with st.sessions() as s:
                steps = list(s.scalars(select(StepRow).where(StepRow.run_id == run.id, StepRow.status == "planned")))
    else:
        steps = [x for x in steps if x.status == "planned"]
    return labels.run_result(run, steps, _temporary_imes(st))


def sched_time(value: datetime | None, off: str = "off") -> str:
    """A schedule time with its zone, the same on every page: Mon, 7 Dec · 04:00 CET."""
    if value is None:
        return off
    return value.strftime("%a, %-d %b · %H:%M %Z").strip()


def sched_zone(st: AppState) -> dict[str, str]:
    """The zone the schedule runs in: its abbreviation as the schedule times show it (CET), and its name
    (Europe/Berlin) for a tooltip."""
    tz = getattr(st.scheduler, "tz", None)
    name = str(getattr(tz, "key", None) or tz or "local time")
    abbr = (datetime.now(tz) if tz is not None else datetime.now().astimezone()).strftime("%Z")
    return {"abbr": abbr or name, "name": name}


def ts_zone(value: Any) -> str:
    """A full timestamp with its zone, for the tooltip of a relative time: 2026-12-15 04:00:12 CET."""
    return local(value).strftime("%Y-%m-%d %H:%M:%S %Z").strip() if value else "–"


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
    """How long a run took: 850 ms, 12 s, 3 min 4 s, 1 min; "running…" while it runs."""
    if run.status == "running" and not run.finished_at:
        return "running…"
    if not run.started_at or not run.finished_at:
        return "–"
    ms = int((local(run.finished_at) - local(run.started_at)).total_seconds() * 1000)
    if ms < 1000:
        return f"{max(ms, 0)} ms"
    s = ms // 1000
    if s < 60:
        return f"{s} s"
    return f"{s // 60} min" + (f" {s % 60} s" if s % 60 else "")


templates.env.globals.update(
    device_changes=device_changes,
    change_badge=change_badge,
    apply_all_confirm=apply_all_confirm,
    describe_cron=describe_cron,
    sched_zone=sched_zone,
    group_changes=labels.group_changes,
    run_line=run_line,
)
templates.env.filters.update(sched=sched_time, ago=ago, duration=duration, ts_zone=ts_zone)
