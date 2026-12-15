import dataclasses
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import ValidationError
from sqlalchemy import exists, func, select, update
from sqlalchemy.orm import Session

from sword.config import IDENT_RE, Config, ConfigError, Device, full_component, resolve_profile
from sword.db import BackupRow, DeviceStatus, LogRow, Run, Snapshot, StepRow
from sword.executor import RunRequest
from sword.runs import RunBusy
from sword.web import labels
from sword.web.deps import AppState, ConfigInvalid, get_state, redirect, render, require_config

log = logging.getLogger(__name__)
router = APIRouter()
RunKind = Literal["plan", "apply", "backup", "check"]


def badge(row: DeviceStatus | None) -> tuple[str, str]:
    """Label and css class of a device's drift state."""
    if row is None:
        return "not checked", "unknown"
    if not row.reachable:
        return "unreachable", "unreachable"
    drift, updates = json.loads(row.drift), json.loads(row.updates)
    if drift:
        return f"{len(drift)} drifted", "drift"
    if updates:
        return f"{len(updates)} update{'' if len(updates) == 1 else 's'}", "updates"
    return "in sync", "ok"


FAILED = ("failed", "unreachable", "aborted")  # run states that leave no usable result
PLANNING = ("plan", "check")  # read-only runs that record what Apply would change
MUTATING = ("apply", "restore", "rollback")  # runs that change the device, so an older plan no longer holds
UNTOUCHED = ("unreachable",)  # a run that never reached the device changed nothing on it


def plan_failed(plan: Run | None) -> bool:
    return plan is not None and plan.status in FAILED


def _badge_ctx(row: DeviceStatus | None, check: Run | None = None) -> dict:
    """Badge of a device; a check that failed after the last stored status wins, else it stays "not checked"."""
    if check is not None and check.status == "failed" and (row is None or (row.last_run_id or 0) < check.id):
        return {"label": "check failed", "css": "failed", "run_id": check.id}
    label, css = badge(row)
    return {"label": label, "css": css, "run_id": row.last_run_id if row else None}


def _last_check(s: Session, name: str) -> Run | None:
    return s.scalars(select(Run).where(Run.device == name, Run.kind == "check").order_by(Run.id.desc())).first()


def _status_ctx(s: Session, name: str) -> dict:
    return _badge_ctx(s.get(DeviceStatus, name), _last_check(s, name))


@router.get("/")
def overview(request: Request) -> Response:
    st = get_state(request)
    config = st.config
    if config is None:
        return render(request, "overview.html", cards=[], recent=[], profiles=[], last_check=None, check_failed=None)
    names = labels.names_for(config)
    cards = []
    with st.sessions() as s:
        for d in config.devices:
            status = s.get(DeviceStatus, d.name)
            last = s.scalars(select(Run).where(Run.device == d.name).order_by(Run.id.desc())).first()
            plan, steps = pending_steps(s, st, d.name)
            cards.append(
                {
                    "device": d,
                    "badge": _badge_ctx(status, _last_check(s, d.name)),
                    "snapshot": latest_snapshot(s, d.name),
                    "last": last,
                    "pending": None if plan is None or plan_failed(plan) else len(steps),
                    "reason": labels.drift_reason(json.loads(status.drift) if status else [], names),
                }
            )
        q = select(Run).order_by(Run.id.desc()).limit(8)
        # same rule as Activity: checks that found nothing would drown the feed
        q = q.where((Run.kind != "check") | (Run.status != "ok") | exists().where(StepRow.run_id == Run.id))
        recent = []
        for r in s.scalars(q):
            planned = list(s.scalars(select(StepRow).where(StepRow.run_id == r.id, StepRow.status == "planned")))
            recent.append({"run": r, "summary": labels.run_summary(r, planned, names)})
        last_check = s.scalar(select(func.max(DeviceStatus.checked_at)))
        latest_check = s.scalars(select(Run).where(Run.kind == "check").order_by(Run.id.desc())).first()
        check_failed = latest_check if latest_check is not None and latest_check.status == "failed" else None
    profiles = []
    for pname in dict.fromkeys(d.profile for d in config.devices):
        prof = resolve_profile(config, pname)
        counts = {"disabled": len(prof.disable), "removed": len(prof.uninstall), "apps": len(prof.apps)}
        profiles.append({"name": pname, **counts, "settings": len(prof.settings)})
    return render(
        request,
        "overview.html",
        cards=cards,
        recent=recent,
        profiles=profiles,
        last_check=last_check,
        check_failed=check_failed,
    )


