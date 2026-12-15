from sword.backup import BackupData
from sword.config import App, Config, Launcher, Profile, Setting
from sword.planner import Plan, Step, plan, restore_from_backup, restore_from_profile
from sword.sources import Release
from sword.state import DeviceState

STOCK = "com.stock.launcher"
LAUNCHER_ACT = "com.new.launcher/.Main"


def make_state(**kw) -> DeviceState:
    base: dict = dict(  # noqa: C408
        model="m",
        firmware="f",
        android="11",
        abi="arm64-v8a",
        known=frozenset(),
        installed=frozenset(),
        disabled=frozenset(),
        versions={},
        settings={},
        imes=[],
        default_ime=None,
        home=None,
    )
    base.update(kw)
    return DeviceState(**base)


def app(name: str, package: str, playstore: bool = False) -> App:
    src = {"playstore": True} if playstore else {"url": "https://example.com/a.apk"}
    return App(name=name, package=package, source=src)


def make_config(profile: Profile, **apps: App) -> Config:
    return Config(apps=apps, profiles={"p": profile})


def rel(app_id: str, version: str | None, playstore: bool = False) -> Release:
    return Release(app_id, version, f"https://example.com/{app_id}.apk", None, playstore)


def actions(p: Plan) -> list[str]:
    return [s.action for s in p.steps]


def ids(p: Plan) -> list[str]:
    return [s.id for s in p.steps]


def test_order():
    profile = Profile(
        apps=["kb", "lau"],
        keyboard="kb",
        launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK),
        disable=["com.bloat.a"],
        uninstall=["com.bloat.b"],
        settings=[Setting(ns="global", key="k", value="1")],
    )
    cfg = make_config(profile, kb=app("KB", "com.kb"), lau=app("L", "com.new.launcher"))
    state = make_state(
        known=frozenset({STOCK, "com.bloat.a", "com.bloat.b"}),
        installed=frozenset({STOCK, "com.bloat.a", "com.bloat.b"}),
        settings={("global", "k"): "0"},
        home=f"{STOCK}/.Main",
    )
    p = plan(state, cfg, profile, {"kb": rel("kb", "1.0"), "lau": rel("lau", "2.0")})
    assert actions(p) == [
        "install_apk",
        "install_apk",
        "set_ime",
        "set_home",
        "disable_pkg",
        "disable_pkg",
        "uninstall_pkg",
        "put_setting",
    ]
    by_id = {s.id: s for s in p.steps}
    assert by_id["set_ime:kb"].depends_on == ("install_apk:kb",)
    assert by_id["set_ime:kb"].data == {"package": "com.kb"}
    assert by_id["set_home:lau"].depends_on == ("install_apk:lau",)
    assert by_id[f"disable_pkg:{STOCK}"].depends_on == ("set_home:lau",)
    assert ids(p)[4:] == [
        f"disable_pkg:{STOCK}",
        "disable_pkg:com.bloat.a",
        "uninstall_pkg:com.bloat.b",
        "put_setting:global/k",
    ]
    s = by_id["put_setting:global/k"]
    assert (s.before, s.after) == ("0", "1")
    i = by_id["install_apk:kb"]
    assert (i.before, i.after) == (None, "1.0")
    assert i.data == {"url": "https://example.com/kb.apk", "package": "com.kb", "extract": None}


def test_nothing_to_do():
    profile = Profile(
        apps=["kb", "lau"],
        keyboard="kb",
        launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK),
        disable=["com.bloat.a"],
        uninstall=["com.bloat.b"],
        settings=[Setting(ns="global", key="k", value="1")],
    )
    cfg = make_config(profile, kb=app("KB", "com.kb"), lau=app("L", "com.new.launcher"))
    state = make_state(
        known=frozenset({"com.bloat.b"}),
        installed=frozenset({"com.kb", "com.new.launcher", STOCK, "com.bloat.a"}),
        disabled=frozenset({"com.bloat.a", STOCK}),
        versions={"kb": "1.0", "lau": "2.0"},
        settings={("global", "k"): "1"},
        default_ime="com.kb/.Ime",
        home=LAUNCHER_ACT,
    )
    p = plan(state, cfg, profile, {"kb": rel("kb", "1.0"), "lau": rel("lau", "2.0")})
    assert p == Plan(steps=[], warnings=[])


def _one_app(installed_version: str | None, release_version: str | None = "2.0"):
    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=app("A", "com.a"))
    state = make_state(
        installed=frozenset({"com.a"}) if installed_version is not None else frozenset(),
        versions={"a": installed_version},
    )
    return plan(state, cfg, profile, {"a": rel("a", release_version)})


def test_installs_when_version_differs():
    p = _one_app("1.0")
    assert ids(p) == ["install_apk:a"]
    assert (p.steps[0].before, p.steps[0].after) == ("1.0", "2.0")


