import pytest
import yaml

from sword.config import (
    ConfigError,
    ListDelta,
    Setting,
    children_of,
    copy_profile,
    drop_setting,
    parse,
    profile_rows,
    put_setting,
    rename_setting,
    resolve_profile,
    revert_setting,
    set_member,
    to_data,
)

BASE = """
apps:
  a: {name: A, package: org.example.a, source: {playstore: true}}
  b: {name: B, package: org.example.b, source: {playstore: true}}
  c: {name: C, package: org.example.c, source: {playstore: true}}
profiles:
  shield:
    apps: [a, b]
    disable: [p.one, p.two]
    settings:
      - {ns: global, key: x, value: "1"}
      - {ns: global, key: y, value: "2"}
    keyboard: a
    launcher: {app: b, activity: org.example.b/.Main}
devices:
  - {name: D, host: 10.0.0.1, profile: shield}
"""


def make(**profiles) -> str:
    data = yaml.safe_load(BASE)
    data["profiles"].update(profiles)
    return yaml.safe_dump(data)


def kid(**over):
    return {"extends": "shield", **over}


def resolved(**over):
    cfg = parse(make(kid=kid(**over)))
    return resolve_profile(cfg, "kid")


def test_v1_config_unchanged():
    # to_data has always filled v1 defaults (port, empty lists); v2 must add no keys of its own.
    data = to_data(parse(BASE))
    assert set(data) == {"protected", "apps", "profiles", "devices"}
    assert set(data["profiles"]["shield"]) == {"disable", "uninstall", "settings", "apps", "keyboard", "launcher"}
    assert parse(yaml.safe_dump(data)) == parse(BASE)


def test_child_resolves_add_remove_order():
    r = resolved(apps={"add": ["c"], "remove": ["a"]}, keyboard="b")
    assert r.apps == ["b", "c"]
    assert r.extends is None


def test_child_inherits_keyboard_when_omitted():
    r = resolved()
    assert r.keyboard == "a"
    assert r.launcher.app == "b"
    assert r.apps == ["a", "b"]


def test_child_keyboard_null_means_none():
    assert resolved(keyboard=None).keyboard is None


def test_child_keyboard_null_survives_save():
    cfg = parse(make(kid=kid(keyboard=None)))
    again = parse(yaml.safe_dump(to_data(cfg)))
    assert "keyboard" in again.profiles["kid"].model_fields_set
    assert again.profiles["kid"].keyboard is None
    assert "launcher" not in again.profiles["kid"].model_fields_set


def test_child_launcher_null_survives_save():
    cfg = parse(make(kid=kid(launcher=None)))
    again = parse(yaml.safe_dump(to_data(cfg)))
    assert resolve_profile(again, "kid").launcher is None
    assert resolve_profile(again, "kid").keyboard == "a"


def test_list_and_mapping_forms_parse():
    cfg = parse(make(kid=kid(apps={"add": ["c"]})))
    assert cfg.profiles["shield"].apps == ["a", "b"]
    assert cfg.profiles["kid"].apps == ListDelta(add=["c"])


def test_settings_set_overrides_in_place():
    r = resolved(settings={"set": [{"ns": "global", "key": "x", "value": "9"}]})
    assert [(s.key, s.value) for s in r.settings] == [("x", "9"), ("y", "2")]


def test_settings_set_appends_new_key():
    r = resolved(settings={"set": [{"ns": "global", "key": "z", "value": "3"}]})
    assert [s.key for s in r.settings] == ["x", "y", "z"]


def test_settings_remove():
    r = resolved(settings={"remove": [{"ns": "global", "key": "y"}]})
    assert [s.key for s in r.settings] == ["x"]


@pytest.mark.parametrize(
    "child,needle",
    [
        ({"extends": "nope"}, "unknown parent"),
        ({"extends": "kid"}, "is itself a child"),
        ({"extends": "shield", "apps": ["a"]}, "add/remove form"),
        ({"extends": "shield", "apps": {"remove": ["zz"]}}, "not in profile 'shield'"),
        ({"extends": "shield", "apps": {"add": ["a"]}}, "already in profile 'shield'"),
        ({"extends": "shield", "apps": {"add": ["c"], "remove": ["c"]}}, "both add and remove"),
        ({"extends": "shield", "settings": {"remove": [{"ns": "global", "key": "zz"}]}}, "not in profile 'shield'"),
        ({"extends": "shield", "apps": {"remove": ["a"]}}, "keyboard 'a' is not in the profile's apps"),
    ],
)
def test_child_validation(child, needle):
    with pytest.raises(ConfigError) as e:
        parse(make(kid={"extends": "shield"}, kid2=child))
    msgs = [m for m in e.value.errors if needle in m]
    assert msgs and all("kid2" in m for m in msgs)


