import re

import yaml

CFG = """
apps:
  a: {name: A, package: org.example.a, source: {playstore: true}}
  b: {name: B, package: org.example.b, source: {playstore: true}}
  c: {name: C, package: org.example.c, source: {playstore: true}}
profiles:
  shield:
    apps: [a, b]
    disable: [p.one]
    settings:
      - {ns: global, key: x, value: "1"}
      - {ns: global, key: y, value: "2"}
      - {ns: global, key: z, value: "3"}
    keyboard: a
  kid:
    extends: shield
    apps: {add: [c], remove: [b]}
    settings:
      set:
        - {ns: global, key: x, value: "9"}
        - {ns: global, key: w, value: "4"}
      remove: [{ns: global, key: y}]
  lone:
    apps: [a]
devices:
  - {name: D, host: 10.0.0.1, profile: shield}
"""


def state(client):
    return client.app.state.sword


def test_list_shows_parent_and_children(make_client) -> None:
    r = make_client(CFG).get("/profiles")
    assert r.status_code == 200
    assert 'href="/profiles/kid"' in r.text
    assert "base" in r.text
    assert "Profiles" in r.text


def test_child_tabs_mark_rows(make_client) -> None:
    client = make_client(CFG)
    apps = client.get("/profiles/kid/apps").text
    for m in ("inherited", "added", "removed"):
        assert f'class="marker {m}"' in apps
    assert "<del>B</del>" in apps
    settings = client.get("/profiles/kid/settings").text
    assert 'class="marker overridden"' in settings and "parent: 1" in settings
    assert 'class="marker inherited"' in client.get("/profiles/kid/keyboard").text


def test_base_tabs_have_no_markers(make_client) -> None:
    client = make_client(CFG)
    for tab in ("apps", "settings", "keyboard"):
        assert 'class="marker' not in client.get(f"/profiles/shield/{tab}").text


def test_unknown_profile_404(make_client) -> None:
    client = make_client(CFG)
    assert client.get("/profiles/nope").status_code == 404
    for tab in ("debloat", "apps", "settings", "keyboard"):
        assert client.get(f"/profiles/nope/{tab}").status_code == 404


def test_profile_redirects(make_client) -> None:
    client = make_client(CFG)
    for old, new, code in (
        ("/debloat?profile=kid&device=D", "/profiles/kid/debloat?device=D", 301),
        ("/debloat", "/profiles/shield/debloat", 302),  # computed from the config: not permanent
        ("/settings?profile=shield", "/profiles/shield/settings", 301),
        ("/settings", "/profiles/shield/settings", 302),
        ("/profiles/shield", "/profiles/shield/debloat", 301),
    ):
        r = client.get(old)
        assert r.status_code == code and r.headers["location"] == new, old


def test_profile_tabs_and_header(make_client) -> None:
    client = make_client(CFG)
    t = client.get("/profiles/kid/apps").text
    for tab in ("debloat", "apps", "settings", "keyboard"):
        assert f'href="/profiles/kid/{tab}"' in t
    assert re.search(r'href="/profiles/kid/apps"[^>]*aria-current="page"', t)
    assert 'href="/profiles/shield"' in t and "not used by any device" in t
    assert 'action="/profiles/kid/copy"' in t and 'action="/profiles/kid/delete"' in t
    assert "used by D" in client.get("/profiles/shield/apps").text


def test_save_debloat_redirects_to_tab(make_client) -> None:
    r = make_client(CFG).post("/debloat", data={"profile": "shield"})
    assert r.headers["location"] == "/profiles/shield/debloat"


def test_save_setting_redirects_to_tab(make_client) -> None:
    r = make_client(CFG).post(
        "/settings", data={"profile": "lone", "action": "add", "ns": "global", "key": "q", "value": "1"}
    )
    assert r.headers["location"] == "/profiles/lone/settings"


def test_profile_apps_toggle_returns_to_tab(make_client) -> None:
    client = make_client(CFG)
    r = client.post("/profiles/shield/apps", data={"app": "b", "action": "remove", "next": "profile"})
    assert r.headers["location"] == "/profiles/shield/apps"
    r = client.post("/profiles/shield/apps", data={"app": "b", "action": "add"})
    assert r.headers["location"] == "/apps"


def test_copy_independent(make_client) -> None:
    client = make_client(CFG)
    r = client.post("/profiles/kid/copy", data={"new_name": "flat", "mode": "independent"})
    assert r.status_code == 303 and r.headers["location"] == "/profiles/flat/debloat"
    p = state(client).config.profiles["flat"]
    assert p.extends is None and p.apps == ["a", "c"]


def test_copy_extends(make_client) -> None:
    client = make_client(CFG)
    r = client.post("/profiles/shield/copy", data={"new_name": "k2", "mode": "extends"})
    assert r.status_code == 303
    assert state(client).config.profiles["k2"].extends == "shield"
    assert "k2" in yaml.safe_load(state(client).settings.config_path.read_text())["profiles"]


def test_copy_extends_of_child_400(make_client) -> None:
    r = make_client(CFG).post("/profiles/kid/copy", data={"new_name": "k2", "mode": "extends"})
    assert r.status_code == 400
    assert "cannot be extended" in r.text


def test_copy_bad_name_400(make_client) -> None:
    client = make_client(CFG)
    r = client.post("/profiles/shield/copy", data={"new_name": "bad name", "mode": "independent"})
    assert r.status_code == 400 and "must match" in r.text
    r = client.post("/profiles/shield/copy", data={"new_name": "lone", "mode": "independent"})
    assert r.status_code == 400 and "already exists" in r.text


def test_delete_parent_with_children_refused(make_client) -> None:
    client = make_client(CFG)
    r = client.post("/profiles/shield/delete")
    assert r.status_code == 400 and "kid" in r.text
    assert "shield" in state(client).config.profiles


def test_delete_profile_in_use_refused(make_client) -> None:
    client = make_client(CFG.replace("profile: shield", "profile: lone"))
    r = client.post("/profiles/lone/delete")
    assert r.status_code == 400 and "D" in r.text
    assert "lone" in state(client).config.profiles


def test_delete_unused_child(make_client) -> None:
    client = make_client(CFG)
    r = client.post("/profiles/kid/delete")
    assert r.status_code == 303
    assert "kid" not in state(client).config.profiles


def test_profile_name_escaped(make_client) -> None:
    client = make_client(CFG.replace("lone:", "a-b_c:"))
    assert 'href="/profiles/a-b_c"' in client.get("/profiles").text
    assert client.get("/profiles/a-b_c/apps").status_code == 200
    assert client.get("/profiles/%3Cb%3E").status_code == 404


def test_delete_race_shows_error_not_500(make_client) -> None:
    from sword.config import ConfigError

    client = make_client(CFG)
    st = state(client)

    def boom(fn):
        raise ConfigError(["device 'D': unknown profile 'lone'"])

    st.update_config = boom
    r = client.post("/profiles/lone/delete")
    assert r.status_code == 400 and "unknown profile" in r.text
