"""Desired-state config: models, validation, load/save of config.yaml."""

import os
import re
import shutil
import tempfile
from collections.abc import Set as AbstractSet
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Discriminator, Field, HttpUrl, Tag, ValidationError, field_validator

from sword.cronexpr import cron_trigger

PROTECTED_FLOOR: tuple[str, ...] = (
    "android",
    "com.android.systemui",
    "com.android.settings",
    "com.android.providers.*",
    "com.android.vending",
    "com.google.android.gms",
    "com.android.shell",
    "com.google.android.tvsetup",
    "com.android.inputmethod.*",
    "com.nvidia.shield.remote.server",
    "com.android.tv.settings",
    "com.google.android.apps.tv.launcherx.cec",
)


# Values that end up in device shell commands: only plain Android names are allowed.
PACKAGE_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)+$")
PROTECTED_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)+(\.\*)?$")
IDENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
ACTIVITY_RE = re.compile(r"^[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+$")
# a permission name: `android.permission.X` or an app's own `org.example.app.X`
PERMISSION_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)+$")
KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
# GitHub owner/repo: goes into the API path, so no `..`, `?` or extra segments
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# a device host goes into `adb connect host:port` as an argument: a host name or IPv4 address, never `-...`
HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


class ConfigError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Setting(_Model):
    ns: Literal["global", "secure", "system"]
    key: str
    value: str


class GithubSource(_Model):
    github: str
    assets: list[str]
    extract: str | None = None

    @field_validator("github")
    @classmethod
    def _repo(cls, v: str) -> str:
        v = v.strip()
        if not REPO_RE.fullmatch(v) or any(part in (".", "..") for part in v.split("/")):
            raise ValueError(f"{v!r} is not a GitHub owner/repo")
        return v


class UrlSource(_Model):
    url: HttpUrl
    extract: str | None = None


class PlaystoreSource(_Model):
    playstore: Literal[True]


def _source_kind(value: Any) -> str | None:
    if isinstance(value, dict):
        found = [k for k in ("github", "url", "playstore") if k in value]
        return found[0] if len(found) == 1 else None
    if isinstance(value, GithubSource):
        return "github"
    if isinstance(value, UrlSource):
        return "url"
    if isinstance(value, PlaystoreSource):
        return "playstore"
    return None


Source = Annotated[
    Annotated[GithubSource, Tag("github")]
    | Annotated[UrlSource, Tag("url")]
    | Annotated[PlaystoreSource, Tag("playstore")],
    Discriminator(
        _source_kind,
        custom_error_type="source_kind",
        custom_error_message="source needs exactly one of github, url, playstore",
    ),
]


class App(_Model):
    name: str
    package: str
    source: Source
    skip: list[str] = []
    # runtime permissions sword grants after an install and keeps granted (`pm grant`)
    permissions: list[str] = []


class Launcher(_Model):
    app: str
    activity: str
    replaces: str | None = None


class ListDelta(_Model):
    add: list[str] = []
    remove: list[str] = []


class SettingKey(_Model):
    ns: Literal["global", "secure", "system"]
    key: str


class SettingsDelta(_Model):
    set: list[Setting] = []
    remove: list[SettingKey] = []


class Profile(_Model):
    extends: str | None = None
    disable: list[str] | ListDelta = []
    uninstall: list[str] | ListDelta = []
    settings: list[Setting] | SettingsDelta = []
    apps: list[str] | ListDelta = []
    keyboard: str | None = None
    launcher: Launcher | None = None


