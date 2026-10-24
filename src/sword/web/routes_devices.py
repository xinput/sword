import json
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import func, select

from sword.config import Config, ConfigError, Device
from sword.db import DeviceStatus, Run, Snapshot, StepRow
from sword.executor import RunRequest
from sword.runs import RunBusy
from sword.web.deps import AppState, get_state, redirect, render, require_config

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


def _badge_ctx(row: DeviceStatus | None) -> dict:
    label, css = badge(row)
    return {"label": label, "css": css, "run_id": row.last_run_id if row else None}


@router.get("/")
def index() -> Response:
    return redirect("/devices")


def _device_rows(st: AppState) -> list[dict]:
    rows = []
    if st.config is None:
        return rows
    with st.sessions() as s:
        for d in st.config.devices:
            snap = s.scalars(
                select(Snapshot).where(Snapshot.device == d.name).order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
            ).first()
            last = s.scalars(select(Run).where(Run.device == d.name).order_by(Run.id.desc())).first()
            # the latest normal plan: a restore plan lists the way back, not changes the profile still needs
            plan = next(
                (
                    r
                    for r in s.scalars(
                        select(Run).where(Run.device == d.name, Run.kind == "plan").order_by(Run.id.desc())
                    )
                    if st.manager.restore_spec(r.id) is None
                ),
                None,
            )
            pending = None
            if plan is not None:
                pending = s.scalar(
                    select(func.count())
                    .select_from(StepRow)
                    .where(StepRow.run_id == plan.id, StepRow.status == "planned")
                )
            online = "–" if last is None else ("no" if last.status == "unreachable" else "yes")
            # only configured devices are listed, so a removed device's status row never shows
            badge_ctx = _badge_ctx(s.get(DeviceStatus, d.name))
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
) -> Response:
    st = get_state(request)
    try:
        st.update_config(
            lambda c: _with(c, lambda c: c.devices.append(Device(name=name, host=host, port=port, profile=profile)))
        )
    except ConfigError as e:
        form = {"name": name, "host": host, "port": port, "profile": profile}
        return _list_page(request, 400, e.errors, form)
    return redirect("/devices", f"added device {name}")


def _with(c: Config, fn) -> Config:
    fn(c)
    return c


def _snapshot_and_runs(st: AppState, name: str):
    with st.sessions() as s:
        snap = s.scalars(
            select(Snapshot).where(Snapshot.device == name).order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
        ).first()
        runs = list(s.scalars(select(Run).where(Run.device == name).order_by(Run.id.desc()).limit(20)))
        status = s.get(DeviceStatus, name)
        drift = json.loads(status.drift) if status else []
        updates = json.loads(status.updates) if status else []
        warnings = json.loads(status.warnings) if status else []
        stale = status is not None and not status.reachable
        ctx = {"badge": _badge_ctx(status), "drift": drift, "updates": updates, "warnings": warnings, "stale": stale}
        return snap, runs, ctx


def _detail_page(request: Request, name: str, status_code: int = 200, errors: list[str] | None = None):
    st = get_state(request)
    if st.config is None:
        raise HTTPException(404, "unknown device")
    try:
        device = st.config.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None
    snap, runs, status = _snapshot_and_runs(st, name)
    return render(
        request, "device.html", status_code, device=device, snapshot=snap, runs=runs, status=status, errors=errors or []
    )


@router.get("/devices/{name}")
def device_detail(request: Request, name: str) -> Response:
    return _detail_page(request, name)


@router.post("/devices/{name}/edit")
def edit_device(
    request: Request,
    name: str,
    new_name: Annotated[str, Form(alias="name")],
    host: Annotated[str, Form()],
    profile: Annotated[str, Form()],
    cfgd: Annotated[Config, Depends(require_config)],
    port: Annotated[int, Form()] = 5555,
) -> Response:
    st = get_state(request)
    try:
        cfgd.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None

    def edit(c: Config) -> Config:
        c.devices = [
            Device(name=new_name, host=host, port=port, profile=profile) if d.name == name else d for d in c.devices
        ]
        return c

    try:
        st.update_config(edit)
    except ConfigError as e:
        return _detail_page(request, name, 400, e.errors)
    return redirect(f"/devices/{quote(new_name, safe='')}", "device saved")


@router.post("/devices/{name}/delete")
def delete_device(request: Request, name: str, cfgd: Annotated[Config, Depends(require_config)]) -> Response:
    st = get_state(request)
    try:
        cfgd.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None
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
