import os
from pathlib import Path

import pytest
import yaml

from sword import config as cfgmod
from sword.config import Config, ConfigError, is_protected, load, parse, save, to_data

EXAMPLE = Path(__file__).parent.parent / "examples" / "config.shield.yaml"

BASE = """
apps:
  kb: {name: KB, package: org.example.kb, source: {playstore: true}}
profiles:
  p:
    apps: [kb]
devices:
  - {name: A, host: 10.0.0.1, profile: p}
"""


def doc(**over) -> str:
    data = yaml.safe_load(BASE)
    for k, v in over.items():
        if k.startswith("profile_"):
            data["profiles"]["p"][k.removeprefix("profile_")] = v
        else:
            data[k] = v
    return yaml.safe_dump(data)


def test_example_config_loads():
    cfg = load(EXAMPLE)
    assert len(cfg.devices) == 2
    shield = cfg.profiles["shield"]
    assert "com.nvidia.ota" in shield.disable
    assert "org.mozilla.tv.firefox" in shield.uninstall
    assert len(shield.settings) == 4
    assert shield.launcher.activity == "com.spocky.projengmenu/.ui.home.MainActivity"
    assert shield.launcher.replaces == "com.google.android.tvlauncher"
    assert cfg.device("Lounge").port == 5555
    assert cfg.profile_for(cfg.device("Lounge")) is shield


def test_base_parses():
    assert parse(BASE).devices[0].name == "A"


def test_rejects_unknown_profile():
    with pytest.raises(ConfigError, match="nope"):
        parse(doc(devices=[{"name": "A", "host": "h", "profile": "nope"}]))


def test_rejects_unknown_app_in_profile():
    with pytest.raises(ConfigError, match="ghost"):
        parse(doc(profile_apps=["ghost"]))


def test_rejects_launcher_app_not_in_apps():
    with pytest.raises(ConfigError, match="ghost"):
        parse(doc(profile_launcher={"app": "ghost", "activity": "a/.B"}))


def test_rejects_duplicate_device_names():
    devs = [{"name": "A", "host": "h1", "profile": "p"}, {"name": "A", "host": "h2", "profile": "p"}]
    with pytest.raises(ConfigError, match="A"):
        parse(doc(devices=devs))


def test_rejects_keyboard_not_in_apps():
    with pytest.raises(ConfigError, match="ghost"):
        parse(doc(profile_keyboard="ghost"))


@pytest.mark.parametrize(
    "field,pkg",
    [("disable", "com.android.vending"), ("uninstall", "com.android.providers.media")],
)
def test_rejects_protected_floor(field, pkg):
    with pytest.raises(ConfigError, match=pkg):
        parse(doc(**{f"profile_{field}": [pkg]}))


def test_rejects_protected_from_config():
    with pytest.raises(ConfigError, match="org.example.keep"):
        parse(doc(protected=["org.example.keep"], profile_disable=["org.example.keep"]))


def test_rejects_invalid_cron():
    with pytest.raises(ConfigError, match="61"):
        parse(doc(schedule="61 * * * *"))


def test_accepts_valid_cron_and_empty():
    assert parse(doc(schedule="0 4 * * 0")).schedule == "0 4 * * 0"
    assert parse(doc(schedule=None)).schedule is None


@pytest.mark.parametrize("source", [{}, {"github": "a/b", "assets": ["x"], "url": "https://e.org/a.apk"}])
def test_rejects_bad_source(source):
    data = yaml.safe_load(BASE)
    data["apps"]["kb"]["source"] = source
    with pytest.raises(ConfigError):
        parse(yaml.safe_dump(data))


def test_rejects_invalid_yaml_and_non_mapping():
    with pytest.raises(ConfigError):
        parse("a: [")
    with pytest.raises(ConfigError):
        parse("- 1")


def test_errors_list():
    with pytest.raises(ConfigError) as exc:
        parse(doc(profile_apps=["ghost"], schedule="61 * * * *"))
    assert len(exc.value.errors) >= 2


def test_is_protected():
    cfg = Config(protected=["org.example.keep"])
    assert is_protected("com.android.providers.media", cfg)
    assert is_protected("android", cfg)
    assert not is_protected("android.autoinstalls.config.nvidia", cfg)
    assert is_protected("org.example.keep", cfg)
    assert is_protected("org.ime", cfg, {"org.ime"})
    assert not is_protected("org.other", cfg)


