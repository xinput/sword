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


def test_child_page_marks_rows(make_client) -> None:
    r = make_client(CFG).get("/profiles/kid")
    assert r.status_code == 200
    for m in ("inherited", "added", "removed", "overridden"):
        assert f'class="marker {m}"' in r.text
    assert "<del>b</del>" in r.text
    assert "parent: 1" in r.text
    assert "/debloat?profile=kid" in r.text and "/settings?profile=kid" in r.text and 'href="/apps"' in r.text


def test_base_page_has_no_markers(make_client) -> None:
    assert 'class="marker' not in make_client(CFG).get("/profiles/shield").text


def test_unknown_profile_404(make_client) -> None:
    assert make_client(CFG).get("/profiles/nope").status_code == 404


def test_copy_independent(make_client) -> None:
    client = make_client(CFG)
    r = client.post("/profiles/kid/copy", data={"new_name": "flat", "mode": "independent"})
    assert r.status_code == 303 and r.headers["location"] == "/profiles/flat"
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
    assert client.get("/profiles/a-b_c").status_code == 200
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
