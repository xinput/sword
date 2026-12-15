import logging
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select

from sword.config import parse, resolve_profile
from sword.db import LogRow, Run, Snapshot
from sword.executor import Event
from sword.runs import _Bus
from sword.web import protection, routes_debloat

NAV = ["/devices", "/profiles", "/apps", "/activity", "/backups", "/system"]
PKG_A = "com.example.alpha"
PKG_B = "com.example.beta"
BACKUP = "20260101-120000.txt"
EXAMPLE = Path(__file__).parent.parent / "examples/config.shield.yaml"
KATNISS = "com.google.android.katniss"  # in the example's shield disable list
DNS = "global/default_dns_server"  # the first setting of the example's shield profile


def state(client):
    return client.app.state.sword


def dev(client):
    return state(client).config.devices[0]


def add_snapshot(client, name, known=(), installed=(), disabled=(), settings=None, ime=None, home=None, taken_at=None):
    with state(client).sessions() as s:
        snap = Snapshot(
            device=name,
            packages={"known": sorted(known), "installed": sorted(installed), "disabled": sorted(disabled)},
            settings=settings or {},
            ime=ime,
            home=home,
        )
        if taken_at:
            snap.taken_at = taken_at
        s.add(snap)
        s.commit()


def write_backup(client, name, file=BACKUP, text="# model fw\n## pm list packages -u\npackage:com.example.alpha\n"):
    d = state(client).settings.backups_dir / name
    d.mkdir(parents=True, exist_ok=True)
    (d / file).write_text(text)
    return d / file


def _device_free(client, device):
    """The worker has left the device: it is not active and its lock is free (both come after the status commit)."""
    manager = state(client).manager
    if device in manager.active():
        return False
    lock = manager._lock(device)
    if not lock.acquire(blocking=False):
        return False
    lock.release()
    return True