def test_skips_when_same():
    assert _one_app("2.0").steps == []


def test_downgrade_warns_not_installs():
    p = _one_app("3.0")
    assert p.steps == []
    assert len(p.warnings) == 1 and "a" in p.warnings[0]


def test_unparseable_versions_are_not_installed_without_a_version_code():
    # the order is unknown: never risk a downgrade, warn instead
    p = _one_app("v-old", "v-new")
    assert p.steps == []
    assert len(p.warnings) == 1 and "cannot be compared" in p.warnings[0]
    assert _one_app("weird", "weird").steps == []
    assert _one_app("9.0", "nightly").steps == []


def test_unparseable_versions_install_when_the_release_version_code_is_known():
    # a plain `install -r` of a lower versionCode is refused by Android itself: safe to try
    import dataclasses

    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=app("A", "com.a"))
    state = make_state(installed=frozenset({"com.a"}), versions={"a": "v-old"})
    release = dataclasses.replace(rel("a", "v-new"), version_code=42)
    assert ids(plan(state, cfg, profile, {"a": release})) == ["install_apk:a"]


def test_missing_release_warns():
    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=app("A", "com.a"))
    p = plan(make_state(), cfg, profile, {})
    assert p.steps == []
    assert p.warnings == ["no release for a"]


def test_disable_skips_not_installed_and_already_disabled():
    profile = Profile(disable=["com.x", "com.gone", "com.off"])
    cfg = make_config(profile)
    state = make_state(
        installed=frozenset({"com.x", "com.off"}),
        disabled=frozenset({"com.off"}),
    )
    assert ids(plan(state, cfg, profile, {})) == ["disable_pkg:com.x"]


def test_uninstall_skips_removed():
    profile = Profile(uninstall=["com.x", "com.gone"])
    cfg = make_config(profile)
    state = make_state(known=frozenset({"com.x", "com.gone"}), installed=frozenset({"com.x"}))
    assert ids(plan(state, cfg, profile, {})) == ["uninstall_pkg:com.x"]


def test_protected_never_planned():
    profile = Profile(disable=["com.ime", "com.home"], uninstall=["com.ime"])
    cfg = make_config(profile)
    state = make_state(
        installed=frozenset({"com.ime", "com.home"}),
        default_ime="com.ime/.Svc",
        home="com.home/.Main",
    )
    p = plan(state, cfg, profile, {})
    assert p.steps == []
    assert any("com.ime" in w for w in p.warnings)
    assert any("com.home" in w for w in p.warnings)


def test_playstore_app_missing_opens_store():
    profile = Profile(
        apps=["lau"],
        launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK),
    )
    cfg = make_config(profile, lau=app("L", "com.new.launcher", playstore=True))
    state = make_state(installed=frozenset({STOCK}), home=f"{STOCK}/.Main")
    p = plan(state, cfg, profile, {"lau": rel("lau", None, playstore=True)})
    assert ids(p) == ["open_playstore:lau"]


def test_playstore_app_installed_is_noop():
    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=app("A", "com.a", playstore=True))
    state = make_state(installed=frozenset({"com.a"}), versions={"a": "1.0"})
    assert plan(state, cfg, profile, {"a": rel("a", None, playstore=True)}).steps == []


def test_set_ime_depends_on_install():
    profile = Profile(apps=["kb"], keyboard="kb")
    cfg = make_config(profile, kb=app("KB", "com.kb"))
    p = plan(make_state(), cfg, profile, {"kb": rel("kb", "1.0")})
    assert ids(p) == ["install_apk:kb", "set_ime:kb"]
    assert p.steps[1].depends_on == ("install_apk:kb",)


def test_set_ime_installed_no_dependency_and_skipped_when_default():
    profile = Profile(apps=["kb"], keyboard="kb")
    cfg = make_config(profile, kb=app("KB", "com.kb"))
    state = make_state(installed=frozenset({"com.kb"}), versions={"kb": "1.0"}, default_ime="other/.Ime")
    p = plan(state, cfg, profile, {"kb": rel("kb", "1.0")})
    assert ids(p) == ["set_ime:kb"]
    assert p.steps[0].depends_on == ()
    assert p.steps[0].before == "other/.Ime"
    state2 = make_state(installed=frozenset({"com.kb"}), versions={"kb": "1.0"}, default_ime="com.kb/.Ime")
    assert plan(state2, cfg, profile, {"kb": rel("kb", "1.0")}).steps == []


def test_launcher_already_home_still_disables_stock():
    profile = Profile(
        apps=["lau"],
        launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK),
    )
    cfg = make_config(profile, lau=app("L", "com.new.launcher"))
    state = make_state(
        installed=frozenset({"com.new.launcher", STOCK}),
        versions={"lau": "2.0"},
        home=LAUNCHER_ACT,
    )
    p = plan(state, cfg, profile, {"lau": rel("lau", "2.0")})
    assert ids(p) == [f"disable_pkg:{STOCK}"]
    assert p.steps[0].depends_on == ()
    assert p.warnings == []