def latest_snapshot(s: Session, name: str) -> Snapshot | None:
    return s.scalars(
        select(Snapshot).where(Snapshot.device == name).order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
    ).first()


def pending_steps(s: Session, st: AppState, name: str) -> tuple[Run | None, list[StepRow]]:
    """The latest normal plan or check of a device and its still planned steps.

    A check reads the device with the same planner, so it says what Apply would change just as a plan does.
    A plan only holds until something changes the device: after an apply, restore or rollback its steps are
    no longer what is left to do, so a stale plan reports nothing instead of changes that already ran. A run
    that never reached the device changes nothing and leaves the plan alone.
    A restore plan lists the way back, not changes the profile still needs, so it is skipped. A failed run
    that a later run already superseded is skipped as well, the way the badge skips it.
    """
    row = s.get(DeviceStatus, name)
    superseded = (row.last_run_id or 0) if row is not None else 0
    plan = next(
        (
            r
            for r in s.scalars(select(Run).where(Run.device == name, Run.kind.in_(PLANNING)).order_by(Run.id.desc()))
            if st.manager.restore_spec(r.id) is None and not (r.status in FAILED and r.id < superseded)
        ),
        None,
    )
    if plan is None:
        return None, []
    stale = s.scalar(
        select(
            exists().where(
                Run.device == name,
                Run.kind.in_(MUTATING),
                Run.id > plan.id,
                Run.status.not_in(UNTOUCHED),
            )
        )
    )
    if stale:
        return None, []
    steps = s.scalars(
        select(StepRow).where(StepRow.run_id == plan.id, StepRow.status == "planned").order_by(StepRow.seq)
    )
    return plan, list(steps)


def device_frame(st: AppState, device: Device) -> dict:
    """Context of the device header and tabs, shared by every device tab."""
    with st.sessions() as s:
        snap = latest_snapshot(s, device.name)
        last = s.scalars(select(Run).where(Run.device == device.name).order_by(Run.id.desc())).first()
        plan, steps = pending_steps(s, st, device.name)
        badge_ctx = _status_ctx(s, device.name)
    return {
        "device": device,
        "badge": badge_ctx,
        "online": None if last is None else last.status != "unreachable",
        "snapshot": snap,
        "pending": None if plan is None or plan_failed(plan) else len(steps),
    }


def _device_rows(st: AppState) -> list[dict]:
    rows = []
    if st.config is None:
        return rows
    with st.sessions() as s:
        for d in st.config.devices:
            snap = latest_snapshot(s, d.name)
            last = s.scalars(select(Run).where(Run.device == d.name).order_by(Run.id.desc())).first()
            plan, steps = pending_steps(s, st, d.name)
            pending = None if plan is None or plan_failed(plan) else len(steps)
            online = "–" if last is None else ("no" if last.status == "unreachable" else "yes")
            # only configured devices are listed, so a removed device's status row never shows
            badge_ctx = _status_ctx(s, d.name)
            rows.append(
                {"device": d, "snapshot": snap, "last": last, "pending": pending, "online": online, "badge": badge_ctx}
            )
    return rows


def _list_page(request: Request, status_code: int = 200, errors: list[str] | None = None, form: dict | None = None):
    st = get_state(request)
    return render(request, "devices.html", status_code, rows=_device_rows(st), errors=errors or [], form=form or {})


@router.get("/devices")
def devices(request: Request) -> Response:
    return _list_page(request)


@router.post("/devices")
def add_device(
    request: Request,
    name: Annotated[str, Form()],
    host: Annotated[str, Form()],
    profile: Annotated[str, Form()],
    _: Annotated[Config, Depends(require_config)],
    port: Annotated[int, Form()] = 5555,
    room: Annotated[str, Form()] = "",
) -> Response:
    st = get_state(request)
    try:
        device = _device(name=name, host=host, port=port, profile=profile, room=room)
        st.update_config(lambda c: _with(c, lambda c: c.devices.append(device)))
    except ConfigError as e:
        form = {"name": name, "host": host, "port": port, "profile": profile, "room": room}
        return _list_page(request, 400, e.errors, form)
    return redirect("/devices", f"added device {name}")