def wait_finished(client, run_id, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with state(client).sessions() as s:
            run = s.get(Run, run_id)
            if run.status != "running" and _device_free(client, run.device):
                return run
        time.sleep(0.02)
    raise AssertionError("run did not finish")


def picks(*items):
    """Debloat form fields: one `r:<pkg>` radio value per `pkg|choice` item."""
    return {f"r:{i.split('|')[0]}": i.split("|")[1] for i in items}


def profile_of(client):
    st = state(client)
    return st.config.profiles[dev(client).profile]


def with_kid(make_client, **kid):
    """Client on the example config plus a child profile `kid` that extends `shield`."""
    data = yaml.safe_load(EXAMPLE.read_text())
    data["profiles"]["kid"] = {"extends": "shield", **kid}
    return make_client(yaml.safe_dump(data))


def saved(client, profile):
    """The profile as written to config.yaml (raw YAML data); the file must still parse."""
    text = state(client).settings.config_path.read_text()
    parse(text)
    return yaml.safe_load(text)["profiles"][profile]


@pytest.mark.parametrize("path", NAV)
def test_nav_links_resolve(make_client, path) -> None:
    client = make_client()
    r = client.get(path)
    assert r.status_code == 200
    for p in NAV:
        assert f'href="{p}"' in r.text


# -- debloat ------------------------------------------------------------------


def fake_device(client, known, installed, disabled, ime="com.ime.x/.Svc", home="com.home.y/.Main"):
    adb = state(client).manager.adb
    adb.replies["pm list packages -u"] = "\n".join(f"package:{p}" for p in known)
    adb.replies["pm list packages -d"] = "\n".join(f"package:{p}" for p in disabled)
    adb.replies["pm list packages"] = "\n".join(f"package:{p}" for p in installed)
    adb.replies["settings get secure default_input_method"] = ime
    adb.replies["cmd package resolve-activity"] = f"priority=0\n{home}"
    return adb


def test_debloat_live_read_shows_states_and_choices(make_client) -> None:
    client = make_client()
    d = dev(client)
    fake_device(client, [PKG_A, PKG_B, "com.android.vending"], [PKG_A, "com.android.vending"], [PKG_A])
    r = client.get(f"/profiles/{d.profile}/debloat?device={d.name}")
    assert r.status_code == 200
    assert PKG_A in r.text and PKG_B in r.text
    assert "disabled" in r.text and "removed" in r.text
    assert "protected" in r.text.lower()
    assert "device not reachable" not in r.text


def test_debloat_falls_back_to_snapshot_when_unreachable(make_client, monkeypatch) -> None:
    monkeypatch.setattr(routes_debloat, "LIVE_BUDGET", 0.05)
    monkeypatch.setattr(routes_debloat, "LIVE_INTERVAL", 0.01)
    client = make_client()
    d = dev(client)
    state(client).manager.adb.states = ["offline"]
    add_snapshot(client, d.name, known=[PKG_A], installed=[PKG_A])
    r = client.get(f"/profiles/{d.profile}/debloat?device={d.name}")
    assert r.status_code == 200
    assert "device not reachable, showing snapshot from" in r.text
    assert PKG_A in r.text


def test_debloat_unreachable_without_snapshot_shows_message(make_client, monkeypatch) -> None:
    monkeypatch.setattr(routes_debloat, "LIVE_BUDGET", 0.05)
    monkeypatch.setattr(routes_debloat, "LIVE_INTERVAL", 0.01)
    client = make_client()
    d = dev(client)
    state(client).manager.adb.states = ["offline"]
    r = client.get(f"/profiles/{d.profile}/debloat?device={d.name}")
    assert r.status_code == 200
    assert "no snapshot" in r.text.lower()
    assert "<table" not in r.text.split('<main id="main">')[1].split("</main>")[0] or PKG_A not in r.text


def test_debloat_active_run_uses_snapshot_without_connecting(make_client) -> None:
    client = make_client()
    d = dev(client)
    add_snapshot(client, d.name, known=[PKG_A], installed=[PKG_A])
    adb = state(client).manager.adb
    state(client).manager._active[d.name] = 99
    r = client.get(f"/profiles/{d.profile}/debloat?device={d.name}")
    assert r.status_code == 200 and PKG_A in r.text
    assert "run is active" in r.text
    assert not [c for c in adb.calls if c[0] in ("connect", "shell")]


def test_debloat_save_writes_lists_and_keeps_unshown(make_client) -> None:
    client = make_client()
    d = dev(client)
    before = profile_of(client)
    kept_disable = list(before.disable)
    r = client.post(
        "/debloat",
        data={"profile": d.profile, **picks(f"{PKG_A}|disable", f"{PKG_B}|uninstall", "com.netflix.ninja|keep")},
    )
    assert r.status_code == 303
    p = profile_of(client)
    assert PKG_A in p.disable and PKG_B in p.uninstall
    assert "com.netflix.ninja" not in p.uninstall
    assert all(x in p.disable for x in kept_disable)  # unshown packages keep membership
    assert "com.zattoo.player" in p.uninstall
    # moving between lists
    client.post("/debloat", data={"profile": d.profile, **picks(f"{PKG_A}|uninstall")})
    p = profile_of(client)
    assert PKG_A in p.uninstall and PKG_A not in p.disable


def test_debloat_protected_cannot_be_saved(make_client) -> None:
    client = make_client()
    d = dev(client)
    text = state(client).settings.config_path.read_text()
    r = client.post("/debloat", data={"profile": d.profile, **picks(f"{PKG_A}|disable", "com.android.vending|disable")})
    assert r.status_code == 400
    assert state(client).settings.config_path.read_text() == text
    assert PKG_A not in profile_of(client).disable
    # keep for a protected package is fine
    assert client.post("/debloat", data={"profile": d.profile, **picks("com.android.vending|keep")}).status_code == 303


def test_debloat_home_and_ime_are_protected(make_client) -> None:
    client = make_client()
    d = dev(client)
    add_snapshot(
        client, d.name, known=[PKG_A, PKG_B], installed=[PKG_A, PKG_B], ime=f"{PKG_A}/.Ime", home=f"{PKG_B}/.Home"
    )
    page = client.get(f"/profiles/{d.profile}/debloat?device={d.name}&source=snapshot")
    assert page.status_code == 200
    for pkg in (PKG_A, PKG_B):
        assert client.post("/debloat", data={"profile": d.profile, **picks(f"{pkg}|uninstall")}).status_code == 400


def test_debloat_validates_input(make_client) -> None:
    client = make_client()
    d = dev(client)
    assert client.post("/debloat", data={"profile": d.profile, **picks("bad name|disable")}).status_code == 400
    assert client.post("/debloat", data={"profile": d.profile, **picks(f"{PKG_A}|nuke")}).status_code == 400
    assert client.post("/debloat", data={"profile": "nope", **picks(f"{PKG_A}|disable")}).status_code == 404
    assert client.get("/profiles/nope/debloat").status_code == 404


def test_debloat_save_ignores_keep_for_dotless_packages(make_client) -> None:
    # the device lists the framework as plain "android"; the form posts a keep choice for every row
    client = make_client()
    d = dev(client)
    r = client.post("/debloat", data={"profile": d.profile, **picks(f"{PKG_A}|disable", "android|keep")})
    assert r.status_code == 303
    assert PKG_A in profile_of(client).disable
    assert client.post("/debloat", data={"profile": d.profile, **picks("android|disable")}).status_code == 400


def test_debloat_post_409_on_invalid_config(make_client) -> None:
    client = make_client("devices:\n  - {name: A, host: h, profile: missing}\n")
    assert client.post("/debloat", data={"profile": "p", **picks()}).status_code == 409
    assert client.get("/debloat").status_code == 200  # the config-invalid banner page


def test_debloat_save_on_child_writes_delta(make_client) -> None:
    client = with_kid(make_client)
    parent = saved(client, "shield")
    r = client.post("/debloat", data={"profile": "kid", **picks(f"{KATNISS}|uninstall", f"{PKG_A}|disable")})
    assert r.status_code == 303
    kid = saved(client, "kid")
    assert kid["extends"] == "shield"
    assert kid["disable"]["remove"] == [KATNISS] and kid["disable"]["add"] == [PKG_A]
    assert kid["uninstall"]["add"] == [KATNISS] and not kid["uninstall"].get("remove")
    assert saved(client, "shield") == parent  # the parent is untouched
    resolved = resolve_profile(state(client).config, "kid")
    assert KATNISS in resolved.uninstall and KATNISS not in resolved.disable and PKG_A in resolved.disable


def test_debloat_keep_on_child_reverts(make_client) -> None:
    client = with_kid(make_client, disable={"add": [PKG_A]})
    client.post("/debloat", data={"profile": "kid", **picks(f"{KATNISS}|uninstall")})
    r = client.post("/debloat", data={"profile": "kid", **picks(f"{KATNISS}|disable", f"{PKG_A}|keep")})
    assert r.status_code == 303
    kid = saved(client, "kid")
    assert "disable" not in kid and "uninstall" not in kid  # empty deltas are not written
    # keep for an inherited package removes it from the child
    client.post("/debloat", data={"profile": "kid", **picks(f"{KATNISS}|keep")})
    assert saved(client, "kid")["disable"]["remove"] == [KATNISS]


def test_debloat_base_saves_plain_lists_as_v1(make_client) -> None:
    client = make_client()
    before = saved(client, "shield")
    r = client.post("/debloat", data={"profile": "shield", **picks(f"{PKG_A}|disable", f"{KATNISS}|uninstall")})
    assert r.status_code == 303
    after = saved(client, "shield")
    assert "extends" not in after
    assert after["disable"] == [p for p in before["disable"] if p != KATNISS] + [PKG_A]
    assert after["uninstall"] == before["uninstall"] + [KATNISS]


def test_debloat_child_page_shows_markers(make_client) -> None:
    client = with_kid(make_client, disable={"add": [PKG_A], "remove": [KATNISS]})
    r = client.get("/profiles/kid/debloat")
    assert r.status_code == 200
    for m in ("inherited", "added", "removed"):
        assert f'class="marker {m}"' in r.text
    assert KATNISS in r.text and 'href="/profiles/shield"' in r.text
    assert 'class="marker' not in client.get("/profiles/shield/debloat").text


def test_debloat_child_protects_inherited_keyboard(make_client) -> None:
    client = with_kid(make_client)
    kb = state(client).config.apps["leankey"].package
    r = client.post("/debloat", data={"profile": "kid", **picks(f"{kb}|disable")})
    assert r.status_code == 400 and kb in r.text
    config = state(client).config
    assert protection.profile_roles(config, "kid")[kb] == "keyboard"
    assert protection.protection_reason(config, "kid", kb, frozenset()) == "keyboard of profile kid"


# -- settings -----------------------------------------------------------------


def test_settings_page_shows_snapshot_values(make_client) -> None:
    client = make_client()
    d = dev(client)
    add_snapshot(client, d.name, settings={"global/window_animation_scale": "1.0"})
    r = client.get(f"/profiles/{d.profile}/settings")
    assert r.status_code == 200
    assert "window_animation_scale" in r.text and "1.0" in r.text and d.name in r.text


def test_settings_page_shows_notes_and_available_keys(make_client) -> None:
    client = make_client()
    d = dev(client)
    write_backup(
        client,
        d.name,
        text="# model fw\n## settings list global\nwindow_animation_scale=0.5\nnvidia_vendor_thing=7\n",
    )
    r = client.get(f"/profiles/{d.profile}/settings")
    assert r.status_code == 200
    # AOSP description on a profile row and in the list, with the value from the newest backup
    assert "Setting for default DNS in case nobody suggests one" in r.text
    assert "Scaling factor for normal window animations" in r.text
    assert "Values: integer &gt;= 0." in r.text  # screen_off_timeout
    assert "built-in method" not in r.text
    assert 'href="?ns=global&amp;key=window_animation_scale&amp;value=0.5#add"' in r.text
    # a key only the device has is listed and marked undocumented
    row = re.search(r'<tr data-search="global nvidia_vendor_thing ">.*?</tr>', r.text, re.DOTALL)
    assert row and "Undocumented: only on the device." in row[0] and ">7<" in row[0]
    assert '<option value="nvidia_vendor_thing">' in r.text


def test_settings_use_prefills_add_form(make_client) -> None:
    client = make_client()
    d = dev(client)
    r = client.get(f"/profiles/{d.profile}/settings?ns=secure&key=screensaver_enabled&value=0")
    form = r.text[r.text.index('id="add"') :]
    assert "<option selected>secure</option>" in form
    assert 'value="screensaver_enabled"' in form and 'name="value" value="0"' in form
    # an unknown namespace leaves the form empty
    r = client.get(f"/profiles/{d.profile}/settings?ns=bogus&key=x")
    assert 'value="x"' not in r.text[r.text.index('id="add"') :]


def test_settings_add_edit_remove(make_client) -> None:
    client = make_client()
    d = dev(client)
    r = client.post(
        "/settings", data={"profile": d.profile, "action": "add", "ns": "secure", "key": "foo_bar", "value": "1"}
    )
    assert r.status_code == 303
    assert any((s.ns, s.key, s.value) == ("secure", "foo_bar", "1") for s in profile_of(client).settings)
    r = client.post(
        "/settings",
        data={
            "profile": d.profile,
            "action": "edit",
            "orig": "secure/foo_bar",
            "ns": "secure",
            "key": "foo_bar",
            "value": "2",
        },
    )
    assert r.status_code == 303
    assert [s.value for s in profile_of(client).settings if s.key == "foo_bar"] == ["2"]
    r = client.post("/settings", data={"profile": d.profile, "action": "remove", "orig": "secure/foo_bar"})
    assert r.status_code == 303
    assert not [s for s in profile_of(client).settings if s.key == "foo_bar"]


def test_settings_validation(make_client) -> None:
    client = make_client()
    d = dev(client)
    base = {"profile": d.profile, "action": "add", "value": "1"}
    assert client.post("/settings", data={**base, "ns": "bogus", "key": "k"}).status_code == 400
    assert client.post("/settings", data={**base, "ns": "global", "key": "a b; rm"}).status_code == 400
    r = client.post("/settings", data={**base, "ns": "global", "key": "window_animation_scale"})
    assert r.status_code == 400 and "already" in r.text
    assert client.post("/settings", data={**base, "profile": "nope", "ns": "global", "key": "k"}).status_code == 404
    assert (
        client.post("/settings", data={"profile": d.profile, "action": "remove", "orig": "global/zzz"}).status_code
        == 404
    )


def test_settings_edit_on_child_writes_set(make_client) -> None:
    client = with_kid(make_client)
    base = {"profile": "kid", "action": "edit", "orig": DNS, "ns": "global"}
    r = client.post("/settings", data={**base, "key": "default_dns_server", "value": "1.1.1.1"})
    assert r.status_code == 303
    kid = saved(client, "kid")
    assert kid["settings"]["set"] == [{"ns": "global", "key": "default_dns_server", "value": "1.1.1.1"}]
    assert not kid["settings"].get("remove")
    assert saved(client, "shield")["settings"][0]["value"] == "198.51.100.6"
    # an edit that renames an inherited setting removes the parent key and sets the new one
    r = client.post("/settings", data={**base, "key": "other_key", "value": "2"})
    assert r.status_code == 303
    kid = saved(client, "kid")
    assert kid["settings"]["set"] == [{"ns": "global", "key": "other_key", "value": "2"}]
    assert kid["settings"]["remove"] == [{"ns": "global", "key": "default_dns_server"}]


def test_settings_remove_on_child_writes_remove(make_client) -> None:
    client = with_kid(make_client)
    parent = saved(client, "shield")
    r = client.post("/settings", data={"profile": "kid", "action": "remove", "orig": DNS})
    assert r.status_code == 303
    kid = saved(client, "kid")
    assert kid["settings"]["remove"] == [{"ns": "global", "key": "default_dns_server"}]
    assert not kid["settings"].get("set")
    assert saved(client, "shield") == parent


def test_settings_revert_on_child(make_client) -> None:
    over = {"ns": "global", "key": "default_dns_server", "value": "1.1.1.1"}
    client = with_kid(make_client, settings={"set": [over]})
    page = client.get("/profiles/kid/settings")
    assert page.status_code == 200
    assert 'class="marker overridden"' in page.text and "parent: 198.51.100.6" in page.text
    assert "Revert to parent" in page.text
    r = client.post("/settings", data={"profile": "kid", "action": "revert", "orig": DNS})
    assert r.status_code == 303
    assert "settings" not in saved(client, "kid")  # an empty delta is not written
    # a removed row is shown struck through with a revert button, and reverting brings it back
    client.post("/settings", data={"profile": "kid", "action": "remove", "orig": DNS})
    page = client.get("/profiles/kid/settings")
    assert 'class="marker removed"' in page.text and "Revert to parent" in page.text and "<del>" in page.text
    assert client.post("/settings", data={"profile": "kid", "action": "revert", "orig": DNS}).status_code == 303
    cfg = state(client).config
    assert resolve_profile(cfg, "kid").settings == cfg.profiles["shield"].settings
    assert (
        client.post("/settings", data={"profile": "kid", "action": "revert", "orig": "global/zzz"}).status_code == 404
    )


def test_settings_revert_on_base_400(make_client) -> None:
    client = make_client()
    text = state(client).settings.config_path.read_text()
    r = client.post("/settings", data={"profile": "shield", "action": "revert", "orig": DNS})
    assert r.status_code == 400
    assert state(client).settings.config_path.read_text() == text
    assert "Revert to parent" not in client.get("/profiles/shield/settings").text


def test_settings_base_saves_plain_list_as_v1(make_client) -> None:
    client = make_client()
    before = saved(client, "shield")["settings"]
    add = {"profile": "shield", "action": "add", "ns": "secure", "key": "foo", "value": "1"}
    assert client.post("/settings", data=add).status_code == 303
    edit = {"profile": "shield", "action": "edit", "orig": DNS, "ns": "global", "key": "dns2", "value": "9.9.9.9"}
    assert client.post("/settings", data=edit).status_code == 303
    rows = saved(client, "shield")["settings"]
    # plain list; a renamed row keeps its position as in v1
    assert rows == [
        {"ns": "global", "key": "dns2", "value": "9.9.9.9"},
        *before[1:],
        {"ns": "secure", "key": "foo", "value": "1"},
    ]
    assert 'class="marker' not in client.get("/profiles/shield/settings").text


# -- backups ------------------------------------------------------------------


def test_backups_list_and_download(make_client) -> None:
    client = make_client()
    d = dev(client)
    write_backup(client, d.name)
    page = client.get(f"/backups?device={d.name}")
    assert page.status_code == 200 and BACKUP in page.text
    r = client.get(f"/backups/{d.name}/{BACKUP}")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "attachment" in r.headers["content-disposition"]
    assert r.text.startswith("# model fw")


@pytest.mark.parametrize(
    "path",
    ["..%2F..%2Fconfig.yaml", "%2e%2e%2f%2e%2e%2fconfig.yaml", "20260101-120000.txt%00", "x.txt", "config.yaml"],
)
def test_backup_download_rejects_bad_names(make_client, path) -> None:
    client = make_client()
    d = dev(client)
    write_backup(client, d.name)
    assert client.get(f"/backups/{d.name}/{path}").status_code == 404


def test_backup_download_rejects_traversal_device_and_symlinks(make_client, tmp_path) -> None:
    client = make_client()
    d = dev(client)
    assert client.get(f"/backups/..%2F/{BACKUP}").status_code == 404
    assert client.get(f"/backups/nodev/{BACKUP}").status_code == 404
    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    folder = state(client).settings.backups_dir / d.name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / BACKUP).symlink_to(secret)
    assert client.get(f"/backups/{d.name}/{BACKUP}").status_code == 404


