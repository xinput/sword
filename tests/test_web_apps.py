from pathlib import Path

import httpx
import pytest
import respx
import yaml

from sword.config import GithubSource
from sword.sources import SourceError, Sources
from sword.web.routes_apps import detect_url, slugify, unique_id

FIX = Path(__file__).parent / "fixtures"
APK_URL = "https://example.com/dl/test.apk"  # fixture APK: org.example.test 1.2.3


def state(client):
    return client.app.state.sword


@pytest.fixture
def client(make_client, tmp_path):
    with respx.mock, httpx.Client(follow_redirects=True) as http:  # any unmocked request fails: no real network
        c = make_client()
        state(c).sources = Sources(tmp_path / "srccache", None, http)
        yield c


def serve_apk() -> None:
    respx.get(APK_URL).respond(content=(FIX / "apk" / "test.apk").read_bytes())


def form(**kw) -> dict:
    base = {"name": "Test App", "package": "org.example.test", "kind": "url", "url": APK_URL}
    return base | kw


def test_slug_and_unique_id() -> None:
    assert slugify("  Tv Bro!! (beta) ") == "tv-bro-beta"
    assert unique_id("SmartTube", {"smarttube"}) == "smarttube-2"
    assert unique_id("SmartTube", {"smarttube", "smarttube-2"}) == "smarttube-3"
    assert len(slugify("a" * 100)) == 64
    with pytest.raises(Exception, match="app id"):
        unique_id("!!!", set())


def test_detect_url() -> None:
    for u in (
        "https://github.com/o/r",
        "https://github.com/o/r/",
        "https://github.com/o/r/releases",
        "https://github.com/o/r/releases/latest",
    ):
        assert detect_url(u) == ("github", "o/r")
    assert detect_url("http://example.com/a.apk") == ("url", "http://example.com/a.apk")
    for bad in ("ftp://x/y", "javascript:alert(1)", "file:///etc/passwd"):
        with pytest.raises(Exception, match="http"):
            detect_url(bad)


def test_catalog_lists_apps_and_survives_source_errors(client) -> None:
    class Failing:
        def resolve(self, app_id, app, abi):
            raise SourceError("rate limited <b>")

    state(client).sources = Failing()
    r = client.get("/apps")
    assert r.status_code == 200
    assert "SmartTube" in r.text
    assert 'title="rate limited &lt;b&gt;"' in r.text


def test_catalog_shows_latest_and_installed(client) -> None:
    from sword.db import Snapshot
    from sword.sources import Release

    seen = []

    class Stub:
        def resolve(self, app_id, app, abi):
            seen.append(abi)
            return Release(app_id, "9.9.9", "u", None)

    state(client).sources = Stub()
    dev = state(client).config.devices[0]
    with state(client).sessions() as s:
        # the executor stores versions by app id (see test_executor)
        s.add(Snapshot(device=dev.name, abi="x86_64", app_versions={"smarttube": "1.0.1"}))
        s.commit()
    r = client.get("/apps")
    assert "9.9.9" in r.text and "1.0.1" in r.text
    assert set(seen) == {"x86_64"}


ST_API = "https://api.github.com/repos/yuliskov/SmartTube/releases/latest"
ST_ARM64 = "https://github.com/yuliskov/SmartTube/releases/download/25.12/SmartTube_stable_25.12_arm64-v8a.apk"


def gh_release(name: str) -> dict:
    import json

    return json.loads((FIX / "github" / f"{name}.json").read_text())


def test_new_github_url_prefills_patterns_and_package(client) -> None:
    respx.get(ST_API).respond(json=gh_release("smarttube"))
    respx.get(ST_ARM64).respond(content=(FIX / "apk" / "test.apk").read_bytes())
    r = client.post("/apps/new", data={"url": "https://github.com/yuliskov/SmartTube/releases"})
    assert r.status_code == 200
    assert "SmartTube_stable_25.12_arm64-v8a.apk" in r.text
    assert "SmartTube_stable_[\\d.]+_{abi}\\.apk$" in r.text
    assert 'value="yuliskov/SmartTube"' in r.text
    assert 'value="org.example.test"' in r.text  # read from the APK


def test_new_github_without_apk_opens_advanced(client) -> None:
    rel = gh_release("smarttube")
    rel["assets"] = [{"name": "notes.txt", "browser_download_url": "https://github.com/o/r/notes.txt"}]
    respx.get("https://api.github.com/repos/o/r/releases/latest").respond(json=rel)
    r = client.post("/apps/new", data={"url": "https://github.com/o/r"})
    assert "has no Android APK" in r.text
    assert '<details class="advanced" data-kind="github url" open>' in r.text