def test_stock_launcher_protected_when_set_home_not_planned_and_home_is_stock():
    # launcher app missing with no release: no set_home, HOME still stock -> protected by HOME rule
    profile = Profile(
        apps=["lau"],
        launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK),
    )
    cfg = make_config(profile, lau=app("L", "com.new.launcher"))
    state = make_state(installed=frozenset({STOCK}), home=f"{STOCK}/.Main")
    p = plan(state, cfg, profile, {})
    assert p.steps == []


def test_put_setting_only_when_different():
    profile = Profile(
        settings=[
            Setting(ns="global", key="a", value="1"),
            Setting(ns="secure", key="b", value="2"),
            Setting(ns="system", key="c", value="3"),
        ]
    )
    cfg = make_config(profile)
    state = make_state(settings={("global", "a"): "1", ("secure", "b"): None, ("system", "c"): "9"})
    p = plan(state, cfg, profile, {})
    assert ids(p) == ["put_setting:secure/b", "put_setting:system/c"]
    assert (p.steps[0].before, p.steps[0].after) == (None, "2")


def test_restore_profile():
    profile = Profile(
        disable=["com.a", "com.b", "com.nvidia.ota"],
        uninstall=["com.u1", "com.u2", "com.u3"],
        settings=[
            Setting(ns="global", key="s1", value="x"),
            Setting(ns="global", key="s2", value="x"),
            Setting(ns="global", key="s3", value="x"),
            Setting(ns="global", key="s4", value="x"),
        ],
    )
    state = make_state(
        known=frozenset({"com.u1", "com.u2"}),
        installed=frozenset({"com.u2"}),
        disabled=frozenset({"com.a", "com.nvidia.ota"}),
        settings={
            ("global", "s1"): "x",
            ("global", "s2"): "x",
            ("global", "s3"): "x",
            ("global", "s4"): None,
        },
    )
    backups = {("global", "s1"): "old", ("global", "s2"): None, ("global", "s3"): "x", ("global", "s4"): None}
    p = restore_from_profile(state, profile, backups)
    assert ids(p) == [
        "enable_pkg:com.a",
        "reinstall_pkg:com.u1",
        "put_setting:global/s1",
        "delete_setting:global/s2",
    ]
    assert (p.steps[2].before, p.steps[2].after) == ("x", "old")
    assert any("com.nvidia.ota" in w for w in p.warnings)
    p2 = restore_from_profile(state, profile, backups, include_ota=True)
    assert "enable_pkg:com.nvidia.ota" in ids(p2)
    assert not p2.warnings


def test_step_is_frozen():
    s = Step("a:b", "enable_pkg", "b", None, None)
    assert s.depends_on == () and s.data == {}


def _launcher_case(*, home, installed=frozenset({STOCK}), releases=None, disable=(), uninstall=()):
    profile = Profile(
        apps=["lau"],
        launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK),
        disable=list(disable),
        uninstall=list(uninstall),
    )
    cfg = make_config(profile, lau=app("L", "com.new.launcher"))
    state = make_state(installed=frozenset(installed), known=frozenset(installed), home=home)
    return plan(state, cfg, profile, releases or {})


def test_stock_not_disabled_without_confirmed_launcher():
    for home in (None, "android/com.android.internal.app.ResolverActivity", f"{STOCK}/.Main"):
        p = _launcher_case(home=home)
        assert p.steps == [], home
        assert f"{STOCK} stays enabled: launcher lau not confirmed as HOME" in p.warnings


def test_replaces_in_disable_goes_through_gate():
    p = _launcher_case(home=None, disable=[STOCK])
    assert p.steps == []
    p = _launcher_case(home=None, disable=[STOCK], releases={"lau": rel("lau", "2.0")})
    assert ids(p) == ["install_apk:lau", "set_home:lau", f"disable_pkg:{STOCK}"]
    assert p.steps[2].depends_on == ("set_home:lau",)


def test_replaces_in_uninstall_never_planned():
    p = _launcher_case(home=f"{STOCK}/.Main", uninstall=[STOCK], releases={"lau": rel("lau", "2.0")})
    assert f"uninstall_pkg:{STOCK}" not in ids(p)
    assert "set_home:lau" in ids(p)
    assert f"{STOCK} is the replaced launcher; not uninstalled" in p.warnings


def test_stock_disabled_without_dependency_when_launcher_is_home():
    p = _launcher_case(home=LAUNCHER_ACT, installed={STOCK, "com.new.launcher"})
    assert ids(p) == [f"disable_pkg:{STOCK}"] and p.steps[0].depends_on == ()