def test_restore_from_backup_starts_plan_run(make_client) -> None:
    client = make_client()
    d = dev(client)
    path = write_backup(client, d.name)
    r = client.post(f"/devices/{d.name}/restore", data={"source": "backup", "backup": BACKUP})
    assert r.status_code == 303
    run_id = int(r.headers["location"].rsplit("/", 1)[1])
    with state(client).sessions() as s:
        run = s.get(Run, run_id)
        assert (run.kind, run.device, run.trigger) == ("plan", d.name, "manual")
    spec = state(client).manager.restore_spec(run_id)
    assert spec.source == "backup" and Path(spec.backup_path) == path and spec.include_ota is False
    wait_finished(client, run_id)
    page = client.get(f"/runs/{run_id}")
    assert "Apply this restore" in page.text
    assert f'action="/devices/{d.name}/restore"' in page.text
    assert f'value="{BACKUP}"' in page.text and 'name="apply"' in page.text


def test_restore_apply_starts_restore_run_and_ota_flag(make_client) -> None:
    client = make_client()
    d = dev(client)
    write_backup(client, d.name)
    r = client.post(
        f"/devices/{d.name}/restore", data={"source": "backup", "backup": BACKUP, "include_ota": "1", "apply": "1"}
    )
    run_id = int(r.headers["location"].rsplit("/", 1)[1])
    with state(client).sessions() as s:
        assert s.get(Run, run_id).kind == "restore"
    assert state(client).manager.restore_spec(run_id).include_ota is True
    wait_finished(client, run_id)
    assert "Apply this restore" not in client.get(f"/runs/{run_id}").text