def test_new_prefill_failure_keeps_form(client) -> None:
    respx.get(APK_URL).respond(status_code=404)
    r = client.post("/apps/new", data={"url": APK_URL})
    assert r.status_code == 200
    assert "enter the package by hand" in r.text
    assert 'value="https://example.com/dl/test.apk"' in r.text


def test_new_uses_apk_label_as_name(client) -> None:
    from sword.sources import ApkInfo

    serve_apk()
    srcs = state(client).sources
    srcs.apk_info = lambda path: ApkInfo("org.example.test", "1.2.3", "Example TV")
    r = client.post("/apps/new", data={"url": APK_URL})
    assert 'value="Example TV"' in r.text


def test_new_rejects_other_schemes(client) -> None:
    r = client.post("/apps/new", data={"url": "ftp://x/y.apk"})
    assert r.status_code == 400
    assert "only http(s) URLs" in r.text


def test_new_direct_url_prefills(client) -> None:
    serve_apk()
    r = client.post("/apps/new", data={"url": APK_URL})
    assert 'value="https://example.com/dl/test.apk"' in r.text
    assert 'value="org.example.test"' in r.text


def test_create_reads_empty_package_from_apk(client) -> None:
    serve_apk()
    r = client.post("/apps", data=form(package=""), follow_redirects=False)
    assert r.status_code == 303
    assert state(client).config.apps["test-app"].package == "org.example.test"


def test_create_playstore_needs_package(client) -> None:
    r = client.post("/apps", data={"name": "P", "kind": "playstore", "package": ""})
    assert r.status_code == 400
    assert "Play Store apps need a package" in r.text