def _backup(**kw) -> BackupData:
    base: dict = dict(known=frozenset(), installed=frozenset(), disabled=frozenset(), home=None, settings={})  # noqa: C408
    base.update(kw)
    return BackupData(**base)


def _cfg() -> Config:
    return make_config(Profile())


def test_restore_from_backup_package_states():
    b = _backup(
        known=frozenset({"dis", "en", "gone", "added"}),
        installed=frozenset({"dis", "en"}),
        disabled=frozenset({"dis"}),
    )
    s = make_state(
        known=frozenset({"dis", "en", "gone", "added"}),
        installed=frozenset({"dis", "en", "added"}),
        disabled=frozenset({"en"}),
    )
    p = restore_from_backup(s, _cfg(), b)
    assert sorted(ids(p)) == ["disable_pkg:dis", "enable_pkg:en", "uninstall_pkg:added"]


def test_restore_from_backup_reinstalls_removed():
    b = _backup(known=frozenset({"x"}), installed=frozenset({"x"}))
    s = make_state(known=frozenset({"x"}), installed=frozenset())
    assert ids(restore_from_backup(s, _cfg(), b)) == ["reinstall_pkg:x"]


def test_restore_from_backup_leaves_packages_absent_from_backup():
    b = _backup(known=frozenset({"old"}), installed=frozenset({"old"}))
    s = make_state(known=frozenset({"old", "new"}), installed=frozenset({"old", "new"}), disabled=frozenset({"new"}))
    assert restore_from_backup(s, _cfg(), b).steps == []


def test_restore_from_backup_old_format_no_install_changes():
    b = _backup(known=frozenset({"x", "y"}), installed=None, disabled=frozenset({"y"}))
    s = make_state(known=frozenset({"x", "y"}), installed=frozenset({"y"}), disabled=frozenset())
    assert ids(restore_from_backup(s, _cfg(), b)) == ["disable_pkg:y"]


def test_restore_from_backup_home():
    b = _backup(home="com.old/.Main")
    s = make_state(home="com.new/.Main", installed=frozenset({"com.old"}))
    st = restore_from_backup(s, _cfg(), b).steps
    assert [(x.action, x.target, x.before, x.after, x.data) for x in st] == [
        ("set_home", "com.old/.Main", "com.new/.Main", "com.old/.Main", {"activity": "com.old/.Main"})
    ]
    assert restore_from_backup(make_state(home="com.old/.Main"), _cfg(), b).steps == []
    assert restore_from_backup(s, _cfg(), _backup(home=None)).steps == []


def test_restore_from_backup_never_touches_settings():
    b = _backup(settings={("global", "k"): "1"})
    assert restore_from_backup(make_state(settings={("global", "k"): "2"}), _cfg(), b).steps == []


def test_restore_from_backup_protected_not_disabled_or_uninstalled():
    b = _backup(
        known=frozenset({"com.stock.launcher", "com.nvidia.ota"}),
        installed=frozenset({"com.stock.launcher"}),
        disabled=frozenset({"com.stock.launcher"}),
    )
    s = make_state(
        known=frozenset({"com.stock.launcher", "com.nvidia.ota"}),
        installed=frozenset({"com.stock.launcher", "com.nvidia.ota"}),
        home="com.stock.launcher/.Main",
    )
    p = restore_from_backup(s, _cfg(), b)
    assert not any(x.action in ("disable_pkg", "uninstall_pkg") and x.target == "com.stock.launcher" for x in p.steps)
    assert any("protected" in w for w in p.warnings)


def test_restore_from_backup_ota_not_enabled_unless_requested():
    b = _backup(known=frozenset({"com.nvidia.ota"}), installed=frozenset({"com.nvidia.ota"}))
    s = make_state(
        known=frozenset({"com.nvidia.ota"}),
        installed=frozenset({"com.nvidia.ota"}),
        disabled=frozenset({"com.nvidia.ota"}),
    )
    p = restore_from_backup(s, _cfg(), b)
    assert p.steps == [] and any("com.nvidia.ota" in w for w in p.warnings)
    assert ids(restore_from_backup(s, _cfg(), b, include_ota=True)) == ["enable_pkg:com.nvidia.ota"]


def test_restore_from_backup_set_home_depends_on_enable():
    b = _backup(known=frozenset({"com.stock"}), installed=frozenset({"com.stock"}), home="com.stock/.Main")
    s = make_state(
        known=frozenset({"com.stock"}),
        installed=frozenset({"com.stock"}),
        disabled=frozenset({"com.stock"}),
        home="x/.M",
    )
    p = restore_from_backup(s, _cfg(), b)
    assert ids(p) == ["enable_pkg:com.stock", "set_home:com.stock/.Main"]
    assert p.steps[1].depends_on == ("enable_pkg:com.stock",)