def test_restore_from_profile_and_shortcut(make_client) -> None:
    client = make_client()
    d = dev(client)
    write_backup(client, d.name)
    r = client.post(f"/devices/{d.name}/restore?source=profile")
    assert r.status_code == 303
    run_id = int(r.headers["location"].rsplit("/", 1)[1])
    spec = state(client).manager.restore_spec(run_id)
    assert spec.source == "profile" and spec.backup_path is None
    wait_finished(client, run_id)
    write_backup(client, d.name)
    r = client.post(f"/backups/{d.name}/{BACKUP}/restore")
    assert r.status_code == 303
    run_id = int(r.headers["location"].rsplit("/", 1)[1])
    assert state(client).manager.restore_spec(run_id).source == "backup"
    wait_finished(client, run_id)


def test_restore_validation(make_client) -> None:
    client = make_client()
    d = dev(client)
    write_backup(client, d.name)
    assert client.post(f"/devices/{d.name}/restore", data={"source": "backup", "backup": "../x.txt"}).status_code == 404
    assert (
        client.post(
            f"/devices/{d.name}/restore", data={"source": "backup", "backup": "20990101-000000.txt"}
        ).status_code
        == 404
    )
    assert client.post(f"/devices/{d.name}/restore", data={"source": "backup"}).status_code == 404
    assert client.post(f"/devices/{d.name}/restore", data={"source": "weird"}).status_code == 400
    assert client.post("/devices/nope/restore", data={"source": "profile"}).status_code == 404
    assert client.post(f"/backups/{d.name}/{BACKUP}x/restore").status_code == 404