def test_save_is_atomic_and_keeps_backup(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    first = parse(BASE)
    second = parse(doc(schedule="0 4 * * 0"))
    replaced = []
    real = os.replace
    monkeypatch.setattr(cfgmod.os, "replace", lambda a, b: (replaced.append((Path(a), Path(b))), real(a, b))[1])
    save(path, first)
    save(path, second)
    assert load(path) == second
    assert load(tmp_path / "config.yaml.bak") == first
    assert all(src.parent == tmp_path and src != path and dst == path for src, dst in replaced)
    assert [p.name for p in tmp_path.iterdir() if p.name not in ("config.yaml", "config.yaml.bak")] == []


def test_load_missing_file_is_config_error(tmp_path):
    with pytest.raises(ConfigError):
        load(tmp_path / "none.yaml")


def test_round_trip():
    cfg = load(EXAMPLE)
    assert parse(yaml.safe_dump(cfgmod.to_data(cfg), sort_keys=False)) == cfg


BAD_PKGS = [
    "x;reboot",
    "com.ok;reboot",
    "nodot",
    "com..x",
    "com.x ",
    "$(id).x",
    "com.x/.A",
    ".com.x",
    "com.x.",
    "com.x\n",
]


@pytest.mark.parametrize("pkg", BAD_PKGS)
def test_rejects_bad_app_package(pkg):
    data = yaml.safe_load(BASE)
    data["apps"]["kb"]["package"] = pkg
    with pytest.raises(ConfigError) as e:
        parse(yaml.safe_dump(data))
    assert repr(pkg) in str(e.value)


@pytest.mark.parametrize("field", ["disable", "uninstall"])
@pytest.mark.parametrize("pkg", BAD_PKGS)
def test_rejects_bad_profile_package(field, pkg):
    with pytest.raises(ConfigError) as e:
        parse(doc(**{f"profile_{field}": [pkg]}))
    assert repr(pkg) in str(e.value)


@pytest.mark.parametrize("pkg", [*BAD_PKGS, "com.x*", "*", "com.*.x", "com.x.*\n"])
def test_rejects_bad_protected_entry(pkg):
    with pytest.raises(ConfigError) as e:
        parse(doc(protected=[pkg]))
    assert repr(pkg) in str(e.value)


def test_accepts_protected_wildcard():
    assert parse(doc(protected=["com.example.*", "org.example_1.Keep"])).protected == [
        "com.example.*",
        "org.example_1.Keep",
    ]


LAUNCHER = {"app": "kb", "activity": "org.example.kb/.Main", "replaces": "com.stock.launcher"}


@pytest.mark.parametrize("pkg", BAD_PKGS)
def test_rejects_bad_launcher_replaces(pkg):
    with pytest.raises(ConfigError) as e:
        parse(doc(profile_launcher={**LAUNCHER, "replaces": pkg}))
    assert repr(pkg) in str(e.value)


@pytest.mark.parametrize(
    "activity",
    ["org.example.kb", "org.example.kb/.Main;reboot", "a/b c", "/x", "a/", "org.x/.M$(id)", "a/b/c", "a.b/.M\n"],
)
def test_rejects_bad_launcher_activity(activity):
    with pytest.raises(ConfigError) as e:
        parse(doc(profile_launcher={**LAUNCHER, "activity": activity}))
    assert repr(activity) in str(e.value)


@pytest.mark.parametrize("activity", ["org.example.kb/.Main", "org.example.kb/org.example.kb.ui.Main$Inner"])
def test_accepts_launcher_activity(activity):
    assert parse(doc(profile_launcher={**LAUNCHER, "activity": activity})).profiles["p"].launcher.activity == activity


@pytest.mark.parametrize("bad", ["a/b", "a b", "a?b", "a#b", "a%b", "');alert(1);('", "-x", "x" * 65, ""])
def test_rejects_unsafe_identifiers(bad):
    text = yaml.safe_dump({"profiles": {"p": {}}, "devices": [{"name": bad, "host": "h", "profile": "p"}]})
    with pytest.raises(ConfigError, match="device name"):
        parse(text)
    with pytest.raises(ConfigError, match="profile name"):
        parse(yaml.safe_dump({"profiles": {bad: {}}}))
    with pytest.raises(ConfigError, match="app id"):
        parse(yaml.safe_dump({"apps": {bad: {"name": "x", "package": "a.b", "source": {"playstore": True}}}}))


@pytest.mark.parametrize("field", ["disable", "uninstall"])
@pytest.mark.parametrize("role", ["keyboard", "launcher"])
def test_rejects_own_launcher_or_keyboard_package_in_debloat_lists(field, role):
    over = {f"profile_{field}": ["org.example.kb"]}
    if role == "keyboard":
        over["profile_keyboard"] = "kb"
    else:
        over["profile_launcher"] = {"app": "kb", "activity": "org.example.kb/.Main"}
    with pytest.raises(ConfigError, match=rf"org\.example\.kb.*{role}"):
        parse(doc(**over))


@pytest.mark.parametrize("key", ["a;reboot", "a b", "$(id)", "a\nb", "", "x" * 129])
def test_rejects_unsafe_setting_key(key):
    with pytest.raises(ConfigError, match="key"):
        parse(doc(profile_settings=[{"ns": "global", "key": key, "value": "1"}]))


def test_accepts_setting_key():
    p = parse(doc(profile_settings=[{"ns": "global", "key": "window_animation_scale.x:1-a", "value": "1"}]))
    assert p.profiles["p"].settings[0].key == "window_animation_scale.x:1-a"


def test_load_non_utf8_file_is_config_error(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_bytes(b"schedule: \xff\xfe\n")
    with pytest.raises(ConfigError, match="cannot read"):
        load(p)


def _skip_doc(skip, playstore=False):
    data = yaml.safe_load(BASE)
    data["apps"]["kb"]["source"] = {"playstore": True} if playstore else {"url": "https://e.com/a.apk"}
    data["apps"]["kb"]["skip"] = skip
    return yaml.safe_dump(data)


def test_skip_roundtrip_and_empty_omitted():
    cfg = parse(_skip_doc(["1.0", "2.0-beta"]))
    assert cfg.apps["kb"].skip == ["1.0", "2.0-beta"]
    assert parse(yaml.safe_dump(cfgmod.to_data(cfg))) == cfg
    plain = parse(BASE)
    assert plain.apps["kb"].skip == []
    assert "skip" not in cfgmod.to_data(plain)["apps"]["kb"]


@pytest.mark.parametrize(
    ("skip", "playstore", "msg"),
    [
        ([" "], False, "app 'kb': skip entry must be a non-empty single line"),
        (["a\nb"], False, "app 'kb': skip entry must be a non-empty single line"),
        (["1.0", "1.0"], False, "app 'kb': duplicate skip entry '1.0'"),
        (["1.0"], True, "app 'kb': a Play Store app cannot have skip entries"),
    ],
)
def test_skip_validation(skip, playstore, msg):
    with pytest.raises(ConfigError) as e:
        parse(_skip_doc(skip, playstore))
    assert msg in "\n".join(e.value.errors)


TEMP_BRIDGE = "com.google.android.tv.remote.service/.ImeBridgeService"


def test_temporary_imes_default_and_not_written():
    cfg = parse("devices: []\n")
    assert cfg.temporary_imes == [TEMP_BRIDGE]
    assert "temporary_imes" not in to_data(cfg)


def test_temporary_imes_empty_list_is_written_and_kept():
    cfg = parse("temporary_imes: []\n")
    assert cfg.temporary_imes == []
    assert to_data(cfg)["temporary_imes"] == []
    assert parse(yaml.safe_dump(to_data(cfg))).temporary_imes == []


@pytest.mark.parametrize("bad", ["com.x", "a b/.C", "/.Only", "com.x/.C;rm"])
def test_temporary_imes_validation(bad):
    with pytest.raises(ConfigError) as e:
        parse(f"temporary_imes: [{bad!r}]\n")
    assert any("temporary_imes" in m for m in e.value.errors)


def _perm_doc(perms, playstore=False):
    data = yaml.safe_load(BASE)
    data["apps"]["kb"]["source"] = {"playstore": True} if playstore else {"url": "https://e.com/a.apk"}
    data["apps"]["kb"]["permissions"] = perms
    return yaml.safe_dump(data)


def test_permissions_roundtrip_and_empty_omitted():
    cfg = parse(_perm_doc(["android.permission.WRITE_EXTERNAL_STORAGE", "org.example.kb.OWN_PERM"]))
    assert cfg.apps["kb"].permissions == ["android.permission.WRITE_EXTERNAL_STORAGE", "org.example.kb.OWN_PERM"]
    assert parse(yaml.safe_dump(cfgmod.to_data(cfg))) == cfg
    plain = parse(BASE)
    assert plain.apps["kb"].permissions == []
    assert "permissions" not in cfgmod.to_data(plain)["apps"]["kb"]


@pytest.mark.parametrize(
    ("perms", "msg"),
    [
        (["WRITE_EXTERNAL_STORAGE"], "app 'kb': permission 'WRITE_EXTERNAL_STORAGE' is not a permission name"),
        (["android permission"], "app 'kb': permission 'android permission' is not a permission name"),
        (
            ["android.permission.A", "android.permission.A"],
            "app 'kb': duplicate permission 'android.permission.A'",
        ),
    ],
)
def test_permissions_validation(perms, msg):
    with pytest.raises(ConfigError) as e:
        parse(_perm_doc(perms))
    assert msg in "\n".join(e.value.errors)


@pytest.mark.parametrize("repo", ["../../x?", "a/b/c", "a", "a/..", "./b", "a b/c", "a/b?x=1"])
def test_github_repo_is_owner_slash_repo(repo):
    from sword.config import GithubSource

    with pytest.raises(ValueError, match="owner/repo"):
        GithubSource(github=repo, assets=["x"])
    assert GithubSource(github=" yuliskov/SmartTube ", assets=["x"]).github == "yuliskov/SmartTube"


@pytest.mark.parametrize("host", ["-s", "--help", "a b", "h:5555", "", "x;y", "h."])
def test_device_host_is_a_plain_name(host):
    from sword.config import Device

    with pytest.raises(ValueError):
        Device(name="d", host=host, profile="p")
    for ok in ("192.0.2.58", "shield-lounge.lan", "tv"):
        assert Device(name="d", host=ok, profile="p").host == ok


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_device_port_range(port):
    from sword.config import Device

    with pytest.raises(ValueError):
        Device(name="d", host="tv", profile="p", port=port)


@pytest.mark.parametrize("field", ["disable", "uninstall"])
def test_rejects_profile_app_package_in_disable_or_uninstall(field):
    with pytest.raises(ConfigError, match=r"'org.example.kb' in " + field + r" is the profile's app 'kb'"):
        parse(doc(**{f"profile_{field}": ["org.example.kb"]}))


def test_rejects_duplicate_settings():
    s = {"ns": "global", "key": "k", "value": "1"}
    with pytest.raises(ConfigError, match="setting global/k is listed twice in settings"):
        parse(doc(profile_settings=[s, {**s, "value": "2"}]))


@pytest.mark.parametrize("field", ["disable", "uninstall", "apps"])
def test_rejects_duplicate_list_entries(field):
    items = ["kb", "kb"] if field == "apps" else ["org.example.x", "org.example.x"]
    with pytest.raises(ConfigError, match=f"listed twice in {field}"):
        parse(doc(**{f"profile_{field}": items}))


def test_rejects_duplicate_entries_in_child_delta():
    data = yaml.safe_load(BASE)
    data["profiles"]["c"] = {
        "extends": "p",
        "disable": {"add": ["org.example.x", "org.example.x"]},
        "settings": {"set": [{"ns": "global", "key": "k", "value": "1"}, {"ns": "global", "key": "k", "value": "2"}]},
    }
    with pytest.raises(ConfigError) as e:
        parse(yaml.safe_dump(data))
    assert any("listed twice in disable add" in m for m in e.value.errors)
    assert any("global/k is listed twice in settings set" in m for m in e.value.errors)


def test_rejects_two_devices_on_one_address():
    devs = [
        {"name": "A", "host": "tv.lan", "profile": "p"},
        {"name": "B", "host": "TV.lan", "port": 5555, "profile": "p"},
    ]
    with pytest.raises(ConfigError, match="TV.lan:5555 is already device 'A'"):
        parse(doc(devices=devs))
    devs[1]["port"] = 5556
    assert len(parse(doc(devices=devs)).devices) == 2


@pytest.mark.parametrize("value", ["a\nb", "a\rb", "a\0b"])
def test_rejects_control_characters_in_setting_values(value):
    with pytest.raises(ConfigError, match="value must be one line without NUL"):
        parse(doc(profile_settings=[{"ns": "global", "key": "k", "value": value}]))