def test_restore_from_backup_set_home_depends_on_reinstall():
    b = _backup(known=frozenset({"com.stock"}), installed=frozenset({"com.stock"}), home="com.stock/.Main")
    s = make_state(known=frozenset({"com.stock"}), home="x/.M")
    p = restore_from_backup(s, _cfg(), b)
    assert ids(p) == ["reinstall_pkg:com.stock", "set_home:com.stock/.Main"]
    assert p.steps[1].depends_on == ("reinstall_pkg:com.stock",)


def test_restore_from_backup_home_not_on_device_skipped():
    b = _backup(known=frozenset({"com.gone"}), installed=frozenset({"com.gone"}), home="com.gone/.Main")
    for s in (make_state(home="x/.M"), make_state(known=frozenset({"com.gone"}), home="x/.M")):
        p = restore_from_backup(s, _cfg(), b)
        if s.known:
            assert ids(p) == ["reinstall_pkg:com.gone", "set_home:com.gone/.Main"]
        else:
            assert p.steps == []
            assert "com.gone/.Main from the backup is not on the device; HOME not changed" in p.warnings


def test_restore_from_backup_home_handoff_in_one_run():
    b = _backup(
        known=frozenset({"com.stock", "com.pj"}),
        installed=frozenset({"com.stock", "com.pj"}),
        disabled=frozenset({"com.stock"}),
        home="com.pj/.Main",
    )
    s = make_state(
        known=frozenset({"com.stock", "com.pj"}),
        installed=frozenset({"com.stock", "com.pj"}),
        home="com.stock/.Main",
        default_ime="com.ime/.S",
    )
    p = restore_from_backup(s, _cfg(), b)
    assert ids(p) == ["set_home:com.pj/.Main", "disable_pkg:com.stock"]
    assert p.steps[1].depends_on == ("set_home:com.pj/.Main",)
    assert p.warnings == []


def test_restore_from_backup_handoff_keeps_ime_package_protected():
    b = _backup(
        known=frozenset({"com.stock", "com.pj"}),
        installed=frozenset({"com.stock", "com.pj"}),
        disabled=frozenset({"com.stock"}),
        home="com.pj/.Main",
    )
    s = make_state(
        known=frozenset({"com.stock", "com.pj"}),
        installed=frozenset({"com.stock", "com.pj"}),
        home="com.stock/.Main",
        default_ime="com.stock/.Ime",
    )
    assert ids(restore_from_backup(s, _cfg(), b)) == ["set_home:com.pj/.Main"]


def test_restore_from_backup_disabled_and_removed_now_reinstall_then_disable():
    b = _backup(known=frozenset({"x"}), installed=frozenset({"x"}), disabled=frozenset({"x"}))
    s = make_state(known=frozenset({"x"}))
    p = restore_from_backup(s, _cfg(), b)
    assert ids(p) == ["reinstall_pkg:x", "disable_pkg:x"]
    assert p.steps[1].depends_on == ("reinstall_pkg:x",)


# -- C1: com.nvidia.ota is never reinstalled without include_ota -------------

OTA = "com.nvidia.ota"


def test_restore_profile_never_reinstalls_ota_without_include_ota():
    profile = Profile(uninstall=[OTA])
    state = make_state(known=frozenset({OTA}), installed=frozenset())
    p = restore_from_profile(state, profile, {})
    assert p.steps == []
    assert any(OTA in w for w in p.warnings)
    assert ids(restore_from_profile(state, profile, {}, include_ota=True)) == [f"reinstall_pkg:{OTA}"]


def test_restore_from_backup_never_reinstalls_ota_without_include_ota():
    b = _backup(known=frozenset({OTA}), installed=frozenset({OTA}), disabled=frozenset({OTA}))
    s = make_state(known=frozenset({OTA}), installed=frozenset())
    p = restore_from_backup(s, _cfg(), b)
    assert p.steps == []  # neither the reinstall nor the dependent disable
    assert any(OTA in w for w in p.warnings)
    p2 = restore_from_backup(s, _cfg(), b, include_ota=True)
    assert ids(p2) == [f"reinstall_pkg:{OTA}", f"disable_pkg:{OTA}"]


# -- I1: the configured launcher and keyboard packages stay protected --------


def test_plan_never_disables_configured_launcher_or_keyboard():
    profile = Profile(
        apps=["kb", "lau"],
        keyboard="kb",
        launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK),
        disable=["com.new.launcher"],
        uninstall=["com.kb"],
    )
    cfg = make_config(profile, kb=app("KB", "com.kb", playstore=True), lau=app("L", "com.new.launcher", playstore=True))
    s = make_state(
        known=frozenset({STOCK, "com.new.launcher", "com.kb"}),
        installed=frozenset({STOCK, "com.new.launcher", "com.kb"}),
        home=f"{STOCK}/.Main",
        default_ime="com.other/.Ime",
    )
    p = plan(s, cfg, profile, {})
    assert ids(p) == ["set_ime:kb", "set_home:lau", f"disable_pkg:{STOCK}"]
    assert "com.new.launcher is protected, not disabling" in p.warnings
    assert "com.kb is protected, not uninstalling" in p.warnings