def test_backups_page_hides_profile_restore_until_a_backup_exists(make_client) -> None:
    client = make_client()
    d = dev(client)
    page = client.get(f"/backups?device={d.name}").text
    assert "Plan restore to profile defaults" not in page
    assert "needs a backup" in page

    write_backup(client, d.name)
    page = client.get(f"/backups?device={d.name}").text
    assert "Plan restore to profile defaults" in page
    assert "needs a backup" not in page


def test_backups_page_keeps_profile_restore_for_a_settingless_profile(make_client) -> None:
    # nothing to delete, so a profile restore with no backup is harmless: packages only
    client = make_client("devices:\n  - {name: A, host: h, profile: p}\nprofiles:\n  p: {disable: [com.x]}\n")
    page = client.get("/backups?device=A").text
    assert "Plan restore to profile defaults" in page


def test_restore_to_profile_without_backup_flashes(make_client) -> None:
    client = make_client()
    d = dev(client)
    r = client.post(f"/devices/{d.name}/restore", data={"source": "profile"})
    assert r.status_code == 303 and r.headers["location"] == f"/devices/{d.name}"
    page = client.get(r.headers["location"]).text
    assert f"no backup of {d.name}" in page
    with state(client).sessions() as s:
        assert s.scalars(select(Run)).all() == []


def test_restore_busy_flashes(make_client) -> None:
    client = make_client()
    d = dev(client)
    write_backup(client, d.name)
    lock = state(client).manager._lock(d.name)
    lock.acquire()
    try:
        r = client.post(f"/devices/{d.name}/restore", data={"source": "profile"})
        assert r.status_code == 303 and r.headers["location"] == f"/devices/{d.name}"
        assert f"a run is already active on {d.name}" in client.get(r.headers["location"]).text
    finally:
        lock.release()


def test_restore_409_on_invalid_config(make_client) -> None:
    client = make_client("devices:\n  - {name: A, host: h, profile: missing}\n")
    assert client.post("/devices/A/restore", data={"source": "profile"}).status_code == 409


# -- logs ---------------------------------------------------------------------


def add_logs(client, rows):
    with state(client).sessions() as s:
        for ts, level, device, msg in rows:
            s.add(LogRow(ts=ts, level=level, device=device, run_id=1, message=msg))
        s.commit()


def test_logs_newest_first_and_filters(make_client) -> None:
    client = make_client()
    t = datetime(2026, 1, 1, tzinfo=UTC)
    add_logs(
        client,
        [
            (t, "info", "Lounge", "first-msg"),
            (t + timedelta(seconds=1), "error", "Lounge", "second-msg"),
            (t + timedelta(seconds=2), "info", "Other", "third-msg"),
        ],
    )
    text = client.get("/activity/logs").text
    assert text.index("third-msg") < text.index("second-msg") < text.index("first-msg")
    text = client.get("/activity/logs?level=error").text
    assert "second-msg" in text and "first-msg" not in text
    text = client.get("/activity/logs?device=Other").text
    assert "third-msg" in text and "second-msg" not in text
    assert client.get("/activity/logs?level=bogus").status_code == 400


def test_logs_paginated_200(make_client) -> None:
    client = make_client()
    t = datetime(2026, 1, 1, tzinfo=UTC)
    add_logs(client, [(t + timedelta(seconds=i), "info", "Lounge", f"msg-{i:04d}") for i in range(250)])
    p1 = client.get("/activity/logs").text
    assert p1.count("msg-") == 200 and "msg-0249" in p1 and "msg-0050" in p1 and "msg-0049" not in p1
    assert "page=2" in p1
    p2 = client.get("/activity/logs?page=2").text
    assert p2.count("msg-") == 50 and "msg-0049" in p2 and "msg-0000" in p2
    assert "page=3" not in p2
    assert client.get("/activity/logs?page=0").status_code == 422


def test_logs_escape_messages(make_client) -> None:
    client = make_client()
    add_logs(client, [(datetime.now(UTC), "info", "Lounge", "<script>alert(1)</script>")])
    assert "<script>alert(1)</script>" not in client.get("/activity/logs").text


def test_run_events_are_written_to_log_rows(make_client) -> None:
    client = make_client()
    d = dev(client)
    r = client.post(f"/devices/{d.name}/run?kind=plan")
    run_id = int(r.headers["location"].rsplit("/", 1)[1])
    wait_finished(client, run_id)
    manager = state(client).manager
    end = time.monotonic() + 5
    while time.monotonic() < end:
        with state(client).sessions() as s:
            rows = list(s.scalars(select(LogRow).where(LogRow.run_id == run_id)))
        if rows and any(row.message.startswith("run ") for row in rows):
            break
        time.sleep(0.02)
    assert rows and all(row.device == d.name for row in rows)
    assert {row.level for row in rows} <= {"info", "warn", "error"}
    assert manager is state(client).manager


def test_log_write_failure_never_breaks_a_run(make_client, caplog) -> None:
    client = make_client()
    manager = state(client).manager
    manager._buses[5] = _Bus()

    def boom():
        raise RuntimeError("db gone")

    manager.session_factory = boom
    with caplog.at_level(logging.ERROR):
        manager._emit(5, Event(datetime.now(UTC), "Lounge", "info", "hello"))
    assert manager._buses[5].history[0].message == "hello"
    assert any("log" in rec.getMessage().lower() for rec in caplog.records)


# -- config -------------------------------------------------------------------


def config_text(client):
    return state(client).settings.config_path.read_bytes()


