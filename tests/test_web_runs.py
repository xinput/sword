import json
import time

from sword.db import Run, StepRow


def state(client):
    return client.app.state.sword


def wait_done(client, run_id: int) -> str:
    for _ in range(100):
        with state(client).sessions() as s:
            run = s.get(Run, run_id)
            if run.status != "running":
                return run.status
        time.sleep(0.1)
    raise AssertionError("run did not finish")


def seed(client):
    with state(client).sessions() as s:
        a = Run(trigger="manual", kind="plan", device="Lounge", status="ok")
        b = Run(trigger="schedule", kind="apply", device="Other", status="failed", summary="boom")
        s.add_all([a, b])
        s.flush()
        s.add(StepRow(run_id=a.id, seq=1, action="disable", target="com.x.y", status="planned"))
        s.commit()
        return a.id, b.id


def test_runs_list_and_filters(make_client) -> None:
    client = make_client()
    a, b = seed(client)
    link_a, link_b = f'href="/runs/{a}"', f'href="/runs/{b}"'
    r = client.get("/activity")
    assert link_a in r.text and link_b in r.text
    r = client.get("/activity?device=Lounge")
    assert link_a in r.text and link_b not in r.text
    r = client.get("/activity?status=failed")
    assert link_b in r.text and link_a not in r.text
    r = client.get("/activity?trigger=schedule")
    assert link_b in r.text and link_a not in r.text
    assert "Plan all" in r.text and "Apply all" in r.text


def test_run_detail_shows_steps(make_client) -> None:
    client = make_client()
    a, _ = seed(client)
    r = client.get(f"/runs/{a}")
    assert r.status_code == 200
    assert "com.x.y" in r.text and "disable" in r.text
    assert client.get("/runs/9999").status_code == 404


def test_run_all_starts_one_run_per_device(make_client) -> None:
    client = make_client()
    r = client.post("/runs/all?kind=plan")
    assert r.status_code == 303 and r.headers["location"] == "/activity"
    with state(client).sessions() as s:
        from sqlalchemy import select

        runs = s.scalars(select(Run)).all()
    assert len(runs) == 2
    for run in runs:
        wait_done(client, run.id)
    assert client.post("/runs/all?kind=restore").status_code == 400


def test_sse_streams_events_and_final_status(make_client) -> None:
    client = make_client()
    name = state(client).config.devices[0].name
    loc = client.post(f"/devices/{name}/run?kind=plan").headers["location"]
    run_id = int(loc.rsplit("/", 1)[1])
    with client.stream("GET", f"/runs/{run_id}/events") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        body = "".join(r.iter_text())
    final = wait_done(client, run_id)
    assert "event: end" in body
    tail = body.rsplit("event: end", 1)[1]
    assert f"data: {final}" in tail
    first = next(line for line in body.splitlines() if line.startswith("data: {"))
    ev = json.loads(first[len("data: ") :])
    assert set(ev) == {"ts", "device", "level", "message", "step_id", "status"}
    assert ev["device"] == name


def test_sse_finished_run_without_history_ends_immediately(make_client) -> None:
    client = make_client()
    a, _ = seed(client)
    with client.stream("GET", f"/runs/{a}/events") as r:
        body = "".join(r.iter_text())
    assert "event: end" in body and "data: ok" in body
    assert client.get("/runs/9999/events").status_code == 404


def seed_checks(client):
    with state(client).sessions() as s:
        empty = Run(trigger="schedule", kind="check", device="Lounge", status="ok")
        full = Run(trigger="schedule", kind="check", device="Lounge", status="changed")
        s.add_all([empty, full])
        s.flush()
        s.add(StepRow(run_id=full.id, seq=1, action="disable", target="com.x.y", status="planned"))
        s.commit()
        return empty.id, full.id


def test_runs_hides_empty_checks_by_default(make_client) -> None:
    client = make_client()
    empty, full = seed_checks(client)
    r = client.get("/activity")
    assert f'href="/runs/{full}"' in r.text and f'href="/runs/{empty}"' not in r.text


def test_runs_show_checks_toggle(make_client) -> None:
    client = make_client()
    empty, full = seed_checks(client)
    r = client.get("/activity?show_checks=1")
    assert f'href="/runs/{full}"' in r.text and f'href="/runs/{empty}"' in r.text
    assert "Show empty checks" in r.text


def test_runs_kind_filter(make_client) -> None:
    client = make_client()
    a, b = seed(client)
    r = client.get("/activity?kind=apply")
    assert f'href="/runs/{b}"' in r.text and f'href="/runs/{a}"' not in r.text


def test_failed_empty_check_stays_visible(make_client) -> None:
    client = make_client()
    empty, _ = seed_checks(client)
    with state(client).sessions() as s:
        failed = Run(trigger="schedule", kind="check", device="Lounge", status="unreachable")
        s.add(failed)
        s.commit()
        failed = failed.id
    r = client.get("/activity")
    assert f'href="/runs/{failed}"' in r.text and f'href="/runs/{empty}"' not in r.text


def test_kind_check_filter_shows_empty_checks(make_client) -> None:
    client = make_client()
    empty, full = seed_checks(client)
    r = client.get("/activity?kind=check")
    assert f'href="/runs/{empty}"' in r.text and f'href="/runs/{full}"' in r.text


def test_run_all_reports_busy_devices(make_client) -> None:
    client = make_client()
    m = state(client).manager

    def start_all(kind, trigger, busy=None):
        busy.append("Lounge")
        return [1]

    m.start_all = start_all
    client.post("/runs/all?kind=apply")
    assert "busy, skipped: Lounge" in client.get("/activity").text