def test_restore_from_backup_keeps_new_home_package():
    b = _backup(
        known=frozenset({"com.stock", "com.pj"}),
        installed=frozenset({"com.stock", "com.pj"}),
        disabled=frozenset({"com.pj"}),
        home="com.pj/.Main",
    )
    s = make_state(
        known=frozenset({"com.stock", "com.pj"}),
        installed=frozenset({"com.stock", "com.pj"}),
        home="com.stock/.Main",
    )
    p = restore_from_backup(s, _cfg(), b)
    assert p.steps == []
    assert any("com.pj/.Main" in w and "HOME not changed" in w for w in p.warnings)
    assert "com.pj is protected, not disabling" in p.warnings


def test_restore_from_backup_uninstall_handoff_waits_for_set_home():
    b = _backup(known=frozenset({"com.stock", "com.pj"}), installed=frozenset({"com.pj"}), home="com.pj/.Main")
    s = make_state(
        known=frozenset({"com.stock", "com.pj"}),
        installed=frozenset({"com.stock", "com.pj"}),
        home="com.stock/.Main",
        default_ime="com.ime/.S",
    )
    p = restore_from_backup(s, _cfg(), b)
    assert ids(p) == ["set_home:com.pj/.Main", "uninstall_pkg:com.stock"]
    assert p.steps[1].depends_on == ("set_home:com.pj/.Main",)


# -- M-a: long and short component forms are the same activity -------------

LONG_ACT = "com.new.launcher/com.new.launcher.Main"


def test_launcher_long_form_matches_short_home():
    profile = Profile(apps=["lau"], launcher=Launcher(app="lau", activity=LONG_ACT, replaces=STOCK))
    cfg = make_config(profile, lau=app("L", "com.new.launcher", playstore=True))
    s = make_state(
        known=frozenset({STOCK, "com.new.launcher"}),
        installed=frozenset({STOCK, "com.new.launcher"}),
        home=LAUNCHER_ACT,
    )
    p = plan(s, cfg, profile, {})
    assert ids(p) == [f"disable_pkg:{STOCK}"]  # HOME already right, the stock launcher can go


def test_restore_from_backup_long_form_home_is_same():
    b = _backup(home="com.old/com.old.Main")
    assert (
        restore_from_backup(make_state(home="com.old/.Main", installed=frozenset({"com.old"})), _cfg(), b).steps == []
    )


def _blocked(installed_version: str | None):
    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=app("A", "com.a"))
    state = make_state(
        installed=frozenset({"com.a"}) if installed_version is not None else frozenset(),
        versions={"a": installed_version},
    )
    r = Release("a", "2.0", "https://example.com/a.apk", None, blocked=True)
    return plan(state, cfg, profile, {"a": r})


def test_blocked_installed_app_warns_no_step():
    p = _blocked("1.0")
    assert p.steps == []
    assert p.warnings == ["A 2.0 skipped (blocked), staying on 1.0"]


def test_blocked_missing_app_warns_no_step():
    p = _blocked(None)
    assert p.steps == []
    assert p.warnings == ["A: every known version is blocked"]


def test_unblocked_release_installs_as_before():
    assert Release("a", "2.0", "u", None).blocked is False
    p = _one_app("1.0")
    assert ids(p) == ["install_apk:a"] and p.warnings == []


# -- permissions --------------------------------------------------------------

PERM_W = "android.permission.WRITE_EXTERNAL_STORAGE"
PERM_R = "android.permission.READ_EXTERNAL_STORAGE"


def perm_app(permissions: list[str]) -> App:
    return App(name="A", package="com.a", source={"url": "https://e.com/a.apk"}, permissions=permissions)


def test_grant_steps_only_for_missing_permissions():
    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=perm_app([PERM_W, PERM_R]))
    state = make_state(installed=frozenset({"com.a"}), versions={"a": "1.0"}, granted={"a": frozenset({PERM_R})})
    p = plan(state, cfg, profile, {"a": rel("a", "1.0")})
    assert ids(p) == [f"grant_perm:a:{PERM_W}"]
    step = p.steps[0]
    assert (step.action, step.target, step.after) == ("grant_perm", "a", PERM_W)
    assert step.data == {"package": "com.a", "permission": PERM_W}
    assert step.depends_on == ()


def test_grant_steps_after_a_fresh_install_depend_on_it():
    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=perm_app([PERM_W]))
    state = make_state(granted={"a": frozenset()})
    p = plan(state, cfg, profile, {"a": rel("a", "1.0")})
    assert ids(p) == ["install_apk:a", f"grant_perm:a:{PERM_W}"]
    assert p.steps[1].depends_on == ("install_apk:a",)