class Device(_Model):
    name: str
    host: str
    port: int = Field(default=5555, ge=1, le=65535)
    profile: str
    room: str | None = Field(default=None, max_length=64)  # shown in the UI only

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if not HOST_RE.fullmatch(v):
            raise ValueError(f"{v!r} is not a host name or IPv4 address")
        return v

    @field_validator("room", mode="before")
    @classmethod
    def _blank_room(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v


class Ntfy(_Model):
    url: HttpUrl
    token_env: str = "NTFY_TOKEN"


# Input methods Android switches to on its own and that stay active for a while, e.g. the bridge the Google TV
# remote app uses when someone types on the TV from a phone. A check does not count them as drift.
DEFAULT_TEMPORARY_IMES = ["com.google.android.tv.remote.service/.ImeBridgeService"]


def full_component(component: str) -> str:
    """`pkg/.Cls` -> `pkg/pkg.Cls`, so short and long forms compare equal."""
    pkg, _, cls = component.partition("/")
    return f"{pkg}/{pkg}{cls}" if cls.startswith(".") else component


class Config(_Model):
    schedule: str | None = None
    drift_schedule: str | None = None
    notify_updates: bool = False
    temporary_imes: list[str] = list(DEFAULT_TEMPORARY_IMES)
    ntfy: Ntfy | None = None
    protected: list[str] = []
    apps: dict[str, App] = {}
    profiles: dict[str, Profile] = {}
    devices: list[Device] = []

    def device(self, name: str) -> Device:
        for d in self.devices:
            if d.name == name:
                return d
        raise KeyError(name)

    def profile_for(self, device: Device) -> Profile:
        return resolve_profile(self, device.profile)


LIST_FIELDS = ("apps", "disable", "uninstall")


def is_child(p: Profile) -> bool:
    return p.extends is not None


def _list_delta(p: Profile, field: str) -> ListDelta:
    # A child field that was never given parses as the plain-list default; it means an empty delta.
    v = getattr(p, field)
    return v if isinstance(v, ListDelta) else ListDelta()


def _settings_delta(p: Profile) -> SettingsDelta:
    return p.settings if isinstance(p.settings, SettingsDelta) else SettingsDelta()


def _parent_of(cfg: Config, p: Profile) -> Profile:
    parent = cfg.profiles.get(p.extends) if p.extends is not None else None
    if parent is None or is_child(parent):
        raise ValueError(f"profile extends {p.extends!r}, which is not a base profile")
    return parent


def resolve_profile(cfg: Config, name: str) -> Profile:
    p = cfg.profiles[name]
    if not is_child(p):
        return p
    parent = _parent_of(cfg, p)
    lists: dict[str, list[str]] = {}
    for field in LIST_FIELDS:
        d = _list_delta(p, field)
        lists[field] = [x for x in getattr(parent, field) if x not in d.remove] + d.add
    sd = _settings_delta(p)
    dropped = {(k.ns, k.key) for k in sd.remove}
    overrides = {(s.ns, s.key): s for s in sd.set}
    settings = [overrides.get((s.ns, s.key), s) for s in parent.settings if (s.ns, s.key) not in dropped]
    have = {(s.ns, s.key) for s in parent.settings}
    settings += [s for s in sd.set if (s.ns, s.key) not in have]
    return Profile(
        **lists,
        settings=settings,
        keyboard=p.keyboard if "keyboard" in p.model_fields_set else parent.keyboard,
        launcher=p.launcher if "launcher" in p.model_fields_set else parent.launcher,
    )


def profile_rows(cfg: Config, name: str) -> dict[str, list[dict]]:
    """Resolved rows per section with a provenance marker (None for a base profile).

    Markers: inherited | added | removed | overridden. Removed rows are parent items the child drops.
    List rows are {"item", "marker"}; settings rows add ns/key/value and, if overridden, parent_value;
    keyboard/launcher hold at most one {"item", "marker"} row.
    """
    p = cfg.profiles[name]
    if not is_child(p):
        out: dict[str, list[dict]] = {f: [{"item": x, "marker": None} for x in getattr(p, f)] for f in LIST_FIELDS}
        out["settings"] = [{"item": s, "ns": s.ns, "key": s.key, "value": s.value, "marker": None} for s in p.settings]
        for f in ("keyboard", "launcher"):
            v = getattr(p, f)
            out[f] = [] if v is None else [{"item": v, "marker": None}]
        return out
    parent = _parent_of(cfg, p)
    out = {}
    for f in LIST_FIELDS:
        d = _list_delta(p, f)
        rows = [{"item": x, "marker": "removed" if x in d.remove else "inherited"} for x in getattr(parent, f)]
        out[f] = rows + [{"item": x, "marker": "added"} for x in d.add]
    sd = _settings_delta(p)
    dropped = {(k.ns, k.key) for k in sd.remove}
    overrides = {(s.ns, s.key): s for s in sd.set}
    rows = []
    for s in parent.settings:
        k = (s.ns, s.key)
        row = {"item": s, "ns": s.ns, "key": s.key, "value": s.value, "marker": "inherited"}
        if k in dropped:
            row["marker"] = "removed"
        elif k in overrides:
            row.update(item=overrides[k], value=overrides[k].value, parent_value=s.value, marker="overridden")
        rows.append(row)
    have = {(s.ns, s.key) for s in parent.settings}
    rows += [
        {"item": s, "ns": s.ns, "key": s.key, "value": s.value, "marker": "added"}
        for s in sd.set
        if (s.ns, s.key) not in have
    ]
    out["settings"] = rows
    for f in ("keyboard", "launcher"):
        own, inherited = getattr(p, f), getattr(parent, f)
        if f not in p.model_fields_set or own == inherited:
            out[f] = [] if inherited is None else [{"item": inherited, "marker": "inherited"}]
        elif own is None:  # explicitly cleared: the parent's value is dropped
            out[f] = [{"item": inherited, "marker": "removed"}]
        else:
            out[f] = [{"item": own, "marker": "added" if inherited is None else "overridden"}]
    return out


def children_of(cfg: Config, name: str) -> list[str]:
    return [n for n, p in cfg.profiles.items() if p.extends == name]


def _sync_children_list(cfg: Config, base: str, field: str, item: str) -> None:
    """After a base edit of `item`, drop child deltas that now repeat the base (an add of a base item,
    a remove of an item the base no longer has). A child field that was never given stays unset."""
    on = item in getattr(cfg.profiles[base], field)
    for name in children_of(cfg, base):
        child = cfg.profiles[name]
        d = _list_delta(child, field)
        if (on and item in d.add) or (not on and item in d.remove):
            add = [x for x in d.add if not (on and x == item)]
            remove = [x for x in d.remove if not (not on and x == item)]
            setattr(child, field, ListDelta(add=add, remove=remove))


def _sync_children_setting(cfg: Config, base: str, ns: str, key: str) -> None:
    """After a base edit of ns/key, drop a child remove the base no longer has and a child set equal to the base."""
    current = next((s for s in cfg.profiles[base].settings if (s.ns, s.key) == (ns, key)), None)
    for name in children_of(cfg, base):
        child = cfg.profiles[name]
        sd = _settings_delta(child)
        stale_remove = current is None and any((k.ns, k.key) == (ns, key) for k in sd.remove)
        same_set = current is not None and any(x == current for x in sd.set)
        if stale_remove or same_set:
            child.settings = SettingsDelta(
                set=[x for x in sd.set if not (same_set and x == current)],
                remove=[k for k in sd.remove if not (stale_remove and (k.ns, k.key) == (ns, key))],
            )


def set_member(cfg: Config, profile: str, field: Literal["apps", "disable", "uninstall"], item: str, on: bool) -> None:
    p = cfg.profiles[profile]
    if not is_child(p):
        items = list(getattr(p, field))
        if on and item not in items:
            items.append(item)
        elif not on:
            items = [x for x in items if x != item]
        setattr(p, field, items)
        _sync_children_list(cfg, profile, field, item)
        return
    d = _list_delta(p, field)
    in_parent = item in getattr(_parent_of(cfg, p), field)
    add = [x for x in d.add if x != item]
    remove = [x for x in d.remove if x != item]
    if on and not in_parent:
        add.append(item)
    elif not on and in_parent:
        remove.append(item)
    setattr(p, field, ListDelta(add=add, remove=remove))


def put_setting(cfg: Config, profile: str, s: Setting) -> None:
    p = cfg.profiles[profile]
    if not is_child(p):
        items = list(p.settings)
        for i, cur in enumerate(items):
            if (cur.ns, cur.key) == (s.ns, s.key):
                items[i] = s
                break
        else:
            items.append(s)
        p.settings = items
        _sync_children_setting(cfg, profile, s.ns, s.key)
        return
    sd = _settings_delta(p)
    remove = [k for k in sd.remove if (k.ns, k.key) != (s.ns, s.key)]
    if any(x == s for x in _parent_of(cfg, p).settings):
        p.settings = SettingsDelta(set=[x for x in sd.set if (x.ns, x.key) != (s.ns, s.key)], remove=remove)
        return
    items = list(sd.set)
    for i, cur in enumerate(items):
        if (cur.ns, cur.key) == (s.ns, s.key):
            items[i] = s
            break
    else:
        items.append(s)
    p.settings = SettingsDelta(set=items, remove=remove)


def drop_setting(cfg: Config, profile: str, ns: str, key: str) -> None:
    p = cfg.profiles[profile]
    if not is_child(p):
        p.settings = [x for x in p.settings if (x.ns, x.key) != (ns, key)]
        _sync_children_setting(cfg, profile, ns, key)
        return
    sd = _settings_delta(p)
    remove = [k for k in sd.remove if (k.ns, k.key) != (ns, key)]
    if any((x.ns, x.key) == (ns, key) for x in _parent_of(cfg, p).settings):
        remove.append(SettingKey(ns=ns, key=key))
    p.settings = SettingsDelta(set=[x for x in sd.set if (x.ns, x.key) != (ns, key)], remove=remove)


def rename_setting(cfg: Config, profile: str, ns: str, key: str, new: Setting) -> None:
    """Replace setting ns/key with `new` under another ns/key. A base profile keeps the row's position, as in v1."""
    p = cfg.profiles[profile]
    if not is_child(p):
        p.settings = [new if (x.ns, x.key) == (ns, key) else x for x in p.settings]
        _sync_children_setting(cfg, profile, ns, key)
        _sync_children_setting(cfg, profile, new.ns, new.key)
        return
    drop_setting(cfg, profile, ns, key)
    put_setting(cfg, profile, new)


def revert_setting(cfg: Config, profile: str, ns: str, key: str) -> None:
    p = cfg.profiles[profile]
    if not is_child(p):
        raise ValueError(f"profile {profile!r} is a base profile and has nothing to revert to")
    sd = _settings_delta(p)
    p.settings = SettingsDelta(
        set=[x for x in sd.set if (x.ns, x.key) != (ns, key)],
        remove=[k for k in sd.remove if (k.ns, k.key) != (ns, key)],
    )


def copy_profile(cfg: Config, source: str, new: str, mode: Literal["independent", "extends"]) -> None:
    if source not in cfg.profiles:
        raise ValueError(f"unknown profile {source!r}")
    if new in cfg.profiles:
        raise ValueError(f"profile {new!r} already exists")
    if not IDENT_RE.fullmatch(new):
        raise ValueError(f"profile name {new!r} must match [A-Za-z0-9][A-Za-z0-9_-]{{0,63}}")
    if mode == "independent":
        cfg.profiles[new] = resolve_profile(cfg, source).model_copy(deep=True)
    elif is_child(cfg.profiles[source]):
        raise ValueError(f"profile {source!r} is itself a child and cannot be extended")
    else:
        cfg.profiles[new] = Profile(extends=source)


def is_protected(pkg: str, config: Config, extra: AbstractSet[str] = frozenset()) -> bool:
    patterns = (*PROTECTED_FLOOR, *config.protected, *extra)
    return any(fnmatchcase(pkg, p) for p in patterns)


def _validate_structure(cfg: Config, pname: str, p: Profile) -> list[str] | None:
    """Structural rules of base/child forms; None if the profile is sound and can be resolved."""
    errors: list[str] = []
    pre = f"profile {pname!r}"
    if not is_child(p):
        for field in (*LIST_FIELDS, "settings"):
            if not isinstance(getattr(p, field), list):
                errors.append(f"{pre}: {field} must be a plain list in a base profile (no extends)")
        return errors or None
    parent = cfg.profiles.get(p.extends)
    if parent is None:
        return [f"{pre}: unknown parent profile {p.extends!r}"]
    if is_child(parent):
        return [f"{pre}: parent profile {p.extends!r} is itself a child; extends must name a base profile"]
    if any(not isinstance(getattr(parent, f), list) for f in (*LIST_FIELDS, "settings")):
        return []  # the parent reports its own error; resolving against it is not possible
    where = f"profile {p.extends!r}"
    for field in LIST_FIELDS:
        if field in p.model_fields_set and not isinstance(getattr(p, field), ListDelta):
            errors.append(f"{pre}: {field} must use the add/remove form in a child profile")
            continue
        d = _list_delta(p, field)
        have = getattr(parent, field)
        for x in d.remove:
            if x not in have:
                errors.append(f"{pre}: {field} remove {x!r} is not in {where}")
        for x in d.add:
            if x in have:
                errors.append(f"{pre}: {field} add {x!r} is already in {where}")
            if x in d.remove:
                errors.append(f"{pre}: {field} item {x!r} is in both add and remove")
    if "settings" in p.model_fields_set and not isinstance(p.settings, SettingsDelta):
        errors.append(f"{pre}: settings must use the set/remove form in a child profile")
    else:
        sd = _settings_delta(p)
        have = {(s.ns, s.key) for s in parent.settings}
        for k in sd.remove:
            if (k.ns, k.key) not in have:
                errors.append(f"{pre}: settings remove {k.ns}/{k.key} is not in {where}")
            if any((s.ns, s.key) == (k.ns, k.key) for s in sd.set):
                errors.append(f"{pre}: setting {k.ns}/{k.key} is in both set and remove")
    return errors or None


def _dupes(items: list[Any]) -> list[Any]:
    seen: set[Any] = set()
    out: list[Any] = []
    for x in items:
        if x in seen and x not in out:
            out.append(x)
        seen.add(x)
    return out


def _duplicates(pname: str, p: Profile) -> list[str]:
    """Entries listed twice in one list of a profile as written (a base list, or a child's add/remove)."""
    pre = f"profile {pname!r}"
    errors: list[str] = []
    for field in LIST_FIELDS:
        v = getattr(p, field)
        parts = [(field, v)] if isinstance(v, list) else [(f"{field} add", v.add), (f"{field} remove", v.remove)]
        for label, items in parts:
            errors += [f"{pre}: {x!r} is listed twice in {label}" for x in _dupes(items)]
    if isinstance(p.settings, list):
        parts = [("settings", [(s.ns, s.key) for s in p.settings])]
    else:
        parts = [
            ("settings set", [(s.ns, s.key) for s in p.settings.set]),
            ("settings remove", [(k.ns, k.key) for k in p.settings.remove]),
        ]
    for label, keys in parts:
        errors += [f"{pre}: setting {ns}/{key} is listed twice in {label}" for ns, key in _dupes(keys)]
    return errors


def _validate(cfg: Config) -> list[str]:
    errors: list[str] = []
    for ime in cfg.temporary_imes:
        if not ACTIVITY_RE.fullmatch(ime) or ime.startswith("/"):
            errors.append(f"temporary_imes: {ime!r} is not package/class")
    for label, expr in (("schedule", cfg.schedule), ("drift_schedule", cfg.drift_schedule)):
        if expr:
            try:
                cron_trigger(expr)
            except (ValueError, LookupError) as e:  # LookupError: ZoneInfoNotFoundError, should a zone be read
                errors.append(f"{label} {expr!r} is not a valid cron expression: {e}")
    for pattern in cfg.protected:
        if not PROTECTED_RE.fullmatch(pattern):
            errors.append(f"protected: {pattern!r} is not a package name (optionally ending in .*)")
    for app_id, app in cfg.apps.items():
        if not PACKAGE_RE.fullmatch(app.package):
            errors.append(f"app {app_id!r}: package {app.package!r} is not a valid package name")
        if app.skip and isinstance(app.source, PlaystoreSource):
            errors.append(f"app {app_id!r}: a Play Store app cannot have skip entries")
        seen_skip: set[str] = set()
        for entry in app.skip:
            if not entry.strip() or "\n" in entry or "\r" in entry:
                errors.append(f"app {app_id!r}: skip entry must be a non-empty single line")
            elif entry in seen_skip:
                errors.append(f"app {app_id!r}: duplicate skip entry {entry!r}")
            seen_skip.add(entry)
        seen_perm: set[str] = set()
        for perm in app.permissions:
            if not PERMISSION_RE.fullmatch(perm):
                errors.append(f"app {app_id!r}: permission {perm!r} is not a permission name")
            elif perm in seen_perm:
                errors.append(f"app {app_id!r}: duplicate permission {perm!r}")
            seen_perm.add(perm)
    for kind, names in (
        ("app id", cfg.apps),
        ("profile name", cfg.profiles),
        ("device name", [d.name for d in cfg.devices]),
    ):
        for n in names:
            if not IDENT_RE.fullmatch(n):
                errors.append(f"{kind} {n!r} must match [A-Za-z0-9][A-Za-z0-9_-]{{0,63}}")
    seen: set[str] = set()
    addresses: dict[tuple[str, int], str] = {}
    for d in cfg.devices:
        if d.name in seen:
            errors.append(f"duplicate device name {d.name!r}")
        seen.add(d.name)
        addr = (d.host.lower(), d.port)
        if addr in addresses and addresses[addr] != d.name:
            errors.append(f"device {d.name!r}: {d.host}:{d.port} is already device {addresses[addr]!r}")
        addresses.setdefault(addr, d.name)
        if d.profile not in cfg.profiles:
            errors.append(f"device {d.name!r}: unknown profile {d.profile!r}")
    for pname, raw in cfg.profiles.items():
        if (structural := _validate_structure(cfg, pname, raw)) is not None:
            errors.extend(structural)
            continue
        errors.extend(_duplicates(pname, raw))
        p = resolve_profile(cfg, pname)
        for s in p.settings:
            if not KEY_RE.fullmatch(s.key):
                errors.append(f"profile {pname!r}: setting key {s.key!r} may contain only letters, digits and _ . : -")
            if any(c in s.value for c in "\0\r\n"):
                errors.append(f"profile {pname!r}: setting {s.ns}/{s.key} value must be one line without NUL")
        for app in p.apps:
            if app not in cfg.apps:
                errors.append(f"profile {pname!r}: unknown app {app!r}")
        if p.keyboard is not None and p.keyboard not in p.apps:
            errors.append(f"profile {pname!r}: keyboard {p.keyboard!r} is not in the profile's apps")
        if p.launcher is not None and p.launcher.app not in p.apps:
            errors.append(f"profile {pname!r}: launcher app {p.launcher.app!r} is not in the profile's apps")
        if p.launcher is not None:
            if not ACTIVITY_RE.fullmatch(p.launcher.activity):
                errors.append(f"profile {pname!r}: launcher activity {p.launcher.activity!r} is not package/class")
            if p.launcher.replaces is not None and not PACKAGE_RE.fullmatch(p.launcher.replaces):
                errors.append(f"profile {pname!r}: launcher replaces {p.launcher.replaces!r} is not a package name")
        roles = {
            cfg.apps[a].package: role
            for role, a in (("keyboard", p.keyboard), ("launcher", p.launcher.app if p.launcher else None))
            if a is not None and a in cfg.apps
        }
        # a profile app in disable/uninstall would be installed and removed again on every apply
        for a in p.apps:
            if a in cfg.apps:
                roles.setdefault(cfg.apps[a].package, f"app {a!r}")
        for field in ("disable", "uninstall"):
            for pkg in getattr(p, field):
                if not PACKAGE_RE.fullmatch(pkg):
                    errors.append(f"profile {pname!r}: {pkg!r} in {field} is not a valid package name")
                elif is_protected(pkg, cfg, set()):
                    errors.append(f"profile {pname!r}: protected package {pkg!r} in {field}")
                elif pkg in roles:
                    errors.append(f"profile {pname!r}: {pkg!r} in {field} is the profile's {roles[pkg]}")
    return errors


def _format(e: ValidationError) -> list[str]:
    out = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err["loc"])
        out.append(f"{loc}: {err['msg']} (value: {err.get('input')!r})" if loc else err["msg"])
    return out