def test_config_page_shows_schedule_and_next_run(make_client) -> None:
    client = make_client()
    r = client.get("/system")
    assert r.status_code == 200
    assert "0 4 * * 0" in r.text
    assert "next run" in r.text.lower()
    assert "https://ntfy.example.com/shield" in r.text
    assert "com.nvidia.shield.nas" in r.text


def test_schedule_save_updates_next_run(make_client) -> None:
    client = make_client()
    st = state(client)
    before = st.scheduler.next_run()
    r = client.post("/config/schedule", data={"schedule": "30 5 * * *"})
    assert r.status_code == 303
    assert st.config.schedule == "30 5 * * *"
    after = st.scheduler.next_run()
    assert after != before and (after.hour, after.minute) == (5, 30)
    page = client.get("/system").text
    # the same format as the sidebar footer, with the zone
    assert after.strftime("%a, %-d %b · %H:%M %Z") in page
    zone = str(getattr(st.scheduler.tz, "key", st.scheduler.tz))
    assert f'times in <abbr title="{zone}">{after.strftime("%Z")}</abbr>' in page
    client.post("/config/schedule", data={"schedule": ""})
    assert st.config.schedule is None and st.scheduler.next_run() is None
    assert "off" in client.get("/system").text


def test_schedule_invalid_is_400_and_unchanged(make_client) -> None:
    client = make_client()
    before = config_text(client)
    r = client.post("/config/schedule", data={"schedule": "nonsense"})
    assert r.status_code == 400 and "cron" in r.text
    assert config_text(client) == before


def test_ntfy_save_and_token_never_shown(make_client, monkeypatch) -> None:
    monkeypatch.setenv("NTFY_TOPSECRET", "tok-value-123")
    client = make_client()
    r = client.post("/config/ntfy", data={"url": "https://ntfy.example/topic", "token_env": "NTFY_TOPSECRET"})
    assert r.status_code == 303
    assert str(state(client).config.ntfy.url) == "https://ntfy.example/topic"
    assert state(client).config.ntfy.token_env == "NTFY_TOPSECRET"
    page = client.get("/system").text
    assert "NTFY_TOPSECRET" in page and "tok-value-123" not in page
    assert "tok-value-123" not in config_text(client).decode()
    assert client.post("/config/ntfy", data={"url": "not a url", "token_env": "X"}).status_code == 400
    assert client.post("/config/ntfy", data={"url": "https://a.b/c", "token_env": "bad name"}).status_code == 400
    assert client.post("/config/ntfy", data={"url": "https://a.b/c", "token_env": "GITHUB_TOKEN"}).status_code == 400
    client.post("/config/ntfy", data={"url": "", "token_env": "X"})
    assert state(client).config.ntfy is None


class StubNotifier:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []
        self.closed = False

    def send(self, title, message, priority):
        self.sent.append((title, message, priority))
        return self.ok

    def close(self):
        self.closed = True


def test_ntfy_test_sends_low_priority(make_client) -> None:
    client = make_client()
    stub = StubNotifier()
    state(client).manager.notifier_factory = lambda c: stub
    r = client.post("/config/ntfy/test")
    assert r.status_code == 303
    assert stub.sent and stub.sent[0][2] == "low"
    assert stub.closed  # the per-call HTTP client must not be left open
    assert "sent" in client.get("/system").text
    bad = StubNotifier(ok=False)
    state(client).manager.notifier_factory = lambda c: bad
    client.post("/config/ntfy/test")
    assert "failed" in client.get("/system").text


def test_ntfy_test_without_ntfy(make_client) -> None:
    client = make_client()
    state(client).manager.notifier_factory = lambda c: None
    client.post("/config/ntfy/test")
    assert "not configured" in client.get("/system").text


def test_protected_save(make_client) -> None:
    client = make_client()
    r = client.post(
        "/config/protected", data={"protected": "com.example.one\r\n\r\ncom.example.two.*\n com.example.one "}
    )
    assert r.status_code == 303
    assert state(client).config.protected == ["com.example.one", "com.example.two.*"]
    before = config_text(client)
    r = client.post("/config/protected", data={"protected": "not a package"})
    assert r.status_code == 400 and "not a package" in r.text
    assert config_text(client) == before


def test_export_is_byte_for_byte(make_client) -> None:
    client = make_client()
    r = client.get("/config/export")
    assert r.status_code == 200
    assert r.headers["content-disposition"] == "attachment; filename=config.yaml"
    assert r.content == config_text(client)


def test_import_invalid_keeps_config_and_lists_errors(make_client) -> None:
    client = make_client()
    before = config_text(client)
    bad = b"devices:\n  - {name: A, host: h, profile: missing}\n"
    r = client.post("/config/import", files={"file": ("config.yaml", bad, "application/x-yaml")})
    assert r.status_code == 400 and "unknown profile" in r.text
    assert config_text(client) == before
    r = client.post("/config/import", files={"file": ("config.yaml", b"\xff\xfe", "application/x-yaml")})
    assert r.status_code == 400
    assert config_text(client) == before


def test_import_valid_saves_and_reloads_scheduler(make_client) -> None:
    client = make_client()
    new = b"schedule: '15 6 * * *'\nprofiles:\n  p: {}\ndevices:\n  - {name: Solo, host: h, profile: p}\n"
    r = client.post("/config/import", files={"file": ("c.yaml", new, "application/x-yaml")})
    assert r.status_code == 303
    st = state(client)
    assert [d.name for d in st.config.devices] == ["Solo"]
    assert "Solo" in st.settings.config_path.read_text()
    assert (st.scheduler.next_run().hour, st.scheduler.next_run().minute) == (6, 15)
    assert st.settings.config_path.with_name("config.yaml.bak").exists()


def test_import_size_limit(make_client) -> None:
    client = make_client()
    before = config_text(client)
    big = b"#" * (1024 * 1024 + 1)
    r = client.post("/config/import", files={"file": ("c.yaml", big, "application/x-yaml")})
    assert r.status_code == 413
    assert config_text(client) == before