def test_no_grant_step_when_every_permission_is_granted():
    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=perm_app([PERM_W]))
    state = make_state(installed=frozenset({"com.a"}), versions={"a": "1.0"}, granted={"a": frozenset({PERM_W})})
    assert plan(state, cfg, profile, {"a": rel("a", "1.0")}).steps == []


# -- disabled profile apps, IME switch, restore of HOME/IME ---------------------------------------------------


def test_disabled_profile_app_is_enabled_first():
    profile = Profile(
        apps=["kb", "lau"], keyboard="kb", launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK)
    )
    cfg = make_config(profile, kb=app("KB", "com.kb"), lau=app("L", "com.new.launcher"))
    cfg.apps["kb"].permissions = ["android.permission.X"]
    state = make_state(
        installed=frozenset({"com.kb", "com.new.launcher", STOCK}),
        disabled=frozenset({"com.kb", "com.new.launcher"}),
        versions={"kb": "1.0", "lau": "2.0"},
        home=f"{STOCK}/.Main",
    )
    p = plan(state, cfg, profile, {"kb": rel("kb", "1.1"), "lau": rel("lau", "2.0")})
    by_id = {s.id: s for s in p.steps}
    assert ids(p)[:2] == ["enable_pkg:com.kb", "enable_pkg:com.new.launcher"]
    assert by_id["install_apk:kb"].depends_on == ("enable_pkg:com.kb",)
    assert by_id["grant_perm:kb:android.permission.X"].depends_on == ("enable_pkg:com.kb", "install_apk:kb")
    assert by_id["set_ime:kb"].depends_on == ("enable_pkg:com.kb", "install_apk:kb")
    assert by_id["set_home:lau"].depends_on == ("enable_pkg:com.new.launcher",)


def test_enabled_profile_app_gets_no_enable_step():
    profile = Profile(apps=["kb"], keyboard="kb")
    cfg = make_config(profile, kb=app("KB", "com.kb"))
    state = make_state(installed=frozenset({"com.kb"}), versions={"kb": "1.0"}, default_ime="com.kb/.Ime")
    assert plan(state, cfg, profile, {"kb": rel("kb", "1.0")}).steps == []


def test_old_keyboard_disabled_after_switch_in_one_apply():
    profile = Profile(apps=["kb"], keyboard="kb", disable=["com.old.kb"], uninstall=[])
    cfg = make_config(profile, kb=app("KB", "com.kb"))
    state = make_state(
        installed=frozenset({"com.kb", "com.old.kb"}), versions={"kb": "1.0"}, default_ime="com.old.kb/.Ime"
    )
    p = plan(state, cfg, profile, {"kb": rel("kb", "1.0")})
    assert ids(p) == ["set_ime:kb", "disable_pkg:com.old.kb"]
    assert p.steps[1].depends_on == ("set_ime:kb",)
    assert not any("protected" in w for w in p.warnings)


def test_old_keyboard_uninstall_waits_for_switch():
    profile = Profile(apps=["kb"], keyboard="kb", uninstall=["com.old.kb"])
    cfg = make_config(profile, kb=app("KB", "com.kb"))
    state = make_state(
        installed=frozenset({"com.kb", "com.old.kb"}), versions={"kb": "1.0"}, default_ime="com.old.kb/.Ime"
    )
    p = plan(state, cfg, profile, {"kb": rel("kb", "1.0")})
    assert ids(p) == ["set_ime:kb", "uninstall_pkg:com.old.kb"]
    assert p.steps[1].depends_on == ("set_ime:kb",)


def test_current_keyboard_stays_protected_without_switch():
    profile = Profile(apps=[], disable=["com.old.kb"])
    cfg = make_config(profile)
    state = make_state(installed=frozenset({"com.old.kb"}), default_ime="com.old.kb/.Ime")
    p = plan(state, cfg, profile, {})
    assert p.steps == [] and "com.old.kb is protected, not disabling" in p.warnings


def test_restore_from_profile_reenables_replaced_launcher_and_resets_home_and_ime():
    profile = Profile(
        apps=["kb", "lau"],
        keyboard="kb",
        launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK),
        disable=["com.old.kb"],
    )
    state = make_state(
        installed=frozenset({"com.kb", "com.new.launcher", STOCK, "com.old.kb"}),
        disabled=frozenset({STOCK, "com.old.kb"}),
        default_ime="com.kb/.Ime",
        home=LAUNCHER_ACT,
    )
    p = restore_from_profile(state, profile, {}, home=f"{STOCK}/.Main", ime="com.old.kb/.Ime")
    assert ids(p) == [
        "enable_pkg:com.old.kb",
        f"enable_pkg:{STOCK}",
        f"set_home:{STOCK}/.Main",
        "set_ime:com.old.kb",
    ]
    by_id = {s.id: s for s in p.steps}
    assert by_id[f"set_home:{STOCK}/.Main"].depends_on == (f"enable_pkg:{STOCK}",)
    assert by_id[f"set_home:{STOCK}/.Main"].data == {"activity": f"{STOCK}/.Main"}
    assert by_id["set_ime:com.old.kb"].depends_on == ("enable_pkg:com.old.kb",)
    assert by_id["set_ime:com.old.kb"].data == {"package": "com.old.kb"}


