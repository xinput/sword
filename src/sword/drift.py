"""Drift status: split a plan into drift and updates, store it per device and derive the notifications."""

import hashlib
import json
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy.orm import Session

from sword.config import full_component
from sword.db import DeviceStatus, _now
from sword.notify import Notifier, Priority
from sword.planner import Plan, Step
from sword.state import DeviceState

_MAX_LINES = 5


def classify(
    step: Step, state: DeviceState, temporary_imes: Collection[str] = ()
) -> Literal["drift", "update", "temporary"]:
    """An install of an app that is already on the device is an update; everything else is drift.

    Switching back from a temporary input method (`temporary_imes`) is neither: the next apply does it anyway.
    """
    if step.action == "install_apk" and step.data.get("package") in state.installed:
        return "update"
    if step.action == "set_ime" and state.default_ime and _is_temporary(state.default_ime, temporary_imes):
        return "temporary"
    return "drift"


def _is_temporary(ime: str, temporary_imes: Collection[str]) -> bool:
    return full_component(ime) in {full_component(t) for t in temporary_imes}


def _fp_key(item: Step | dict[str, Any]) -> str:
    """A step's identity for the fingerprint; an install also counts its target version, so a newer one notifies."""
    if isinstance(item, Step):
        sid, action, after = item.id, item.action, item.after
    else:
        sid, action, after = item["step_id"], item["action"], item["after"]
    return f"{sid}@{after}" if action == "install_apk" else sid


def fingerprint(steps: list[Step] | list[dict[str, Any]]) -> str:
    """Steps or stored entries (`_entry`); both give the same fingerprint for the same step."""
    if not steps:
        return ""
    return hashlib.sha256("\n".join(sorted(_fp_key(s) for s in steps)).encode()).hexdigest()


def _legacy_fingerprint(entries: list[dict[str, Any]]) -> str:
    """The fingerprint of stored entries as older versions computed it: step ids only, no `@after`."""
    if not entries:
        return ""
    return hashlib.sha256("\n".join(sorted(e["step_id"] for e in entries)).encode()).hexdigest()


def _migrate_notified(row: DeviceStatus) -> None:
    """Carry a notified_* fingerprint in the old id-only format over to the current one.

    The install entries now count their target version (`id@after`); a fingerprint stored before that never
    matches again, which would repeat every drift and update notice once after the upgrade. When the stored one
    is the old fingerprint of the same steps, they were already notified.
    """
    for entries_json, fp_attr, notified_attr in (
        (row.drift, "drift_fp", "notified_drift_fp"),
        (row.updates, "update_fp", "notified_update_fp"),
    ):
        fp, notified = getattr(row, fp_attr), getattr(row, notified_attr)
        if not fp or not notified or fp == notified:
            continue
        if notified == _legacy_fingerprint(json.loads(entries_json or "[]")):
            setattr(row, notified_attr, fp)


def _entry(step: Step) -> dict[str, Any]:
    return {
        "step_id": step.id,
        "action": step.action,
        "target": step.target,
        "before": step.before,
        "after": step.after,
    }


def _kept(stored: str | None, unresolved: Collection[str], state: DeviceState) -> list[dict[str, Any]]:
    """Stored install entries of apps whose release is unknown in this run, unless the device already runs that version."""
    if not unresolved or not stored:
        return []
    return [
        e
        for e in json.loads(stored)
        if e.get("action") == "install_apk"
        and e.get("target") in unresolved
        and (e.get("after") is None or state.versions.get(e["target"]) != e.get("after"))
    ]


def record(
    session: Session,
    device: str,
    plan: Plan,
    state: DeviceState,
    run_id: int,
    temporary_imes: Collection[str] = (),
    unresolved: Collection[str] = (),
) -> DeviceStatus:
    """Store the drift and updates of `plan`.

    `unresolved`: app ids whose release could not be resolved in this run. The plan says nothing about their
    install, so their stored install entries stay as they were instead of turning into "back in sync".
    """
    kinds = {s.id: classify(s, state, temporary_imes) for s in plan.steps}
    row = session.get(DeviceStatus, device) or DeviceStatus(device=device)
    drift: list[dict[str, Any]] = [_entry(s) for s in plan.steps if kinds[s.id] == "drift"]
    updates: list[dict[str, Any]] = [_entry(s) for s in plan.steps if kinds[s.id] == "update"]
    drift += _kept(row.drift, unresolved, state)
    updates += _kept(row.updates, unresolved, state)
    warnings = list(plan.warnings)
    warnings += [
        f"temporary keyboard {state.default_ime} active; the next apply sets {s.after or s.target}"
        for s in plan.steps
        if kinds[s.id] == "temporary"
    ]
    row.checked_at = _now()
    row.reachable = True
    row.drift = json.dumps(drift)
    row.updates = json.dumps(updates)
    row.warnings = json.dumps(warnings)
    row.drift_fp = fingerprint(drift)
    row.update_fp = fingerprint(updates)
    row.last_run_id = run_id
    session.add(row)
    session.commit()
    return row


def record_unreachable(session: Session, device: str, run_id: int) -> None:
    """Mark the device unreachable; the last lists stay so the UI can show them as stale."""
    row = session.get(DeviceStatus, device) or DeviceStatus(device=device)
    row.checked_at = _now()  # the check did happen: only its lists are stale, not its time
    row.reachable = False
    row.last_run_id = run_id
    session.add(row)
    session.commit()


@dataclass
class Notice:
    title: str
    message: str
    priority: Priority
    marks: dict[str, Any] = field(default_factory=dict)  # notified_* values to store once the notice is sent


def notices(row: DeviceStatus, notify_updates: bool) -> list[Notice]:
    """Notifications that the stored status calls for (pure; the caller marks them sent)."""
    out: list[Notice] = []
    dev = row.device
    if row.reachable:
        if not row.notified_reachable:
            out.append(Notice(f"{dev}: reachable again", "", "low", {"notified_reachable": True}))
        drift = json.loads(row.drift)
        if row.drift_fp and row.drift_fp != row.notified_drift_fp:
            lines = [f"{e['action']} {e['target']}" for e in drift[:_MAX_LINES]]
            out.append(
                Notice(f"{dev}: {len(drift)} drifted", "\n".join(lines), "default", {"notified_drift_fp": row.drift_fp})
            )
        elif not row.drift_fp and row.notified_drift_fp:
            out.append(Notice(f"{dev}: back in sync", "", "low", {"notified_drift_fp": ""}))
        updates = json.loads(row.updates)
        if notify_updates and row.update_fp and row.update_fp != row.notified_update_fp:
            lines = [f"{e['target']} {e['before'] or 'new'} -> {e['after'] or '?'}" for e in updates[:_MAX_LINES]]
            out.append(
                Notice(
                    f"{dev}: {len(updates)} update{'' if len(updates) == 1 else 's'}",
                    "\n".join(lines),
                    "low",
                    {"notified_update_fp": row.update_fp},
                )
            )
    elif row.notified_reachable:
        out.append(Notice(f"{dev}: unreachable", "", "default", {"notified_reachable": False}))
    return out


def send_notices(session: Session, device: str, notifier: Notifier, notify_updates: bool) -> None:
    row = session.get(DeviceStatus, device)
    if row is None:
        return
    _migrate_notified(row)
    for notice in notices(row, notify_updates):
        # a failed send leaves the mark unset, so the next check tries again
        if notifier.send(notice.title, notice.message or notice.title, notice.priority):
            for key, value in notice.marks.items():
                setattr(row, key, value)
    if row.reachable and not row.update_fp:
        row.notified_update_fp = ""  # updates gone: the same ones may notify again later
    session.commit()