def _device(**fields: Any) -> Device:
    """A Device from form fields; a field the model rejects (host, port) becomes a form error, not a 500."""
    try:
        return Device(**fields)
    except ValidationError as e:
        raise ConfigError([f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()]) from e


def _with(c: Config, fn) -> Config:
    fn(c)
    return c


def _snapshot_and_runs(st: AppState, name: str):
    with st.sessions() as s:
        snap = latest_snapshot(s, name)
        runs = list(s.scalars(select(Run).where(Run.device == name).order_by(Run.id.desc()).limit(20)))
        status = s.get(DeviceStatus, name)
        drift = json.loads(status.drift) if status else []
        updates = json.loads(status.updates) if status else []
        warnings = json.loads(status.warnings) if status else []
        stale = status is not None and not status.reachable
        ctx = {
            "badge": _badge_ctx(status, _last_check(s, name)),
            "drift": drift,
            "updates": updates,
            "warnings": warnings,
            "stale": stale,
        }
        return snap, runs, ctx


def _device_or_404(st: AppState, name: str) -> Device:
    if st.config is None:
        raise ConfigInvalid
    try:
        return st.config.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None


@router.get("/devices/{name}")
def device_detail(request: Request, name: str) -> Response:
    st = get_state(request)
    device = _device_or_404(st, name)
    snap, runs, status = _snapshot_and_runs(st, name)
    with st.sessions() as s:
        plan, steps = pending_steps(s, st, name)
    config = st.config
    assert config is not None
    prof = resolve_profile(config, device.profile)
    return render(
        request,
        "device.html",
        **device_frame(st, device),
        tab="overview",
        runs=runs[:5],
        status=status,
        plan=plan,
        plan_failed=plan_failed(plan),
        steps=steps,
        names=labels.names_for(config),
        temporary_ime=bool(
            snap and snap.ime and full_component(snap.ime) in {full_component(i) for i in config.temporary_imes}
        ),
        profile_apps=[config.apps[a].name for a in prof.apps if a in config.apps],
    )


@router.get("/devices/{name}/history")
def device_history(request: Request, name: str) -> Response:
    st = get_state(request)
    device = _device_or_404(st, name)
    with st.sessions() as s:
        runs = list(s.scalars(select(Run).where(Run.device == name).order_by(Run.id.desc()).limit(50)))
    return render(request, "device_history.html", **device_frame(st, device), tab="history", runs=runs)


def _settings_page(request: Request, name: str, status_code: int = 200, errors: list[str] | None = None):
    st = get_state(request)
    device = _device_or_404(st, name)
    return render(
        request, "device_settings.html", status_code, **device_frame(st, device), tab="settings", errors=errors or []
    )


@router.get("/devices/{name}/settings")
def device_settings(request: Request, name: str) -> Response:
    return _settings_page(request, name)


@router.post("/devices/{name}/edit")
def edit_device(
    request: Request,
    name: str,
    new_name: Annotated[str, Form(alias="name")],
    host: Annotated[str, Form()],
    profile: Annotated[str, Form()],
    cfgd: Annotated[Config, Depends(require_config)],
    port: Annotated[int, Form()] = 5555,
    room: Annotated[str, Form()] = "",
) -> Response:
    st = get_state(request)
    try:
        cfgd.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None
    try:
        device = _device(name=new_name, host=host, port=port, profile=profile, room=room)
    except ConfigError as e:
        return _settings_page(request, name, 400, e.errors)

    def edit(c: Config) -> Config:
        c.devices = [device if d.name == name else d for d in c.devices]
        return c

    # the device lock (never waiting) keeps runs and device tools off the device while its address or name
    # changes; a run queued for the lock still carries the old config, so it refuses the edit as well
    with _device_idle(st, name, new_name) as idle:
        if not idle:
            return _settings_page(request, name, 409, [f"a run is active on {name}: save again once it is done"])
        try:
            if new_name == name:
                st.update_config(edit)
            else:
                _rename(st, name, new_name, lambda: st.update_config(edit))
        except ConfigError as e:
            return _settings_page(request, name, 400, e.errors)
    return redirect(f"/devices/{quote(new_name, safe='')}/settings", "device saved")