def test_test_resolve_shows_package_and_version(client) -> None:
    serve_apk()
    r = client.post("/apps/test", data=form(), headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert "org.example.test" in r.text and "1.2.3" in r.text
    assert "<html" not in r.text  # partial
    assert "Would install <code>test.apk</code>" in r.text


def test_test_resolve_plain_form_fallback_and_error(client) -> None:
    respx.get(APK_URL).respond(status_code=404)
    r = client.post("/apps/test", data=form())
    assert r.status_code == 200
    assert "<html" in r.text and "test-error" in r.text


def test_create_app_ok_slug_and_collision(client) -> None:
    serve_apk()
    r = client.post("/apps", data=form(name="Smart Test"))
    assert r.status_code == 303
    assert "smart-test" in state(client).config.apps
    r = client.post("/apps", data=form(name="Smart Test"))
    assert r.status_code == 303
    assert "smart-test-2" in state(client).config.apps


def test_create_app_package_mismatch_rejected(client) -> None:
    serve_apk()
    before = state(client).settings.config_path.read_text()
    r = client.post("/apps", data=form(package="com.other.pkg"))
    assert r.status_code == 400
    assert "APK package org.example.test does not match com.other.pkg" in r.text
    assert state(client).settings.config_path.read_text() == before


def test_create_playstore_needs_no_fetch(client) -> None:
    r = client.post("/apps", data={"name": "Store App", "package": "com.store.app", "kind": "playstore"})
    assert r.status_code == 303
    assert "store-app" in state(client).config.apps


def test_create_github_without_patterns_400(client) -> None:
    r = client.post("/apps", data={"name": "G", "package": "a.b", "kind": "github", "repo": "o/r"})
    assert r.status_code == 400
    assert "pattern" in r.text


def test_create_invalid_package_400(client) -> None:
    r = client.post("/apps", data={"name": "P", "package": "nodots", "kind": "playstore"})
    assert r.status_code == 400


def test_edit_app(client) -> None:
    serve_apk()
    client.post("/apps", data=form(name="Edit Me"))
    r = client.get("/apps/edit-me/edit")
    assert r.status_code == 200 and APK_URL in r.text
    r = client.post("/apps/edit-me/edit", data=form(name="Renamed"))
    assert r.status_code == 303
    assert state(client).config.apps["edit-me"].name == "Renamed"
    r = client.post("/apps/nope/edit", data=form())
    assert r.status_code == 404


def test_delete_app_in_use_rejected_with_profile_name(client) -> None:
    before = state(client).settings.config_path.read_text()
    r = client.post("/apps/smarttube/delete")
    assert r.status_code == 400
    assert "used by profile shield" in r.text
    assert "smarttube" in state(client).config.apps
    assert state(client).settings.config_path.read_text() == before


def test_delete_keyboard_and_launcher_apps_rejected(client) -> None:
    c = state(client).config
    kb = c.profiles["shield"].keyboard
    launcher = c.profiles["shield"].launcher.app
    for app_id in (kb, launcher):
        r = client.post(f"/apps/{app_id}/delete")
        assert r.status_code == 400 and "shield" in r.text


def test_delete_unused_app(client) -> None:
    client.post("/apps", data={"name": "Gone", "package": "com.gone.app", "kind": "playstore"})
    r = client.post("/apps/gone/delete")
    assert r.status_code == 303
    assert "gone" not in state(client).config.apps


def test_assign_and_unassign(client) -> None:
    client.post("/apps", data={"name": "Extra", "package": "com.extra.app", "kind": "playstore"})
    r = client.post("/profiles/shield/apps", data={"app": "extra", "action": "add"})
    assert r.status_code == 303
    assert "extra" in state(client).config.profiles["shield"].apps
    client.post("/profiles/shield/apps", data={"app": "extra", "action": "add"})
    assert state(client).config.profiles["shield"].apps.count("extra") == 1
    r = client.post("/profiles/shield/apps", data={"app": "extra", "action": "remove"})
    assert r.status_code == 303
    assert "extra" not in state(client).config.profiles["shield"].apps


def test_assign_errors(client) -> None:
    assert client.post("/profiles/nope/apps", data={"app": "smarttube", "action": "add"}).status_code == 404
    assert client.post("/profiles/shield/apps", data={"app": "zzz", "action": "add"}).status_code == 404
    assert client.post("/profiles/shield/apps", data={"app": "smarttube", "action": "x"}).status_code == 400


def test_remove_keyboard_app_from_profile_is_config_error(client) -> None:
    kb = state(client).config.profiles["shield"].keyboard
    r = client.post("/profiles/shield/apps", data={"app": kb, "action": "remove"})
    assert r.status_code == 400
    assert "keyboard" in r.text and "apps" in r.text.split("Not saved")[1]
    assert kb in state(client).config.profiles["shield"].apps


def test_mutations_409_on_invalid_config(make_client) -> None:
    c = make_client("apps: [not valid")
    assert c.post("/apps", data=form()).status_code == 409
    assert c.post("/apps/x/delete").status_code == 409
    assert c.post("/profiles/p/apps", data={"app": "x", "action": "add"}).status_code == 409


def test_no_inline_handlers(client) -> None:
    for path in ("/apps", "/apps/new", "/apps/smarttube/edit"):
        assert " onclick=" not in client.get(path).text and " onsubmit=" not in client.get(path).text


def test_github_source_type_roundtrip(client) -> None:
    assert isinstance(state(client).config.apps["smarttube"].source, GithubSource)


class CountingSources:
    def __init__(self, fail: bool = False):
        self.calls = 0
        self.fail = fail

    def resolve(self, app_id, app, abi):
        from sword.sources import Release

        self.calls += 1
        if self.fail:
            raise SourceError("boom")
        return Release(app_id, "7.7.7", "u", None)


def n_github(client) -> int:
    from sword.config import PlaystoreSource

    return sum(not isinstance(a.source, PlaystoreSource) for a in state(client).config.apps.values())


def test_catalog_cached_between_views(client) -> None:
    stub = state(client).sources = CountingSources()
    client.get("/apps")
    first = stub.calls
    assert first == n_github(client)
    assert "7.7.7" in client.get("/apps").text
    assert stub.calls == first


def test_catalog_caches_errors_too(client) -> None:
    stub = state(client).sources = CountingSources(fail=True)
    client.get("/apps")
    first = stub.calls
    r = client.get("/apps")
    assert stub.calls == first and 'title="boom"' in r.text


def test_refresh_clears_cache_and_needs_config(client, make_client) -> None:
    stub = state(client).sources = CountingSources()
    client.get("/apps")
    first = stub.calls
    r = client.post("/apps/refresh")
    assert r.status_code == 303 and r.headers["location"] == "/apps"
    client.get("/apps")
    assert stub.calls == 2 * first
    assert make_client("apps: [not valid").post("/apps/refresh").status_code == 409


def test_catalog_cache_expires_after_an_hour(client) -> None:
    stub = state(client).sources = CountingSources()
    now = [1000.0]
    state(client).catalog_cache.clock = lambda: now[0]
    client.get("/apps")
    first = stub.calls
    now[0] += 3599
    client.get("/apps")
    assert stub.calls == first
    now[0] += 2
    client.get("/apps")
    assert stub.calls == 2 * first


def test_hostile_strings_are_escaped(client) -> None:
    import json

    evil = '"><script>alert(1)</script>'
    rel = json.loads((FIX / "github" / "smarttube.json").read_text())
    rel["assets"][0]["name"] = evil
    respx.get("https://api.github.com/repos/o/r/releases/latest").respond(json=rel)

    class Evil:
        def resolve(self, app_id, app, abi):
            raise SourceError('x"><script>alert(2)</script>"')

        def fetch_apk(self, release, extract):
            raise SourceError('y"><script>alert(3)</script>"')

    state(client).sources = Evil()
    pages = [
        client.post("/apps/new", data={"url": "https://github.com/o/r"}).text,
        client.get("/apps").text,
        client.post("/apps/test", data=form(), headers={"HX-Request": "true"}).text,
        client.post("/apps/test", data=form()).text,
    ]
    for text in pages:
        assert "<script>alert" not in text
        assert '"><script' not in text
    assert 'title="x&#34;&gt;&lt;script&gt;' in pages[1]
    assert "&lt;script&gt;alert(1)" in pages[0]


def kid_client(make_client):
    """Example config plus an extra app `extra` (in no profile) and a child profile `kid` of `shield`."""
    data = yaml.safe_load((Path(__file__).parent.parent / "examples/config.shield.yaml").read_text())
    data["apps"]["extra"] = {"name": "Extra", "package": "com.extra.app", "source": {"playstore": True}}
    data["profiles"]["kid"] = {"extends": "shield"}
    return make_client(yaml.safe_dump(data))


def saved(c, profile):
    return yaml.safe_load(state(c).settings.config_path.read_text())["profiles"][profile]


def test_assign_app_on_child_writes_delta(make_client) -> None:
    c = kid_client(make_client)
    assert c.post("/profiles/kid/apps", data={"app": "plezy", "action": "remove"}).status_code == 303
    assert c.post("/profiles/kid/apps", data={"app": "extra", "action": "add"}).status_code == 303
    kid = saved(c, "kid")
    assert kid["apps"] == {"add": ["extra"], "remove": ["plezy"]}
    assert "plezy" in saved(c, "shield")["apps"] and "extra" not in saved(c, "shield")["apps"]
    page = c.get("/apps").text
    # inherited apps show as assigned: a plain tag, with the remove action in the row menu
    assert 'class="tag" href="/profiles/kid/apps">kid</a>' in page and ">Remove from profile kid</button>" in page
    # reverting both clears the delta
    c.post("/profiles/kid/apps", data={"app": "plezy", "action": "add"})
    c.post("/profiles/kid/apps", data={"app": "extra", "action": "remove"})
    assert "apps" not in saved(c, "kid")  # an empty delta is not written


def test_assign_on_child_keyboard_protected(make_client) -> None:
    c = kid_client(make_client)
    r = c.post("/profiles/kid/apps", data={"app": "leankey", "action": "remove"})
    assert r.status_code == 400 and "keyboard" in r.text
    assert "apps" not in saved(c, "kid")


def test_assign_on_base_saves_plain_list_as_v1(make_client) -> None:
    c = kid_client(make_client)
    before = saved(c, "shield")["apps"]
    c.post("/profiles/shield/apps", data={"app": "extra", "action": "add"})
    c.post("/profiles/shield/apps", data={"app": "plezy", "action": "remove"})
    assert saved(c, "shield")["apps"] == [a for a in before if a != "plezy"] + ["extra"]


def test_delete_app_used_only_by_child_rejected(make_client) -> None:
    c = kid_client(make_client)
    c.post("/profiles/kid/apps", data={"app": "extra", "action": "add"})
    r = c.post("/apps/extra/delete")
    assert r.status_code == 400 and "kid" in r.text
    assert "extra" in state(c).config.apps


def test_assign_on_base_the_child_agrees_with(make_client) -> None:
    data = yaml.safe_load((Path(__file__).parent.parent / "examples/config.shield.yaml").read_text())
    data["apps"]["extra"] = {"name": "Extra", "package": "com.extra.app", "source": {"playstore": True}}
    data["profiles"]["kid"] = {"extends": "shield", "apps": {"add": ["extra"], "remove": ["plezy"]}}
    c = make_client(yaml.safe_dump(data))
    assert c.post("/profiles/shield/apps", data={"app": "extra", "action": "add"}).status_code == 303
    assert saved(c, "kid")["apps"] == {"add": [], "remove": ["plezy"]}
    assert c.post("/profiles/shield/apps", data={"app": "plezy", "action": "remove"}).status_code == 303
    assert "apps" not in saved(c, "kid")
    assert "extra" in saved(c, "shield")["apps"] and "plezy" not in saved(c, "shield")["apps"]


def test_assign_on_base_real_child_conflict_names_child(make_client) -> None:
    data = yaml.safe_load((Path(__file__).parent.parent / "examples/config.shield.yaml").read_text())
    data["profiles"]["kid"] = {"extends": "shield", "keyboard": "tvbro"}
    c = make_client(yaml.safe_dump(data))
    r = c.post("/profiles/shield/apps", data={"app": "tvbro", "action": "remove"})
    assert r.status_code == 400 and "kid" in r.text and "keyboard" in r.text
    assert "tvbro" in saved(c, "shield")["apps"]


# -- rollback --------------------------------------------------------------------------------


class RollbackSources:
    """Sources stand-in: a cache with entries and a fixed release history."""

    def __init__(self, cached=(), history=None, error=None):
        from types import SimpleNamespace

        self.entries = [SimpleNamespace(version=v, abi=a, source_url=u) for v, a, u in cached]
        self.cache = SimpleNamespace(entries=lambda app_id: self.entries)
        self._history = history or []
        self._error = error
        self.abis = []

    def history(self, app_id, app, abi):
        self.abis.append(abi)
        if self._error:
            raise SourceError(self._error)
        return self._history


def hist(tag, url=None, cached=None, pre=False):
    from sword.sources.models import HistoryEntry

    return HistoryEntry(
        tag, url or f"https://github.com/yuliskov/SmartTube/releases/download/{tag}/a.apk", pre, "", cached
    )


def snap(client, device, version, abi="arm64-v8a"):
    from sword.db import Snapshot

    with state(client).sessions() as s:
        s.add(Snapshot(device=device, abi=abi, app_versions={"smarttube": version}))
        s.commit()


@pytest.fixture
def rb(client):
    """Client with two snapshots (installed 30.0) and a cache of 29.0 plus a history of 31.0, 29.5, 29.0."""
    snap(client, "Lounge", "30.0")
    snap(client, "Study", "30.0")
    state(client).sources = RollbackSources(
        cached=[("29.0", "arm64-v8a", "u29"), ("28.0", "armeabi-v7a", "u28"), ("27.0", "universal", "u27")],
        history=[hist("31.0"), hist("30.0"), hist("29.5"), hist("29.0", "u29", cached="29.0")],
    )
    return client


def test_rollback_form_lists_cached_then_history(rb) -> None:
    r = rb.get("/apps/smarttube/rollback")
    assert r.status_code == 200
    t = r.text
    # cached (matching ABI or universal) first, then uncached history; other-ABI cache hidden. A cached GitHub
    # release goes by its tag, so other-ABI devices fetch their own asset
    assert t.index('value="tag:29.0"') < t.index('value="27.0"') < t.index('value="tag:31.0"')
    assert "cached" in t and 'value="28.0"' not in t
    assert state(rb).sources.abis == ["arm64-v8a"]
    assert 'name="block" checked' in t.replace("\n", " ") or 'name="block" value="1" checked' in t
    assert "allow_data_loss" in t and "deleted" in t
    assert 'name="device" value="Lounge" checked' in t and 'name="device" value="Study" checked' in t


def test_rollback_form_hides_installed_and_blocked(rb) -> None:
    def block(c):
        c.apps["smarttube"].skip = ["29.5"]
        return c

    state(rb).update_config(block)
    t = rb.get("/apps/smarttube/rollback").text
    assert 'value="tag:30.0"' not in t  # installed on the preselected devices
    assert 'value="tag:29.5"' not in t  # blocked
    assert 'value="tag:31.0"' in t


def test_rollback_form_history_offline_note(rb) -> None:
    state(rb).sources = RollbackSources(cached=[("29.0", "arm64-v8a", "u29")], error="rate limited")
    r = rb.get("/apps/smarttube/rollback")
    assert r.status_code == 200
    assert "GitHub not reachable, showing cached versions only" in r.text
    assert 'value="29.0"' in r.text


def test_rollback_playstore_400(client) -> None:
    assert client.get("/apps/projectivy/rollback").status_code == 400
    assert client.post("/apps/projectivy/rollback", data={"target": "1", "device": "Lounge"}).status_code == 400
    assert client.get("/apps/nope/rollback").status_code == 404


def patch_start(client, busy=()):
    calls = []

    def start_many(reqs):
        calls.append(reqs)
        return [i for i, r in enumerate(reqs, 1) if r.device not in busy], [r.device for r in reqs if r.device in busy]

    state(client).manager.start_many = start_many
    return calls


def test_rollback_submit_blocks_then_starts_runs(rb) -> None:
    calls = patch_start(rb)
    r = rb.post(
        "/apps/smarttube/rollback",
        data={"target": "29.0", "device": ["Lounge", "Study"], "block": "1", "allow_data_loss": "1"},
    )
    assert r.status_code == 303 and r.headers["location"] == "/activity"
    assert yaml.safe_load(state(rb).settings.config_path.read_text())["apps"]["smarttube"]["skip"] == ["30.0"]
    (reqs,) = calls
    assert [(q.kind, q.device, q.trigger) for q in reqs] == [
        ("rollback", "Lounge", "manual"),
        ("rollback", "Study", "manual"),
    ]
    # the versionName of a cached GitHub release is taken as its tag
    assert reqs[0].rollback.app_id == "smarttube" and reqs[0].rollback.target == "tag:29.0"
    assert reqs[0].rollback.allow_data_loss is True


def test_rollback_submit_without_block_leaves_skip(rb) -> None:
    patch_start(rb)
    rb.post("/apps/smarttube/rollback", data={"target": "29.0", "device": "Lounge"})
    assert "skip" not in yaml.safe_load(state(rb).settings.config_path.read_text())["apps"]["smarttube"]


def test_rollback_submit_history_target_not_blocking_itself(rb) -> None:
    calls = patch_start(rb)
    snap(rb, "Lounge", "31.0")
    rb.post("/apps/smarttube/rollback", data={"target": "tag:31.0", "device": ["Lounge", "Study"], "block": "1"})
    assert yaml.safe_load(state(rb).settings.config_path.read_text())["apps"]["smarttube"]["skip"] == ["30.0"]
    assert calls[0][0].rollback.target == "tag:31.0" and calls[0][0].rollback.allow_data_loss is False


def test_rollback_submit_busy_device_reported(rb) -> None:
    patch_start(rb, busy={"Study"})
    r = rb.post("/apps/smarttube/rollback", data={"target": "29.0", "device": ["Lounge", "Study"]})
    assert r.status_code == 303
    page = rb.get("/activity")
    assert "Study" in page.text and "busy" in page.text


def test_rollback_with_every_device_busy_blocks_nothing(rb) -> None:
    # nothing rolled back, so the newer version must stay installable
    patch_start(rb, busy={"Lounge", "Study"})
    r = rb.post("/apps/smarttube/rollback", data={"target": "29.0", "device": ["Lounge", "Study"], "block": "1"})
    assert r.status_code == 303
    assert yaml.safe_load(state(rb).settings.config_path.read_text())["apps"]["smarttube"].get("skip", []) == []


def test_rollback_submit_rejects_unknown_target(rb) -> None:
    calls = patch_start(rb)
    for target in (
        "1.2.3",
        "https://evil.example/x.apk",
        "28.0",
        "https://github.com/yuliskov/SmartTube/releases/download/29.0/a.apk",
    ):
        r = rb.post("/apps/smarttube/rollback", data={"target": target, "device": "Lounge", "block": "1"})
        assert r.status_code == 400, target
    assert rb.post("/apps/smarttube/rollback", data={"target": "29.0", "device": "Nope"}).status_code == 400
    assert rb.post("/apps/smarttube/rollback", data={"target": "29.0"}).status_code == 400
    assert calls == []
    assert "skip" not in yaml.safe_load(state(rb).settings.config_path.read_text())["apps"]["smarttube"]


def test_rollback_form_preselects_with_installed_version_cached(rb) -> None:
    # after an apply the broken installed version is cached too: it is hidden and never the preselection target
    st = state(rb)
    st.sources = RollbackSources(
        cached=[("30.0", "arm64-v8a", "u30"), ("29.0", "arm64-v8a", "u29")],
        history=[hist("30.0", "u30", cached="30.0"), hist("29.0", "u29", cached="29.0")],
    )
    t = rb.get("/apps/smarttube/rollback").text
    assert 'value="30.0"' not in t
    assert '<input type="radio" name="target" value="tag:29.0" checked' in t
    assert 'name="device" value="Lounge" checked' in t and 'name="device" value="Study" checked' in t


def test_rollback_not_installed_device(rb) -> None:
    from sword.db import Snapshot

    with state(rb).sessions() as s:
        s.add(Snapshot(device="Study", abi="arm64-v8a", app_versions={}))
        s.commit()
    t = rb.get("/apps/smarttube/rollback").text
    assert 'name="device" value="Lounge" checked' in t
    assert 'name="device" value="Study" checked' not in t
    calls = patch_start(rb)
    r = rb.post("/apps/smarttube/rollback", data={"target": "29.0", "device": ["Lounge", "Study"], "block": "1"})
    assert r.status_code == 400 and "SmartTube is not installed on Study" in r.text
    assert calls == []
    assert "skip" not in yaml.safe_load(state(rb).settings.config_path.read_text())["apps"]["smarttube"]


def test_rollback_submit_unknown_app_404(rb) -> None:
    assert rb.post("/apps/nope/rollback", data={"target": "29.0", "device": "Lounge"}).status_code == 404


def test_remove_blocked_version(client) -> None:
    def block(c):
        c.apps["smarttube"].skip = ["1.0", "2.0"]
        return c

    state(client).update_config(block)
    r = client.post("/apps/smarttube/skip/remove", data={"version": "1.0"})
    assert r.status_code == 303
    assert state(client).config.apps["smarttube"].skip == ["2.0"]
    assert client.post("/apps/nope/skip/remove", data={"version": "1.0"}).status_code == 404


def test_apps_list_shows_blocked_and_rollback_link(client) -> None:
    def block(c):
        c.apps["smarttube"].skip = ["29.10"]
        return c

    state(client).update_config(block)
    state(client).sources = RollbackSources()
    t = client.get("/apps").text
    assert "29.10" in t and 'action="/apps/smarttube/skip/remove"' in t
    assert 'href="/apps/smarttube/rollback"' in t
    assert 'href="/apps/projectivy/rollback"' not in t


def test_edit_keeps_blocked_versions_and_permissions(client) -> None:
    serve_apk()
    client.post("/apps", data=form(name="Keep Me"))
    st = state(client)

    def add(c):
        c.apps["keep-me"] = c.apps["keep-me"].model_copy(
            update={"skip": ["1.0"], "permissions": ["android.permission.WRITE_EXTERNAL_STORAGE"]}
        )
        return c

    st.update_config(add)
    r = client.post("/apps/keep-me/edit", data=form(name="Keep Me Renamed"))
    assert r.status_code == 303
    app = state(client).config.apps["keep-me"]
    assert (app.name, app.skip, app.permissions) == (
        "Keep Me Renamed",
        ["1.0"],
        ["android.permission.WRITE_EXTERNAL_STORAGE"],
    )


def test_add_app_rejects_a_repo_path(client) -> None:
    r = client.post("/apps", data=form(kind="github", repo="../../user?", assets="x", url=""))
    assert r.status_code == 400 and "owner/repo" in r.text


# -- review fixes ----------------------------------------------------------------------------


def test_new_app_get_never_downloads(client) -> None:
    # a cross-site link to /apps/new?url=... must not make the server fetch anything (respx fails any request)
    r = client.get("/apps/new", params={"url": APK_URL})
    assert r.status_code == 200 and APK_URL not in r.text
    page = client.get("/apps").text
    assert '<form class="stack" method="post" action="/apps/new">' in page


def test_rollback_compares_versions_not_tags(rb) -> None:
    def block(c):
        c.apps["smarttube"].skip = ["29.5"]
        return c

    state(rb).update_config(block)
    state(rb).sources = RollbackSources(
        cached=[("29.0", "arm64-v8a", "u29")],
        history=[hist("v31.0"), hist("v30.0"), hist("v29.5"), _with_version(hist("build-7"), "28.0")],
    )
    t = rb.get("/apps/smarttube/rollback").text
    assert 'value="tag:v31.0"' in t
    assert 'value="tag:v30.0"' not in t  # v30.0 is the installed 30.0
    assert 'value="tag:v29.5"' not in t  # blocked as 29.5
    assert 'value="tag:build-7"' in t
    calls = patch_start(rb)
    rb.post("/apps/smarttube/rollback", data={"target": "tag:build-7", "device": "Lounge", "allow_signer_change": "1"})
    assert calls[0][0].rollback.target == "tag:build-7" and calls[0][0].rollback.allow_signer_change is True


def _with_version(h, version):
    import dataclasses

    return dataclasses.replace(h, version=version)


def _runs(client, *statuses):
    from sword.db import Run

    ids = []
    with state(client).sessions() as s:
        for st in statuses:
            run = Run(trigger="manual", kind="rollback", device="x", status=st)
            s.add(run)
            s.commit()
            ids.append(run.id)
    return ids


def _skip(client):
    return yaml.safe_load(state(client).settings.config_path.read_text())["apps"]["smarttube"].get("skip", [])


def test_failed_rollback_takes_its_block_back(rb) -> None:
    from sword.web import routes_apps

    st = state(rb)
    st.update_config(lambda c: routes_apps._add_skip(c, "smarttube", ["30.0", "30.1"]))
    lounge, study = _runs(rb, "failed", "changed")
    # Lounge (30.0) failed: 30.0 is unblocked; Study (30.1) rolled back: 30.1 stays blocked
    dropped = routes_apps._settle_blocks(
        st, "smarttube", {"Lounge": lounge, "Study": study}, {"Lounge": "30.0", "Study": "30.1"}, ["30.0", "30.1"]
    )
    assert dropped == ["30.0"] and _skip(rb) == ["30.1"]


def test_settle_blocks_waits_for_running_runs_and_gives_up_on_unknown_ones(rb) -> None:
    from sword.db import Run
    from sword.web import routes_apps

    st = state(rb)
    st.update_config(lambda c: routes_apps._add_skip(c, "smarttube", ["30.0"]))
    (rid,) = _runs(rb, "running")
    assert routes_apps._settle_blocks(st, "smarttube", {"Lounge": rid}, {"Lounge": "30.0"}, ["30.0"], 0.01, 0.05) == []
    assert routes_apps._settle_blocks(st, "smarttube", {"Lounge": 9999}, {"Lounge": "30.0"}, ["30.0"]) == []
    assert _skip(rb) == ["30.0"]
    with st.sessions() as s:
        s.get(Run, rid).status = "unreachable"
        s.commit()
    assert routes_apps._settle_blocks(st, "smarttube", {"Lounge": rid}, {"Lounge": "30.0"}, ["30.0"], 0.01) == ["30.0"]
    assert _skip(rb) == []


def test_rollback_submit_unblocks_after_the_run_failed(rb, monkeypatch) -> None:
    import time

    from sword.web import routes_apps

    monkeypatch.setattr(routes_apps, "BLOCK_POLL", 0.01)
    ids = _runs(rb, "failed")
    state(rb).manager.start_many = lambda reqs: (ids, [])
    r = rb.post("/apps/smarttube/rollback", data={"target": "29.0", "device": "Lounge", "block": "1"})
    assert r.status_code == 303
    deadline = time.monotonic() + 5
    while _skip(rb) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _skip(rb) == []


def test_concurrent_add_gets_its_own_id(client, monkeypatch) -> None:
    from sword.web import routes_apps

    serve_apk()
    real_verify = routes_apps.verify

    def verify_while_another_add_lands(st, app):
        real_verify(st, app)
        st.update_config(lambda c: routes_apps._put(c, "test-app", app.model_copy(update={"name": "Other"})))

    monkeypatch.setattr(routes_apps, "verify", verify_while_another_add_lands)
    assert client.post("/apps", data=form()).status_code == 303
    apps = state(client).config.apps
    assert apps["test-app"].name == "Other" and apps["test-app-2"].name == "Test App"


def test_edit_of_an_app_deleted_meanwhile_is_404(client, monkeypatch) -> None:
    from sword.web import routes_apps

    serve_apk()
    client.post("/apps", data=form(name="Gone Soon"))

    def verify_while_deleted(st, app):
        st.update_config(lambda c: routes_apps._with_apps(c, {k: v for k, v in c.apps.items() if k != "gone-soon"}))

    monkeypatch.setattr(routes_apps, "verify", verify_while_deleted)
    assert client.post("/apps/gone-soon/edit", data=form(name="Gone Soon")).status_code == 404
    assert "gone-soon" not in state(client).config.apps


def test_remove_skip_of_an_app_deleted_meanwhile_is_404(client, monkeypatch) -> None:
    from sword.web import routes_apps

    monkeypatch.setattr(routes_apps, "_existing", lambda request, app_id: None)
    assert client.post("/apps/nope/skip/remove", data={"version": "1.0"}).status_code == 404