def test_config_mutations_409_when_invalid(make_client) -> None:
    client = make_client("devices:\n  - {name: A, host: h, profile: missing}\n")
    assert client.get("/system").status_code == 200
    assert client.get("/config/export").status_code == 200
    for path, data in (
        ("/config/schedule", {"schedule": ""}),
        ("/config/ntfy", {"url": "", "token_env": "X"}),
        ("/config/ntfy/test", {}),
        ("/config/protected", {"protected": ""}),
        ("/config/settings", {}),
        ("/settings", {"profile": "p", "action": "add", "ns": "global", "key": "k", "value": "v"}),
    ):
        assert client.post(path, data=data).status_code == 409, path


def test_import_fixes_invalid_config(make_client) -> None:
    client = make_client("devices:\n  - {name: A, host: h, profile: missing}\n")
    st = state(client)
    assert st.config is None and not st.scheduler.running
    new = b"schedule: '15 6 * * *'\nprofiles:\n  p: {}\ndevices:\n  - {name: Solo, host: h, profile: p}\n"
    r = client.post("/config/import", files={"file": ("c.yaml", new, "application/x-yaml")})
    assert r.status_code == 303
    assert st.config is not None and st.config_error == [] and st.scheduler.running
    assert st.scheduler.next_run() is not None
    page = client.get("/devices").text
    assert "config.yaml is invalid" not in page and "Solo" in page


def test_include_ota_zero_is_off(make_client) -> None:
    client = make_client()
    d = dev(client)
    write_backup(client, d.name)
    for val, expected in (("0", False), ("false", False), ("1", True)):
        r = client.post(f"/devices/{d.name}/restore", data={"source": "profile", "include_ota": val})
        run_id = int(r.headers["location"].rsplit("/", 1)[1])
        assert state(client).manager.restore_spec(run_id).include_ota is expected
        wait_finished(client, run_id)
        end = time.monotonic() + 5
        while state(client).manager.active() and time.monotonic() < end:
            time.sleep(0.02)


def test_debloat_budget_bounds_a_slow_connect(make_client, monkeypatch) -> None:
    monkeypatch.setattr(routes_debloat, "LIVE_BUDGET", 0.2)
    monkeypatch.setattr(routes_debloat, "LIVE_INTERVAL", 0.01)
    client = make_client()
    d = dev(client)
    add_snapshot(client, d.name, known=[PKG_A], installed=[PKG_A])
    adb = state(client).manager.adb
    seen = []

    def slow_connect(ser, timeout=None):
        seen.append(timeout)
        time.sleep(0.25)  # a hung adb: longer than the whole budget

    adb.connect = slow_connect
    start = time.monotonic()
    r = client.get(f"/profiles/{d.profile}/debloat?device={d.name}")
    assert time.monotonic() - start < 1
    assert seen and seen[0] is not None and seen[0] <= 0.2
    assert "device not reachable, showing snapshot from" in r.text and PKG_A in r.text
    adb2 = state(client).manager.adb
    assert not [c for c in adb2.calls if c[0] == "shell"]


def test_debloat_locks_profile_launcher_and_keyboard(make_client) -> None:
    client = make_client()
    d = dev(client)
    prof = profile_of(client)
    cfg = state(client).config
    lau = cfg.apps[prof.launcher.app].package
    kb = cfg.apps[prof.keyboard].package
    fake_device(client, [PKG_A, lau, kb], [PKG_A, lau, kb], [])
    r = client.get(f"/profiles/{d.profile}/debloat?device={d.name}")
    assert r.status_code == 200
    assert f'title="launcher of profile {d.profile}"' in r.text
    assert f'title="keyboard of profile {d.profile}"' in r.text
    for pkg in (lau, kb):
        assert client.post("/debloat", data={"profile": d.profile, **picks(f"{pkg}|disable")}).status_code == 400


def test_save_drift_schedule(make_client) -> None:
    client = make_client()
    st = state(client)
    r = client.post("/config/drift", data={"drift_schedule": "15 */6 * * *", "notify_updates": "on"})
    assert r.status_code == 303
    assert st.config.drift_schedule == "15 */6 * * *" and st.config.notify_updates is True
    nxt = st.scheduler.next_check()
    assert nxt is not None and nxt.minute == 15
    assert "next check" in client.get("/system").text.lower()
    client.post("/config/drift", data={"drift_schedule": ""})
    assert st.config.drift_schedule is None and st.config.notify_updates is False
    assert st.scheduler.next_check() is None


def test_invalid_drift_schedule_400(make_client) -> None:
    client = make_client()
    before = config_text(client)
    r = client.post("/config/drift", data={"drift_schedule": "nonsense"})
    assert r.status_code == 400 and "drift_schedule" in r.text
    assert config_text(client) == before


def test_debloat_base_edit_the_child_agrees_with(make_client) -> None:
    client = with_kid(make_client, disable={"add": [PKG_A], "remove": [KATNISS]})
    r = client.post("/debloat", data={"profile": "shield", **picks(f"{PKG_A}|disable", f"{KATNISS}|keep")})
    assert r.status_code == 303
    assert "disable" not in saved(client, "kid")
    assert PKG_A in saved(client, "shield")["disable"] and KATNISS not in saved(client, "shield")["disable"]


def test_settings_base_edit_the_child_agrees_with(make_client) -> None:
    over = {"ns": "secure", "key": "foo", "value": "1"}
    client = with_kid(make_client, settings={"set": [over], "remove": [{"ns": "global", "key": "default_dns_server"}]})
    r = client.post("/settings", data={"profile": "shield", "action": "remove", "orig": DNS})
    assert r.status_code == 303
    assert saved(client, "kid")["settings"] == {"set": [over], "remove": []}
    assert client.post("/settings", data={"profile": "shield", "action": "add", **over}).status_code == 303
    assert "settings" not in saved(client, "kid")
    assert over in saved(client, "shield")["settings"]


def test_settings_base_rename_the_child_agrees_with(make_client) -> None:
    client = with_kid(make_client, settings={"remove": [{"ns": "global", "key": "default_dns_server"}]})
    edit = {"profile": "shield", "action": "edit", "orig": DNS, "ns": "global", "key": "dns2", "value": "9.9.9.9"}
    assert client.post("/settings", data=edit).status_code == 303
    assert "settings" not in saved(client, "kid")
    assert saved(client, "shield")["settings"][0] == {"ns": "global", "key": "dns2", "value": "9.9.9.9"}