def test_base_with_delta_form_rejected():
    with pytest.raises(ConfigError, match="plain list"):
        parse(make(other={"apps": {"add": ["a"]}}))


def test_profile_for_returns_resolved():
    cfg = parse(make(kid=kid(apps={"add": ["c"]})))
    cfg.devices[0].profile = "kid"
    p = cfg.profile_for(cfg.devices[0])
    assert p.apps == ["a", "b", "c"]
    assert p.extends is None


def test_drift_schedule_validated():
    data = yaml.safe_load(BASE)
    data["drift_schedule"] = "nope"
    with pytest.raises(ConfigError, match="drift_schedule"):
        parse(yaml.safe_dump(data))
    data["drift_schedule"] = "0 */6 * * *"
    data["notify_updates"] = True
    cfg = parse(yaml.safe_dump(data))
    assert cfg.notify_updates is True
    assert to_data(cfg)["notify_updates"] is True


def cfg_with_kid():
    return parse(make(kid={"extends": "shield"}))


def test_set_member_base():
    cfg = parse(BASE)
    set_member(cfg, "shield", "apps", "c", True)
    set_member(cfg, "shield", "apps", "a", False)
    assert cfg.profiles["shield"].apps == ["b", "c"]


def test_set_member_child_roundtrip():
    cfg = cfg_with_kid()
    kid_ = cfg.profiles["kid"]
    set_member(cfg, "kid", "apps", "c", True)
    assert kid_.apps == ListDelta(add=["c"], remove=[])
    set_member(cfg, "kid", "apps", "c", False)
    assert kid_.apps == ListDelta()
    set_member(cfg, "kid", "disable", "p.one", False)
    assert kid_.disable == ListDelta(remove=["p.one"])
    set_member(cfg, "kid", "disable", "p.one", True)
    assert kid_.disable == ListDelta()
    set_member(cfg, "kid", "disable", "p.one", True)  # already inherited: no-op
    set_member(cfg, "kid", "disable", "p.new", False)  # neither add nor parent: no-op
    assert kid_.disable == ListDelta()
    set_member(cfg, "kid", "uninstall", "q.x", True)
    assert resolve_profile(cfg, "kid").uninstall == ["q.x"]
    assert parse(yaml.safe_dump(to_data(cfg))).profiles["kid"].uninstall == ListDelta(add=["q.x"])


def test_put_drop_revert_setting_child():
    cfg = cfg_with_kid()
    kid_ = cfg.profiles["kid"]
    put_setting(cfg, "kid", Setting(ns="global", key="x", value="9"))
    put_setting(cfg, "kid", Setting(ns="global", key="z", value="3"))
    assert [(s.key, s.value) for s in kid_.settings.set] == [("x", "9"), ("z", "3")]
    put_setting(cfg, "kid", Setting(ns="global", key="x", value="1"))  # back to parent value
    assert [s.key for s in kid_.settings.set] == ["z"]
    drop_setting(cfg, "kid", "global", "y")
    drop_setting(cfg, "kid", "global", "z")
    assert kid_.settings.set == []
    assert [(k.ns, k.key) for k in kid_.settings.remove] == [("global", "y")]
    put_setting(cfg, "kid", Setting(ns="global", key="y", value="2"))
    assert kid_.settings.remove == [] and kid_.settings.set == []
    drop_setting(cfg, "kid", "global", "y")
    put_setting(cfg, "kid", Setting(ns="global", key="y", value="7"))
    assert kid_.settings.remove == [] and kid_.settings.set[0].value == "7"
    revert_setting(cfg, "kid", "global", "y")
    assert kid_.settings.set == []
    assert [s.key for s in resolve_profile(cfg, "kid").settings] == ["x", "y"]


