"""Regression tests for web-layer review findings: device rename/delete, flash cookies, live partials, back_url."""

from sword.db import LogRow, Run
from sword.executor import RestoreSpec


def state(client):
    return client.app.state.sword


def _edit(client, current, **fields):
    d = state(client).config.device(current)
    data = {"name": d.name, "host": d.host, "port": str(d.port), "profile": d.profile, **fields}
    return client.post(f"/devices/{current}/edit", data=data)


# -- rename and delete ----------------------------------------------------------------------


def test_rename_moves_remembered_restore_specs(make_client) -> None:
    client = make_client()
    st = state(client)
    name = st.config.devices[0].name
    old = st.settings.backups_dir / name
    old.mkdir(parents=True)
    (old / "b1.json").write_text("{}")
    other = st.settings.backups_dir / "Other" / "b2.json"
    st.manager._restores[1] = RestoreSpec("backup", old / "b1.json")
    st.manager._restores[2] = RestoreSpec("backup", other)
    st.manager._restores[3] = RestoreSpec("profile", None)
    assert _edit(client, name, name="Renamed").status_code == 303
    assert st.manager.restore_spec(1) == RestoreSpec("backup", st.settings.backups_dir / "Renamed" / "b1.json")
    assert st.manager.restore_spec(2) == RestoreSpec("backup", other)
    assert st.manager.restore_spec(3) == RestoreSpec("profile", None)


def test_rename_onto_leftover_log_history_is_refused(make_client) -> None:
    client = make_client()
    st = state(client)
    name = st.config.devices[0].name
    with st.sessions() as s:
        s.add(LogRow(level="info", device="Gone", message="from a removed device"))
        s.commit()
    r = _edit(client, name, name="Gone")
    assert r.status_code == 400 and "history" in r.text
    assert name in [d.name for d in st.config.devices]


def test_delete_refused_while_device_lock_held(make_client) -> None:
    client = make_client()
    st = state(client)
    name = st.config.devices[0].name
    with st.manager.device_lock(name) as held:
        assert held
        r = client.post(f"/devices/{name}/delete")
    assert r.status_code == 409 and "a run is active" in r.text
    assert name in [d.name for d in st.config.devices]


def test_delete_refused_while_run_queued(make_client) -> None:
    client = make_client()
    st = state(client)
    name = st.config.devices[0].name
    with st.sessions() as s:
        s.add(Run(trigger="schedule", kind="apply", device=name, status="running"))
        s.commit()
    assert client.post(f"/devices/{name}/delete").status_code == 409
    assert name in [d.name for d in st.config.devices]
    with st.manager.device_lock(name) as held:
        assert held  # the refusal let go of the lock


# -- the flash survives htmx partial requests ---------------------------------------------


def test_htmx_partial_does_not_consume_the_flash(make_client) -> None:
    client = make_client()
    client.cookies.set("flash", "saved")
    r = client.get("/devices", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "saved" not in r.text
    assert "flash" not in r.headers.get("set-cookie", "")
    r = client.get("/devices")
    assert "saved" in r.text
    assert 'flash=""' in r.headers.get("set-cookie", "")  # the full page shows it once, then it is gone


# -- live partials answer htmx with a 200 error partial -------------------------------------


def _boom(*a, **k):
    raise RuntimeError("parser fell over")


LIVE_PARTS = [
    ("dashboard/live", 'id="live"', "every 10s"),
    ("live/tiles", None, None),
    ("card/live", 'class="live-facts"', "every 30s"),
    ("packages/live", 'id="packages"', None),
]


def test_live_partials_answer_htmx_errors_with_200(make_client, monkeypatch, caplog) -> None:
    import pytest

    from sword.devtools import dashboard, packages

    monkeypatch.setattr(dashboard, "read_dashboard", _boom)
    monkeypatch.setattr(packages, "read_packages", _boom)
    client = make_client()
    name = state(client).config.devices[0].name
    for part, wrapper, poll in LIVE_PARTS:
        r = client.get(f"/devices/{name}/{part}", headers={"HX-Request": "true"})
        assert r.status_code == 200, part
        assert f"Reading {name} failed" in r.text and "parser fell over" not in r.text
        if wrapper:
            assert wrapper in r.text, part
        if poll:
            assert f'hx-get="/devices/{name}/{part}"' in r.text and poll in r.text  # keeps polling
        # not htmx: the error stays an error
        with pytest.raises(RuntimeError):
            client.get(f"/devices/{name}/{part}")
    assert "parser fell over" in caplog.text


# -- back_url: Referer path only, under the root path ---------------------------------------


def _back(referer: str, root_path: str = "", host: str = "sword.lan") -> str:
    from starlette.requests import Request

    from sword.web.app import back_url

    headers = [(b"host", host.encode())] + ([(b"referer", referer.encode())] if referer else [])
    scope = {"type": "http", "method": "POST", "path": "/x", "root_path": root_path, "headers": headers}
    return back_url(Request(scope))


def test_back_url_ignores_the_referer_host() -> None:
    # behind a proxy that rewrites Host, the browser's host never matches the one the app sees
    assert _back("https://tv.example.com/devices/a/files?path=%2Fsdcard", host="127.0.0.1:8000") == (
        "/devices/a/files?path=%2Fsdcard"
    )


def test_back_url_keeps_the_root_path() -> None:
    assert _back("https://tv.example.com/sword/devices/a", root_path="/sword") == "/sword/devices/a"
    assert _back("https://tv.example.com/other/app", root_path="/sword") == "/sword/"  # not our page
    assert _back("", root_path="/sword/") == "/sword/"
    assert _back("") == "/"


def test_back_url_refuses_non_local_paths() -> None:
    for ref in (
        "https://a.example//evil.example/x",
        "https://a.example/%2F%2Fevil.example",
        "https://a.example/\\\\evil.example",
        "javascript:alert(1)",
        "/relative/only",
    ):
        assert _back(ref) == "/", ref