def test_restore_from_profile_without_backup_home_keeps_home():
    profile = Profile(apps=["lau"], launcher=Launcher(app="lau", activity=LAUNCHER_ACT, replaces=STOCK))
    state = make_state(installed=frozenset({"com.new.launcher", STOCK}), disabled=frozenset({STOCK}), home=LAUNCHER_ACT)
    p = restore_from_profile(state, profile, {})
    assert ids(p) == [f"enable_pkg:{STOCK}"]
    assert any("HOME not changed" in w for w in p.warnings)


def test_empty_or_null_setting_value_is_not_permanent_drift():
    profile = Profile(
        settings=[
            Setting(ns="global", key="a", value=""),
            Setting(ns="global", key="b", value="null"),
            Setting(ns="global", key="c", value=" 1 "),
        ]
    )
    cfg = make_config(profile)
    # what `settings get` reads back after `settings put` of those values
    state = make_state(settings={("global", "a"): None, ("global", "b"): None, ("global", "c"): "1"})
    assert plan(state, cfg, profile, {}).steps == []
    state = make_state(settings={("global", "a"): "x", ("global", "b"): None, ("global", "c"): "1"})
    p = plan(state, cfg, profile, {})
    assert ids(p) == ["put_setting:global/a"] and p.steps[0].data["value"] == ""


def test_restore_from_profile_empty_backup_value_matches_unset():
    profile = Profile(settings=[Setting(ns="global", key="a", value="1")])
    state = make_state(settings={("global", "a"): None})
    assert restore_from_profile(state, profile, {("global", "a"): ""}).steps == []


def test_same_version_name_rebuild_installs_when_the_version_code_is_higher():
    import dataclasses

    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=app("A", "com.a"))
    state = make_state(installed=frozenset({"com.a"}), versions={"a": "1.0"}, version_codes={"a": 10})
    assert ids(plan(state, cfg, profile, {"a": dataclasses.replace(rel("a", "1.0"), version_code=11)})) == [
        "install_apk:a"
    ]
    assert plan(state, cfg, profile, {"a": dataclasses.replace(rel("a", "1.0"), version_code=10)}).steps == []
    assert plan(state, cfg, profile, {"a": rel("a", "1.0")}).steps == []


def test_installed_version_code_decides_a_downgrade():
    import dataclasses

    profile = Profile(apps=["a"])
    cfg = make_config(profile, a=app("A", "com.a"))
    # the names say newer, the codes say older: Android compares codes, so do not install
    state = make_state(installed=frozenset({"com.a"}), versions={"a": "1.0"}, version_codes={"a": 20})
    p = plan(state, cfg, profile, {"a": dataclasses.replace(rel("a", "2.0"), version_code=19)})
    assert p.steps == [] and "not downgrading" in p.warnings[0]


def test_restore_from_profile_reinstalls_an_uninstalled_launcher_and_keyboard_before_switching_back():
    # the launcher and keyboard from before sword were uninstalled by the profile: reinstall, then switch to them
    profile = Profile(
        apps=["kb", "lau"],
        keyboard="kb",
        launcher=Launcher(app="lau", activity=LAUNCHER_ACT),
        uninstall=[STOCK, "com.old.kb"],
    )
    state = make_state(
        known=frozenset({"com.kb", "com.new.launcher", STOCK, "com.old.kb"}),
        installed=frozenset({"com.kb", "com.new.launcher"}),
        default_ime="com.kb/.Ime",
        home=LAUNCHER_ACT,
    )
    p = restore_from_profile(state, profile, {}, home=f"{STOCK}/.Main", ime="com.old.kb/.Ime")
    assert ids(p) == [
        f"reinstall_pkg:{STOCK}",
        "reinstall_pkg:com.old.kb",
        f"set_home:{STOCK}/.Main",
        "set_ime:com.old.kb",
    ]
    by_id = {s.id: s for s in p.steps}
    assert by_id[f"set_home:{STOCK}/.Main"].depends_on == (f"reinstall_pkg:{STOCK}",)
    assert by_id["set_ime:com.old.kb"].depends_on == ("reinstall_pkg:com.old.kb",)
    assert not any("not on the device" in w for w in p.warnings)