def test_put_drop_setting_base_and_revert_rejected():
    cfg = parse(BASE)
    put_setting(cfg, "shield", Setting(ns="global", key="x", value="5"))
    put_setting(cfg, "shield", Setting(ns="secure", key="n", value="1"))
    drop_setting(cfg, "shield", "global", "y")
    assert [(s.key, s.value) for s in cfg.profiles["shield"].settings] == [("x", "5"), ("n", "1")]
    with pytest.raises(ValueError):
        revert_setting(cfg, "shield", "global", "x")


def test_copy_independent_flattens_child():
    cfg = parse(make(kid=kid(apps={"add": ["c"]})))
    copy_profile(cfg, "kid", "flat", "independent")
    flat = cfg.profiles["flat"]
    assert flat.extends is None and flat.apps == ["a", "b", "c"]
    flat.apps.append("zz")
    assert resolve_profile(cfg, "kid").apps == ["a", "b", "c"]


def test_copy_extends_creates_empty_child():
    cfg = parse(BASE)
    copy_profile(cfg, "shield", "kid", "extends")
    assert to_data(cfg)["profiles"]["kid"] == {"extends": "shield"}
    assert parse(yaml.safe_dump(to_data(cfg))).profiles["kid"].extends == "shield"


def test_copy_extends_of_child_rejected():
    cfg = cfg_with_kid()
    with pytest.raises(ValueError):
        copy_profile(cfg, "kid", "kid2", "extends")


def test_copy_rejects_bad_names():
    cfg = parse(BASE)
    with pytest.raises(ValueError):
        copy_profile(cfg, "shield", "shield", "independent")
    with pytest.raises(ValueError):
        copy_profile(cfg, "shield", "bad name", "independent")


def test_children_of():
    cfg = parse(make(kid=kid(), kid2=kid()))
    assert children_of(cfg, "shield") == ["kid", "kid2"]
    assert children_of(cfg, "kid") == []


def test_child_of_invalid_base_reports_only_base_error():
    with pytest.raises(ConfigError) as e:
        parse(make(base2={"apps": {"add": ["a"]}}, kid2={"extends": "base2"}))
    assert len(e.value.errors) == 1 and "base2" in e.value.errors[0] and "plain list" in e.value.errors[0]


def test_set_member_base_on_is_noop_when_present():
    cfg = parse(BASE)
    set_member(cfg, "shield", "apps", "a", True)
    assert cfg.profiles["shield"].apps == ["a", "b"]


def test_profile_rows_markers():
    data = yaml.safe_load(BASE)
    shield = data["profiles"]["shield"]
    shield["uninstall"] = ["u.one", "u.two"]
    shield["settings"].append({"ns": "global", "key": "z", "value": "3"})
    child = kid(
        apps={"add": ["c"], "remove": ["b"]},
        disable={"add": ["p.new"], "remove": ["p.two"]},
        uninstall={"add": ["u.new"], "remove": ["u.one"]},
        settings={
            "set": [{"ns": "global", "key": "x", "value": "9"}, {"ns": "secure", "key": "w", "value": "4"}],
            "remove": [{"ns": "global", "key": "y"}],
        },
        keyboard="c",
        launcher=None,
    )
    data["profiles"]["kid"] = child
    cfg = parse(yaml.safe_dump(data))
    rows = profile_rows(cfg, "kid")

    def pairs(section):
        return [(r["item"], r["marker"]) for r in rows[section]]

    assert pairs("apps") == [("a", "inherited"), ("b", "removed"), ("c", "added")]
    assert pairs("disable") == [("p.one", "inherited"), ("p.two", "removed"), ("p.new", "added")]
    assert pairs("uninstall") == [("u.one", "removed"), ("u.two", "inherited"), ("u.new", "added")]
    settings = [(r["ns"], r["key"], r["value"], r["marker"], r.get("parent_value")) for r in rows["settings"]]
    assert settings == [
        ("global", "x", "9", "overridden", "1"),
        ("global", "y", "2", "removed", None),
        ("global", "z", "3", "inherited", None),
        ("secure", "w", "4", "added", None),
    ]
    assert pairs("keyboard") == [("c", "overridden")]
    assert [r["marker"] for r in rows["launcher"]] == ["removed"]
    assert rows["launcher"][0]["item"].app == "b"
    # inherited keyboard/launcher, and a base profile has no markers at all
    data["profiles"]["kid"] = kid()
    cfg = parse(yaml.safe_dump(data))
    rows = profile_rows(cfg, "kid")
    assert pairs("keyboard") == [("a", "inherited")] and rows["launcher"][0]["marker"] == "inherited"
    base = profile_rows(cfg, "shield")
    assert all(r["marker"] is None for section in base.values() for r in section)
    assert [r["item"] for r in base["apps"]] == ["a", "b"]