# -- debloat redesign ------------------------------------------------------------

TVREC = "com.google.android.tvrecommendations"  # in the example's disable list, with a note
CAST = "com.google.android.apps.mediashell"  # protected in the example config


def form_values(page: str) -> dict[str, str]:
    """Every value form#debloat would submit: checked radios and hidden `r:` inputs."""
    form = page.split('<form id="debloat"')[1].split("</form>")[0]
    out = {}
    for tag in re.findall(r"<input\b[^>]*>", form):
        name = re.search(r'name="([^"]+)"', tag)
        value = re.search(r'value="([^"]*)"', tag)
        if not name or not value:
            continue
        if 'type="radio"' in tag and " checked" not in tag:
            continue
        out[name.group(1)] = value.group(1)
    return out


def live_example(client):
    d = dev(client)
    fake_device(client, [PKG_A, TVREC, CAST], [PKG_A, TVREC, CAST], [TVREC])
    return client.get(f"/profiles/{d.profile}/debloat?device={d.name}").text


def test_debloat_rows_have_notes_and_segmented_control(make_client) -> None:
    t = live_example(make_client())
    assert "Sponsored/recommended rows" in t
    assert re.search(rf'<fieldset class="seg"[^>]*>\s*<legend>{re.escape(TVREC)}</legend>', t)
    assert ">Remove</label>" in t and 'value="uninstall"' in t


def test_debloat_filter_chips(make_client) -> None:
    t = live_example(make_client())
    for f in ("all", "disabled", "removed", "kept", "protected"):
        assert f'data-filter="{f}"' in t
    assert 'id="pkg-search"' in t and 'id="unsaved"' in t


def test_protected_row_posts_keep_hidden(make_client) -> None:
    t = live_example(make_client())
    assert f'<input type="hidden" name="r:{CAST}" value="keep">' in t
    assert 'data-group="protected"' in t


def test_save_with_all_rows_unchanged_keeps_config(make_client) -> None:
    client = make_client()
    page = live_example(client)
    data = form_values(page)
    assert data[f"r:{TVREC}"] == "disable" and data["profile"] == dev(client).profile
    before = profile_of(client)
    r = client.post("/debloat", data=data)
    assert r.status_code == 303
    after = profile_of(client)
    assert (after.disable, after.uninstall) == (before.disable, before.uninstall)


def test_on_devices_summary(make_client) -> None:
    client = make_client()
    for d in state(client).config.devices:
        add_snapshot(client, d.name, known=[TVREC, PKG_A], installed=[TVREC, PKG_A], disabled=[TVREC])
    add_snapshot(client, "Study", known=[TVREC, PKG_A], installed=[TVREC], disabled=[TVREC])
    fake_device(client, [TVREC, PKG_A], [TVREC, PKG_A], [TVREC])
    t = client.get("/profiles/shield/debloat?device=Lounge").text
    assert "Disabled on 2 of 2" in t
    assert "Removed on Study" in t


def test_protected_row_with_non_keep_choice_posts_nothing(make_client) -> None:
    client = make_client()
    d = dev(client)
    # the device's current keyboard is a package the profile disables: protected at runtime
    fake_device(client, [KATNISS, PKG_A], [KATNISS, PKG_A], [], ime=f"{KATNISS}/.Ime")
    page = client.get(f"/profiles/{d.profile}/debloat?device={d.name}").text
    assert f'name="r:{KATNISS}"' not in page
    client.post("/debloat", data=form_values(page))
    assert KATNISS in profile_of(client).disable


def test_debloat_defaults_to_a_device_that_was_read(make_client) -> None:
    client = make_client()
    with client.app.state.sword.sessions() as s:
        s.add(Snapshot(device="Study", taken_at=datetime.now(UTC), packages={}))
        s.commit()
    t = client.get("/profiles/shield/debloat").text
    assert "read from Study" in t
    assert "<caption>" not in t  # a stacked table squeezes a caption on phones


def test_protected_help_text_is_one_label_row(make_client) -> None:
    t = make_client().get("/system").text
    assert '<label><span>One package per line (a trailing <code class="nowrap">.*</code> matches a prefix)</span>' in t


def test_system_page_saves_every_section_with_one_button(make_client) -> None:
    client = make_client()
    page = client.get("/system").text
    assert page.count('form="system-settings"') == 6
    assert 'action="/config/settings"' in page and "Save changes" in page
    assert "Save schedule" not in page and "Save protected list" not in page
    data = {
        "schedule": "0 4 * * 0",
        "drift_schedule": "0 */6 * * *",
        "notify_updates": "1",
        "url": "https://ntfy.example/topic",
        "token_env": "NTFY_TOKEN",
        "protected": "com.example.one\ncom.example.one",
    }
    r = client.post("/config/settings", data=data)
    assert r.status_code == 303
    c = state(client).config
    assert (c.schedule, c.drift_schedule, c.notify_updates) == ("0 4 * * 0", "0 */6 * * *", True)
    assert c.ntfy is not None and str(c.ntfy.url) == "https://ntfy.example/topic"
    assert c.protected == ["com.example.one"]


def test_system_single_save_is_all_or_nothing(make_client) -> None:
    client = make_client()
    before = config_text(client)
    r = client.post("/config/settings", data={"schedule": "0 4 * * 0", "protected": "not a package"})
    assert r.status_code == 400 and "not a package" in r.text
    assert 'value="0 4 * * 0"' in r.text  # the typed values survive the rejected save
    assert config_text(client) == before
    r = client.post("/config/settings", data={"url": "https://ntfy.example/t", "token_env": "1BAD"})
    assert r.status_code == 400 and "not a valid environment variable name" in r.text
    assert config_text(client) == before


def test_system_single_save_turns_sections_off(make_client) -> None:
    client = make_client()
    client.post("/config/settings", data={"schedule": "0 4 * * 0", "notify_updates": "1"})
    r = client.post("/config/settings", data={})
    assert r.status_code == 303
    c = state(client).config
    assert c.schedule is None and c.drift_schedule is None and not c.notify_updates and c.ntfy is None
