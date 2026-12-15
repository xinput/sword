# ruff: noqa: F811 - the imported fixtures are parameters here
"""Rollback blocks: only blocks a rollback added are taken back out, never one another rollback in flight or the
user still wants, nor one whose device was already changed by a failed run. Deleted apps, tag targets."""

from types import SimpleNamespace

import pytest
from test_web_apps import (  # noqa: F401 - client and rb are fixtures
    RollbackSources,
    _runs,
    _skip,
    client,
    hist,
    patch_start,
    rb,
    state,
)

from sword.db import Snapshot, StepRow
from sword.web import routes_apps


@pytest.fixture(autouse=True)
def no_claims():
    routes_apps._claims.clear()
    yield
    assert routes_apps._claims == {}  # every rollback released its claims
    routes_apps._claims.clear()


def block(st, *versions):
    st.update_config(lambda c: routes_apps._add_skip(c, "smarttube", list(versions)))


def test_overlapping_rollback_keeps_the_block_it_still_needs(rb) -> None:
    st = state(rb)
    a, b = _runs(rb, "failed", "changed")
    # A blocked 30.0 (and owns it); B rolls another device off 30.0 while it is blocked already
    routes_apps._claim("smarttube", ["30.0"], ["30.0"])
    block(st, "30.0")
    routes_apps._claim("smarttube", ["30.0"], [])
    # A failed: B is still in flight, so the block stays
    assert routes_apps._settle_blocks(st, "smarttube", {"Lounge": a}, {"Lounge": "30.0"}, ["30.0"], claimed=True) == []
    assert _skip(rb) == ["30.0"]
    # B rolled its device back: the block stays for good
    assert (
        routes_apps._settle_blocks(st, "smarttube", {"Study": b}, {"Study": "30.0"}, [], wanted=["30.0"], claimed=True)
        == []
    )
    assert _skip(rb) == ["30.0"]


def test_overlapping_rollbacks_that_both_failed_take_the_block_out(rb) -> None:
    st = state(rb)
    a, b = _runs(rb, "failed", "failed")
    routes_apps._claim("smarttube", ["30.0"], ["30.0"])
    block(st, "30.0")
    routes_apps._claim("smarttube", ["30.0"], [])
    assert routes_apps._settle_blocks(st, "smarttube", {"Lounge": a}, {"Lounge": "30.0"}, ["30.0"], claimed=True) == []
    dropped = routes_apps._settle_blocks(
        st, "smarttube", {"Study": b}, {"Study": "30.0"}, [], wanted=["30.0"], claimed=True
    )
    assert dropped == ["30.0"] and _skip(rb) == []


def test_a_block_the_user_already_had_is_never_taken_out(rb) -> None:
    st = state(rb)
    block(st, "30.0")  # the user's
    (rid,) = _runs(rb, "failed")
    assert routes_apps._settle_blocks(st, "smarttube", {"Lounge": rid}, {"Lounge": "30.0"}, [], wanted=["30.0"]) == []
    assert _skip(rb) == ["30.0"]


def test_a_block_the_user_removed_and_added_again_is_theirs(rb) -> None:
    st = state(rb)
    (rid,) = _runs(rb, "failed")
    routes_apps._claim("smarttube", ["30.0"], ["30.0"])
    block(st, "30.0")
    assert rb.post("/apps/smarttube/skip/remove", data={"version": "30.0"}).status_code == 303
    block(st, "30.0")  # the user blocks it again by hand
    assert (
        routes_apps._settle_blocks(st, "smarttube", {"Lounge": rid}, {"Lounge": "30.0"}, ["30.0"], claimed=True) == []
    )
    assert _skip(rb) == ["30.0"]