# -- base edits keep children valid (final review I-1, M-1) --------------------


def kid_with_deltas():
    return parse(
        make(
            kid=kid(
                apps={"add": ["c"], "remove": ["b"]},
                disable={"add": ["p.new"], "remove": ["p.two"]},
                settings={
                    "set": [{"ns": "secure", "key": "s", "value": "5"}],
                    "remove": [{"ns": "global", "key": "x"}],
                },
                launcher=None,
            ),
            kid2=kid(),
        )
    )


def roundtrip(cfg):
    return parse(yaml.safe_dump(to_data(cfg)))


def test_base_add_drops_redundant_child_add():
    cfg = kid_with_deltas()
    set_member(cfg, "shield", "apps", "c", True)
    set_member(cfg, "shield", "disable", "p.new", True)
    kid_ = cfg.profiles["kid"]
    assert kid_.apps == ListDelta(remove=["b"]) and kid_.disable == ListDelta(remove=["p.two"])
    assert resolve_profile(roundtrip(cfg), "kid").apps == ["a", "c"]
    assert "apps" not in roundtrip(cfg).profiles["kid2"].model_fields_set


def test_base_remove_drops_redundant_child_remove():
    cfg = kid_with_deltas()
    cfg.profiles["shield"].launcher = None  # the launcher app b is removed below
    set_member(cfg, "shield", "apps", "b", False)
    set_member(cfg, "shield", "disable", "p.two", False)
    kid_ = cfg.profiles["kid"]
    assert kid_.apps == ListDelta(add=["c"]) and kid_.disable == ListDelta(add=["p.new"])
    assert resolve_profile(roundtrip(cfg), "kid").apps == ["a", "c"]


def test_base_drop_setting_drops_child_remove():
    cfg = kid_with_deltas()
    drop_setting(cfg, "shield", "global", "x")
    assert cfg.profiles["kid"].settings.remove == []
    assert [s.key for s in resolve_profile(roundtrip(cfg), "kid").settings] == ["y", "s"]


def test_base_put_setting_equal_to_child_set_drops_it():
    cfg = kid_with_deltas()
    put_setting(cfg, "shield", Setting(ns="secure", key="s", value="5"))
    assert cfg.profiles["kid"].settings.set == []
    cfg2 = kid_with_deltas()
    put_setting(cfg2, "shield", Setting(ns="secure", key="s", value="6"))
    assert [s.value for s in cfg2.profiles["kid"].settings.set] == ["5"]
    assert {s.key: s.value for s in resolve_profile(roundtrip(cfg2), "kid").settings}["s"] == "5"


def test_base_rename_setting_keeps_children_valid():
    cfg = kid_with_deltas()
    rename_setting(cfg, "shield", "global", "x", Setting(ns="secure", key="s", value="5"))
    assert [(s.ns, s.key) for s in cfg.profiles["shield"].settings] == [("secure", "s"), ("global", "y")]
    assert cfg.profiles["kid"].settings.remove == [] and cfg.profiles["kid"].settings.set == []
    roundtrip(cfg)


def test_child_rename_setting_is_drop_then_put():
    cfg = cfg_with_kid()
    rename_setting(cfg, "kid", "global", "x", Setting(ns="global", key="q", value="1"))
    sd = cfg.profiles["kid"].settings
    assert [(k.ns, k.key) for k in sd.remove] == [("global", "x")] and [s.key for s in sd.set] == ["q"]


def test_empty_child_deltas_not_written():
    cfg = cfg_with_kid()
    set_member(cfg, "kid", "disable", "p.new", True)
    set_member(cfg, "kid", "disable", "p.new", False)
    put_setting(cfg, "kid", Setting(ns="global", key="z", value="1"))
    drop_setting(cfg, "kid", "global", "z")
    assert to_data(cfg)["profiles"]["kid"] == {"extends": "shield"}
    cfg = parse(make(kid=kid(apps={"add": ["c"]}, keyboard=None)))
    assert to_data(cfg)["profiles"]["kid"] == {
        "extends": "shield",
        "apps": {"add": ["c"], "remove": []},
        "keyboard": None,
    }