def parse(text: str) -> Config:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError([f"invalid YAML: {e}"]) from e
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(["config must be a YAML mapping"])
    try:
        cfg = Config.model_validate(data)
    except ValidationError as e:
        raise ConfigError(_format(e)) from e
    if errors := _validate(cfg):
        raise ConfigError(errors)
    return cfg


def load(path: Path) -> Config:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError([f"cannot read {path}: {e}"]) from e
    return parse(text)


def load_ntfy(path: Path) -> Ntfy | None:
    """The `ntfy` section of a config file that may be invalid otherwise; None when it has none or it is invalid.

    Lets sword report an invalid config.yaml (which stops every scheduled run) to the configured ntfy topic.
    """
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("ntfy") is None:
            return None
        return Ntfy.model_validate(data["ntfy"])
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError):
        return None


def to_data(config: Config) -> dict[str, Any]:
    data = config.model_dump(mode="json", exclude_none=True)
    if not config.notify_updates:
        data.pop("notify_updates", None)
    if config.temporary_imes == DEFAULT_TEMPORARY_IMES:
        data.pop("temporary_imes", None)
    for app_id, a in config.apps.items():
        if not a.skip:
            data["apps"][app_id].pop("skip", None)
        if not a.permissions:
            data["apps"][app_id].pop("permissions", None)
    for name, p in config.profiles.items():
        if not is_child(p):
            continue
        out = data["profiles"][name]
        # Children distinguish unset (inherit) from explicit null (none); defaults of the other fields are not written.
        for field in (*LIST_FIELDS, "settings"):
            # an all-empty delta means the same as no delta, so it is not written
            v = out.get(field)
            if field not in p.model_fields_set or (isinstance(v, dict) and not any(v.values())):
                out.pop(field, None)
        for field in ("keyboard", "launcher"):
            if field in p.model_fields_set and getattr(p, field) is None:
                out[field] = None
            elif field not in p.model_fields_set:
                out.pop(field, None)
    return data


def save(path: Path, config: Config) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(to_data(config), sort_keys=False, allow_unicode=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
