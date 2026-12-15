import json
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import exists, select
from sse_starlette.sse import EventSourceResponse

from sword.config import Config
from sword.db import Run, StepRow
from sword.executor import Event
from sword.web import labels
from sword.web.deps import get_state, moved, redirect, render, require_config

router = APIRouter()
STATUSES = ("running", "ok", "changed", "partial", "failed", "unreachable", "aborted")
TRIGGERS = ("manual", "schedule")
KINDS = ("plan", "apply", "backup", "restore", "check")


@router.get("/runs")
def runs_moved(request: Request) -> Response:
    return moved(request, "/activity")


@router.get("/activity")
def runs(
    request: Request, device: str = "", status: str = "", trigger: str = "", kind: str = "", show_checks: str = ""
) -> Response:
    st = get_state(request)
    q = select(Run).order_by(Run.id.desc()).limit(200)
    for column, value in ((Run.device, device), (Run.status, status), (Run.trigger, trigger), (Run.kind, kind)):
        if value:
            q = q.where(column == value)
    if not show_checks and kind != "check":
        # checks that ran fine and found nothing would drown the list; failed or unreachable checks stay visible
        q = q.where((Run.kind != "check") | (Run.status != "ok") | exists().where(StepRow.run_id == Run.id))
    with st.sessions() as s:
        rows = list(s.scalars(q))
        # a plan's stored "21 planned" reads "21 changes planned"; a check plans nothing: "19 drift, 2 updates"
        planning = [r.id for r in rows if r.kind in ("plan", "check") and r.status not in labels.UNFINISHED]
        found: dict[int, list[StepRow]] = {i: [] for i in planning}
        if planning:
            for step in s.scalars(select(StepRow).where(StepRow.run_id.in_(planning), StepRow.status == "planned")):
                found[step.run_id].append(step)
        temporary_imes = st.config.temporary_imes if st.config else labels.DEFAULT_TEMP
        summaries = {r.id: labels.run_result(r, found.get(r.id, []), temporary_imes) for r in rows}
        names = sorted(set(s.scalars(select(Run.device))) | {d.name for d in (st.config.devices if st.config else [])})
    return render(
        request,
        "activity.html",
        runs=rows,
        summaries=summaries,
        devices=names,
        statuses=STATUSES,
        triggers=TRIGGERS,
        kinds=KINDS,
        f={"device": device, "status": status, "trigger": trigger, "kind": kind, "show_checks": bool(show_checks)},
    )


@router.post("/runs/all")
def run_all(request: Request, kind: Annotated[str, Query()], _: Annotated[Config, Depends(require_config)]) -> Response:
    if kind not in ("plan", "apply", "check"):
        raise HTTPException(400, "kind must be plan, apply or check")
    busy: list[str] = []
    ids = get_state(request).manager.start_all(kind, "manual", busy)
    msg = f"started {len(ids)} {kind} run{'s' if len(ids) != 1 else ''}"
    if busy:
        msg += f"; busy, skipped: {', '.join(busy)}"
    return redirect("/activity", msg)


@router.get("/runs/{run_id}")
def run_detail(request: Request, run_id: int) -> Response:
    with get_state(request).sessions() as s:
        run = s.get(Run, run_id)
        if run is None:
            raise HTTPException(404, "unknown run")
        steps = list(run.steps)
    restore = None
    spec = get_state(request).manager.restore_spec(run_id)
    if run.kind == "plan" and run.status != "running" and spec is not None:
        restore = {
            "source": spec.source,
            "backup": spec.backup_path.name if spec.backup_path else "",
            "include_ota": spec.include_ota,
        }
    return render(request, "run.html", run=run, steps=steps, restore=restore)


def _payload(ev: Event) -> str:
    return json.dumps(
        {
            "ts": ev.ts.isoformat(),
            "device": ev.device,
            "level": ev.level,
            "message": ev.message,
            "step_id": ev.step_id,
            "status": ev.status,
        }
    )


@router.get("/runs/{run_id}/events")
async def run_events(request: Request, run_id: int) -> EventSourceResponse:
    st = get_state(request)
    with st.sessions() as s:
        if s.get(Run, run_id) is None:
            raise HTTPException(404, "unknown run")

    async def stream() -> AsyncIterator[dict[str, str]]:
        async for ev in st.manager.subscribe(run_id):
            yield {"data": _payload(ev)}
        with st.sessions() as s:
            run = s.get(Run, run_id)
            status = run.status if run else "unknown"
        yield {"event": "end", "data": status}

    return EventSourceResponse(stream())