def test_a_block_removed_meanwhile_is_noticed_while_waiting(rb) -> None:
    import threading
    import time

    from sword.db import Run

    st = state(rb)
    (rid,) = _runs(rb, "running")
    routes_apps._claim("smarttube", ["30.0"], ["30.0"])
    block(st, "30.0")
    out: list = []
    t = threading.Thread(
        target=lambda: out.append(
            routes_apps._settle_blocks(
                st, "smarttube", {"Lounge": rid}, {"Lounge": "30.0"}, ["30.0"], 0.01, 5, claimed=True
            )
        )
    )
    t.start()
    # e.g. the config editor: the user takes the block out, then blocks the version again by hand
    st.update_config(lambda c: routes_apps._drop_skip(c, "smarttube", ["30.0"]))
    deadline = time.monotonic() + 5
    while routes_apps._claims[("smarttube", "30.0")].owned and time.monotonic() < deadline:
        time.sleep(0.01)
    block(st, "30.0")
    with st.sessions() as s:
        s.get(Run, rid).status = "failed"
        s.commit()
    t.join(5)
    assert out == [[]] and _skip(rb) == ["30.0"]


def test_failed_rollback_that_already_uninstalled_keeps_the_block(rb) -> None:
    st = state(rb)
    (rid,) = _runs(rb, "failed")
    block(st, "30.0")
    with st.sessions() as s:
        s.add(StepRow(run_id=rid, seq=1, step_id="uninstall_pkg:x", action="uninstall_pkg", target="x", status="ok"))
        s.commit()
    assert routes_apps._settle_blocks(st, "smarttube", {"Lounge": rid}, {"Lounge": "30.0"}, ["30.0"]) == []
    assert _skip(rb) == ["30.0"]  # the next apply must not reinstall the blocked version


def test_failed_rollback_whose_device_lost_the_version_keeps_the_block(rb) -> None:
    st = state(rb)
    (rid,) = _runs(rb, "failed")
    block(st, "30.0")
    with st.sessions() as s:
        s.add(Snapshot(device="Lounge", abi="arm64-v8a", app_versions={}))  # re-read after the failure: gone
        s.commit()
    assert routes_apps._settle_blocks(st, "smarttube", {"Lounge": rid}, {"Lounge": "30.0"}, ["30.0"]) == []
    assert _skip(rb) == ["30.0"]


def test_failed_rollback_that_changed_nothing_takes_its_block_out(rb) -> None:
    st = state(rb)
    (rid,) = _runs(rb, "failed")
    block(st, "30.0")
    with st.sessions() as s:
        s.add(Snapshot(device="Lounge", abi="arm64-v8a", app_versions={"smarttube": "30.0"}))
        s.commit()
    assert routes_apps._settle_blocks(st, "smarttube", {"Lounge": rid}, {"Lounge": "30.0"}, ["30.0"]) == ["30.0"]
    assert _skip(rb) == []


def test_submit_claims_and_settles(rb, monkeypatch) -> None:
    import time

    monkeypatch.setattr(routes_apps, "BLOCK_POLL", 0.01)
    (rid,) = _runs(rb, "failed")
    state(rb).manager.start_many = lambda reqs: ([rid], [])
    r = rb.post("/apps/smarttube/rollback", data={"target": "tag:29.0", "device": "Lounge", "block": "1"})
    assert r.status_code == 303
    deadline = time.monotonic() + 5
    while (routes_apps._claims or _skip(rb)) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _skip(rb) == []


def test_rollback_of_an_app_deleted_meanwhile_is_404(rb) -> None:
    st = state(rb)
    patch_start(rb)
    st.update_config = lambda fn: fn(SimpleNamespace(apps={}))
    r = rb.post("/apps/smarttube/rollback", data={"target": "tag:29.0", "device": "Lounge", "block": "1"})
    assert r.status_code == 404


def test_rollback_form_offers_cached_github_versions_by_tag(rb) -> None:
    st = state(rb)
    st.sources = RollbackSources(
        cached=[("29.0", "arm64-v8a", "u29"), ("27.0", "universal", "u27")],
        history=[hist("v29.0", "u29", cached="29.0")],
    )
    t = rb.get("/apps/smarttube/rollback").text
    assert 'value="tag:v29.0"' in t and 'value="29.0"' not in t
    assert 'value="27.0"' in t  # not a release of the history: by version
    calls = patch_start(rb)
    # the versionName of a cached release is still accepted, and sent on as its tag
    assert rb.post("/apps/smarttube/rollback", data={"target": "29.0", "device": "Lounge"}).status_code == 303
    assert calls[0][0].rollback.target == "tag:v29.0"
