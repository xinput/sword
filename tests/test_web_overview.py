from sword.db import DeviceStatus, Run, StepRow

LEANKEY_PKG = "org.liskovsoft.androidtv.rukeyboard"


def state(client):
    return client.app.state.sword


def test_home_renders_overview(make_client):
    client = make_client()
    r = client.get("/")
    assert r.status_code == 200 and "<h1>Overview</h1>" in r.text
    assert r.text.count('class="card device-card"') == 2
    assert 'hx-get="/devices/Study/card/live"' in r.text
    for k in ("check", "plan", "apply"):
        assert f'action="/runs/all?kind={k}"' in r.text
    assert 'href="/profiles/shield/debloat"' in r.text  # profile tiles


def test_run_all_check(make_client):
    client = make_client()
    kinds = []
    state(client).manager.start_all = lambda kind, trigger, busy=None: kinds.append(kind) or [1]
    r = client.post("/runs/all?kind=check")
    assert r.status_code == 303 and r.headers["location"] == "/activity" and kinds == ["check"]


def test_drift_reason_in_plain_words(make_client):
    client = make_client()
    item = {"step_id": "s", "action": "set_ime", "target": "leankey", "before": "x/.Y", "after": LEANKEY_PKG}
    with state(client).sessions() as s:
        s.add(DeviceStatus(device="Study", reachable=True, drift=f"[{__import__('json').dumps(item)}]"))
        s.commit()
    assert "Keyboard is not LeanKey. Apply switches it back." in client.get("/").text


def test_recent_activity_summary(make_client):
    client = make_client()
    with state(client).sessions() as s:
        run = Run(device="Study", kind="plan", trigger="manual", status="ok", summary="1 planned")
        s.add(run)
        s.flush()
        s.add(StepRow(run_id=run.id, seq=0, action="set_ime", target="leankey", after=LEANKEY_PKG, status="planned"))
        s.commit()
    t = client.get("/").text
    assert "Plan on Study" in t and "1 change planned: set keyboard to LeanKey" in t


def test_home_with_invalid_config(make_client):
    client = make_client("devices:\n  - {name: A, host: h, profile: missing}\n")
    r = client.get("/")
    assert r.status_code == 200 and "config.yaml is invalid" in r.text


def test_home_never_calls_adb(make_client):
    client = make_client()
    client.get("/")
    assert state(client).manager.adb.calls == []


def test_card_live_partial_offline(make_client):
    client = make_client()
    state(client).manager.adb.states = ["offline"]
    assert "unreachable" in client.get("/devices/Study/card/live").text
