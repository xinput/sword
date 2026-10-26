"""Log viewer: events of all runs, newest first."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import select

from sword.db import LogRow
from sword.web.deps import get_state, moved, render

router = APIRouter()
PAGE_SIZE = 200
LEVELS = ("info", "warn", "error")


@router.get("/logs")
def logs_moved(request: Request) -> Response:
    return moved(request, "/activity/logs")


@router.get("/activity/logs")
def logs(
    request: Request,
    level: str = "",
    device: str = "",
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    if level and level not in LEVELS:
        raise HTTPException(400, "level must be info, warn or error")
    st = get_state(request)
    q = select(LogRow).order_by(LogRow.ts.desc(), LogRow.id.desc())
    if level:
        q = q.where(LogRow.level == level)
    if device:
        q = q.where(LogRow.device == device)
    with st.sessions() as s:
        rows = list(s.scalars(q.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1)))
        names = sorted({d for d in s.scalars(select(LogRow.device).distinct()) if d})
    names = sorted(set(names) | {d.name for d in (st.config.devices if st.config else [])})
    return render(
        request,
        "activity_logs.html",
        rows=rows[:PAGE_SIZE],
        has_next=len(rows) > PAGE_SIZE,
        page=page,
        levels=LEVELS,
        devices=names,
        f={"level": level, "device": device},
    )
