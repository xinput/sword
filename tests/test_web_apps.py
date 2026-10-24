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


def test_new_github_url_prefills_patterns(client) -> None:
    import json

    respx.get("https://api.github.com/repos/yuliskov/SmartTube/releases/latest").respond(
        json=json.loads((FIX / "github" / "smarttube.json").read_text())
    )
    r = client.get("/apps/new", params={"url": "https://github.com/yuliskov/SmartTube/releases"})
    assert r.status_code == 200
    assert "SmartTube_stable_25.12_arm64-v8a.apk" in r.text
    assert "SmartTube_stable_25\\.12_{abi}\\.apk$" in r.text
    assert 'value="yuliskov/SmartTube"' in r.text


def test_new_rejects_other_schemes(client) -> None:
    r = client.get("/apps/new", params={"url": "ftp://x/y.apk"})
    assert r.status_code == 400
    assert "only http(s) URLs" in r.text


def test_new_direct_url_prefills(client) -> None:
    r = client.get("/apps/new", params={"url": APK_URL})
    assert 'value="https://example.com/dl/test.apk"' in r.text


def test_test_resolve_shows_package_and_version(client) -> None:
    serve_apk()
    r = client.post("/apps/test", data=form(), headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert "org.example.test" in r.text and "1.2.3" in r.text
    assert "<html" not in r.text  # partial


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
        client.get("/apps/new", params={"url": "https://github.com/o/r"}).text,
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
    assert 'title="Remove from profile kid"' in page  # inherited apps show as assigned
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
