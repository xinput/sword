"""Device tools: dashboard, package explorer and file browser."""

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select

from sword.config import Device
from sword.db import Snapshot
from sword.devtools import dashboard as dash
from sword.devtools.live import DeviceOffline
from sword.web.deps import AppState, get_state, render, templates

router = APIRouter()

templates.env.filters["uptime"] = dash.fmt_uptime
templates.env.filters["celsius"] = dash.fmt_celsius
templates.env.filters["kb"] = dash.fmt_kb


def _device(st: AppState, name: str) -> Device:
    if st.config is None:
        raise HTTPException(404, "unknown device")
    try:
        return st.config.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None


def _dashboard_ctx(st: AppState, device: Device) -> dict:
    """Live read for the dashboard; an offline device gives the reason and the latest snapshot's age."""
    try:
        return {"dash": dash.read_dashboard(st.manager.adb, device, st.config), "offline": None, "snapshot_age": None}
    except DeviceOffline as e:
        with st.sessions() as s:
            snap = s.scalars(
                select(Snapshot)
                .where(Snapshot.device == device.name)
                .order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
            ).first()
        age = None
        if snap is not None:
            taken = snap.taken_at if snap.taken_at.tzinfo else snap.taken_at.replace(tzinfo=UTC)
            age = {"taken_at": snap.taken_at, "ago": dash.fmt_uptime((datetime.now(UTC) - taken).total_seconds())}
        return {"dash": None, "offline": e.reason, "snapshot_age": age}


@router.get("/devices/{name}/dashboard")
def device_dashboard(request: Request, name: str) -> Response:
    st = get_state(request)
    device = _device(st, name)
    # the page itself never waits for the device: the partial loads on `load`
    return render(request, "device_dashboard.html", device=device)


@router.get("/devices/{name}/dashboard/live")
def device_dashboard_live(request: Request, name: str) -> Response:
    st = get_state(request)
    device = _device(st, name)
    return render(request, "partials/dashboard_live.html", device=device, **_dashboard_ctx(st, device))