@contextmanager
def _device_idle(st: AppState, *names: str) -> Iterator[bool]:
    """Hold the device locks of `names` (never waiting) and yield True, or yield False when one is busy or a run is
    still queued for `names[0]`.

    While held, no run or device tool can start on the devices; a run queued for the lock still carries the old
    config, so it counts as busy too.
    """
    with ExitStack() as stack:
        yield all(stack.enter_context(st.manager.device_lock(n)) for n in sorted(set(names))) and not _run_pending(
            st, names[0]
        )


def device_busy(st: AppState, name: str) -> bool:
    """A run or device tool holds the device lock right now, or a run is queued for the device."""
    with _device_idle(st, name) as idle:
        return not idle


def _run_pending(st: AppState, name: str) -> bool:
    """A run is active on the device or still queued for it (a run row that has not finished)."""
    if name in st.manager.active():
        return True
    with st.sessions() as s:
        return bool(s.scalar(select(exists().where(Run.device == name, Run.status == "running"))))


def _rename(st: AppState, old: str, new: str, save: Callable[[], None]) -> None:
    """Rename a device in the config (`save`) and move its history (DB rows, backups folder) to the new name.

    Refused (ConfigError) when the new name already has history of its own, e.g. from a removed device: the two
    histories cannot be told apart once merged. The rows move in one transaction committed only after the config
    is saved; the backups folder moves back when the save fails.
    """
    if not IDENT_RE.fullmatch(new) or (st.config is not None and any(d.name == new for d in st.config.devices)):
        # an invalid or duplicate name: the config check refuses it before any history (or folder) moves
        save()
        return
    base = st.settings.backups_dir
    src, dst = base / old, base / new
    with st.sessions() as s:
        taken = dst.exists() or any(
            s.scalar(select(exists().where(col == new)))
            for col in (Run.device, Snapshot.device, DeviceStatus.device, BackupRow.device, LogRow.device)
        )
        if taken:
            raise ConfigError([f"{new} still has history from an earlier device: pick another name"])
        for model in (Run, Snapshot, BackupRow, LogRow):
            s.execute(update(model).where(model.device == old).values(device=new))
        for row in s.scalars(select(BackupRow).where(BackupRow.device == new)):
            p = Path(row.path)
            if p.parent == src:
                row.path = str(dst / p.name)
        s.execute(update(DeviceStatus).where(DeviceStatus.device == old).values(device=new))
        moved = src.is_dir()
        if moved:
            src.rename(dst)
        try:
            save()
        except BaseException:
            s.rollback()
            if moved:
                dst.rename(src)
            raise
        s.commit()
    _move_restore_specs(st, src, dst)
    log.info("device %s renamed to %s; its history moved along", old, new)


def _move_restore_specs(st: AppState, src: Path, dst: Path) -> None:
    """Point the remembered restore specs (the run page's "Apply this restore") at the moved backups folder."""
    manager = st.manager
    with manager._guard:  # RunManager has no accessor for this; its guard is what protects `_restores`
        for run_id, spec in manager._restores.items():
            if spec.backup_path is not None and spec.backup_path.parent == src:
                manager._restores[run_id] = dataclasses.replace(spec, backup_path=dst / spec.backup_path.name)


@router.post("/devices/{name}/delete")
def delete_device(request: Request, name: str, cfgd: Annotated[Config, Depends(require_config)]) -> Response:
    st = get_state(request)
    try:
        cfgd.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None
    # like an edit: no run or device tool may be working on the device while it goes away
    with _device_idle(st, name) as idle:
        if not idle:
            return _settings_page(request, name, 409, [f"a run is active on {name}: remove it once it is done"])
        st.update_config(lambda c: _with(c, lambda c: setattr(c, "devices", [d for d in c.devices if d.name != name])))
    return redirect("/devices", f"removed device {name}")


@router.post("/devices/{name}/run")
def run_device(
    request: Request, name: str, kind: Annotated[str, Query()], cfgd: Annotated[Config, Depends(require_config)]
) -> Response:
    if kind not in ("plan", "apply", "backup", "check"):
        raise HTTPException(400, "kind must be plan, apply, backup or check")
    try:
        cfgd.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None
    st = get_state(request)
    try:
        run_id = st.manager.start(RunRequest(kind=kind, device=name, trigger="manual"))  # type: ignore[arg-type]
    except RunBusy as e:
        return redirect(f"/devices/{quote(name, safe='')}", str(e))
    return redirect(f"/runs/{run_id}")
