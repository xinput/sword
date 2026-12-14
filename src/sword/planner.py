"""Pure planner: compare the actual device state with the desired profile and list the steps to close the gap."""

from dataclasses import dataclass, field
from typing import Any, Literal

from packaging.version import InvalidVersion, Version

from sword.backup import BackupData
from sword.config import Config, PlaystoreSource, Profile, is_protected
from sword.sources import Release
from sword.sources.models import is_downgrade
from sword.state import DeviceState, short_component

Action = Literal[
    "install_apk",
    "open_playstore",
    "set_ime",
    "set_home",
    "disable_pkg",
    "uninstall_pkg",
    "enable_pkg",
    "reinstall_pkg",
    "put_setting",
    "delete_setting",
    "grant_perm",
]

OTA_PACKAGE = "com.nvidia.ota"
OTA_WARNING = f"{OTA_PACKAGE} not re-enabled (firmware updates stay off unless explicitly requested)"


@dataclass(frozen=True)
class Step:
    id: str
    action: Action
    target: str
    before: str | None
    after: str | None
    depends_on: tuple[str, ...] = ()
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _pkg_of(component: str | None) -> str | None:
    return component.split("/", 1)[0] if component else None


def _parse(v: str) -> Version | None:
    try:
        return Version(v)
    except InvalidVersion:
        return None


def _is_downgrade(installed: str, release: str, release_code: int | None = None) -> bool:
    return is_downgrade(installed, release, None, release_code)


def plan(state: DeviceState, config: Config, profile: Profile, releases: dict[str, Release]) -> Plan:
    steps: list[Step] = []
    warnings: list[str] = []
    # app id -> id of the step that makes the app available (install_apk only)
    install_ids: dict[str, str] = {}
    # app ids that are installed or will be installed by this plan
    available: set[str] = set()

    for app_id in profile.apps:
        app = config.apps[app_id]
        installed = app.package in state.installed
        if isinstance(app.source, PlaystoreSource):
            if installed:
                available.add(app_id)
            else:
                steps.append(Step(f"open_playstore:{app_id}", "open_playstore", app_id, None, None))
            continue
        release = releases.get(app_id)
        if release is None:
            warnings.append(f"no release for {app_id}")
            if installed:
                available.add(app_id)
            continue
        current = state.versions.get(app_id) if installed else None
        if release.blocked:
            if installed:
                available.add(app_id)
                warnings.append(f"{app.name} {release.version} skipped (blocked), staying on {current}")
            else:
                warnings.append(f"{app.name}: every known version is blocked")
            continue
        if installed:
            available.add(app_id)
            if release.version is None or release.version == current:
                continue
            if current is not None and _is_downgrade(current, release.version, release.version_code):
                warnings.append(
                    f"{app_id}: installed {current} is newer than release {release.version} (or the two cannot be "
                    "compared), not downgrading"
                )
                continue
        sid = f"install_apk:{app_id}"
        steps.append(
            Step(
                sid,
                "install_apk",
                app_id,
                current,
                release.version,
                data={
                    "url": release.url,
                    "package": app.package,
                    "extract": getattr(app.source, "extract", None),
                },
            )
        )
        install_ids[app_id] = sid
        available.add(app_id)

    def deps(app_id: str) -> tuple[str, ...]:
        return (install_ids[app_id],) if app_id in install_ids else ()

    # permissions: `pm grant` what the app configures and the device has not granted
    for app_id in profile.apps:
        app = config.apps[app_id]
        if not app.permissions or app_id not in available:
            continue
        have = state.granted.get(app_id, frozenset())
        for perm in app.permissions:
            if perm in have:
                continue
            steps.append(
                Step(
                    f"grant_perm:{app_id}:{perm}",
                    "grant_perm",
                    app_id,
                    None,
                    perm,
                    depends_on=deps(app_id),
                    data={"package": app.package, "permission": perm},
                )
            )

    # keyboard
    if profile.keyboard is not None and profile.keyboard in available:
        pkg = config.apps[profile.keyboard].package
        if state.default_ime is None or not state.default_ime.startswith(f"{pkg}/"):
            steps.append(
                Step(
                    f"set_ime:{profile.keyboard}",
                    "set_ime",
                    profile.keyboard,
                    state.default_ime,
                    pkg,
                    depends_on=deps(profile.keyboard),
                    data={"package": pkg},
                )
            )

    # launcher
    launcher = profile.launcher
    set_home_id: str | None = None
    if (
        launcher is not None
        and launcher.app in available
        and short_component(state.home) != short_component(launcher.activity)
    ):
        set_home_id = f"set_home:{launcher.app}"
        steps.append(
            Step(
                set_home_id,
                "set_home",
                launcher.app,
                state.home,
                launcher.activity,
                depends_on=deps(launcher.app),
                data={"activity": launcher.activity},
            )
        )

    # protected packages: current default IME and HOME packages
    home_pkg = _pkg_of(state.home)
    extra = {p for p in (_pkg_of(state.default_ime), home_pkg) if p}
    replaces = launcher.replaces if launcher is not None else None
    # `replaces` is disabled only when the launcher is confirmed as HOME (or about to be set as HOME)
    confirmed = launcher is not None and (
        set_home_id is not None
        or (
            config.apps[launcher.app].package in state.installed
            and short_component(state.home) == short_component(launcher.activity)
        )
    )
    if replaces and confirmed and home_pkg == replaces and _pkg_of(state.default_ime) != replaces:
        extra.discard(replaces)
    # the configured keyboard and launcher are about to become the current ones: never disable or remove them
    for role_app in (profile.keyboard, launcher.app if launcher is not None else None):
        if role_app is not None and role_app in config.apps:
            extra.add(config.apps[role_app].package)

    planned_disable: set[str] = set()

    def disable(pkg: str, depends_on: tuple[str, ...] = ()) -> None:
        if pkg in planned_disable or pkg not in state.installed or pkg in state.disabled:
            return
        if is_protected(pkg, config, extra):
            warnings.append(f"{pkg} is protected, not disabling")
            return
        planned_disable.add(pkg)
        steps.append(Step(f"disable_pkg:{pkg}", "disable_pkg", pkg, "enabled", "disabled", depends_on=depends_on))

    if launcher is not None and replaces and replaces in state.installed and replaces not in state.disabled:
        if confirmed:
            disable(replaces, (set_home_id,) if set_home_id else ())
        else:
            warnings.append(f"{replaces} stays enabled: launcher {launcher.app} not confirmed as HOME")
    for pkg in profile.disable:
        if pkg != replaces:
            disable(pkg)

    for pkg in profile.uninstall:
        if pkg not in state.installed:
            continue
        if pkg == replaces:
            warnings.append(f"{pkg} is the replaced launcher; not uninstalled")
            continue
        if is_protected(pkg, config, extra):
            warnings.append(f"{pkg} is protected, not uninstalling")
            continue
        steps.append(Step(f"uninstall_pkg:{pkg}", "uninstall_pkg", pkg, "installed", "uninstalled"))

    for s in profile.settings:
        actual = state.settings.get((s.ns, s.key))
        if actual != s.value:
            steps.append(
                Step(
                    f"put_setting:{s.ns}/{s.key}",
                    "put_setting",
                    f"{s.ns}/{s.key}",
                    actual,
                    s.value,
                    data={"ns": s.ns, "key": s.key, "value": s.value},
                )
            )

    return Plan(steps, warnings)


def restore_from_profile(
    state: DeviceState,
    profile: Profile,
    backups_settings: dict[tuple[str, str], str | None],
    include_ota: bool = False,
) -> Plan:
    steps: list[Step] = []
    warnings: list[str] = []

    for pkg in profile.disable:
        if pkg not in state.disabled:
            continue
        if pkg == OTA_PACKAGE and not include_ota:
            warnings.append(OTA_WARNING)
            continue
        steps.append(Step(f"enable_pkg:{pkg}", "enable_pkg", pkg, "disabled", "enabled"))

    for pkg in profile.uninstall:
        if pkg in state.known and pkg not in state.installed:
            if pkg == OTA_PACKAGE and not include_ota:
                warnings.append(OTA_WARNING)
                continue
            steps.append(Step(f"reinstall_pkg:{pkg}", "reinstall_pkg", pkg, "uninstalled", "installed"))

    for s in profile.settings:
        if (s.ns, s.key) not in backups_settings:
            continue
        wanted = backups_settings[(s.ns, s.key)]
        current = state.settings.get((s.ns, s.key))
        target = f"{s.ns}/{s.key}"
        data = {"ns": s.ns, "key": s.key}
        if wanted is None:
            if current is not None:
                steps.append(Step(f"delete_setting:{target}", "delete_setting", target, current, None, data=data))
        elif current != wanted:
            steps.append(
                Step(
                    f"put_setting:{target}",
                    "put_setting",
                    target,
                    current,
                    wanted,
                    data={**data, "value": wanted},
                )
            )

    return Plan(steps, warnings)


def restore_from_backup(state: DeviceState, config: Config, backup: BackupData, include_ota: bool = False) -> Plan:
    """Return packages and HOME to the state in a backup. Packages unknown to the backup and settings stay as they are."""
    pre: list[Step] = []  # enable / reinstall
    post: list[Step] = []  # disable / uninstall
    warnings: list[str] = []
    pre_ids: dict[str, str] = {}

    # pass 1: what the package needs before HOME can move
    for pkg in sorted(backup.known):
        was_disabled = pkg in backup.disabled
        was_installed = backup.installed is not None and pkg in backup.installed
        if pkg == OTA_PACKAGE and not include_ota and pkg not in state.installed and was_installed:
            # reinstalling brings it back enabled; the dependent disable is skipped with it
            warnings.append(OTA_WARNING)
            continue
        if was_installed and pkg not in state.installed and pkg in state.known:
            sid = f"reinstall_pkg:{pkg}"
            pre.append(Step(sid, "reinstall_pkg", pkg, "uninstalled", "installed"))
            pre_ids[pkg] = sid
        elif not was_disabled and pkg in state.disabled and (was_installed or backup.installed is None):
            if pkg == OTA_PACKAGE and not include_ota:
                warnings.append(OTA_WARNING)
                continue
            sid = f"enable_pkg:{pkg}"
            pre.append(Step(sid, "enable_pkg", pkg, "disabled", "enabled"))
            pre_ids[pkg] = sid

    # HOME
    home_steps: list[Step] = []
    set_home_id: str | None = None
    old_home_pkg = _pkg_of(state.home)
    ime_pkg = _pkg_of(state.default_ime)
    extra = {p for p in (ime_pkg, old_home_pkg, _pkg_of(backup.home)) if p}
    if backup.home is not None and short_component(backup.home) != short_component(state.home):
        new_pkg = _pkg_of(backup.home)
        assert new_pkg is not None
        if new_pkg in backup.disabled:
            warnings.append(f"{backup.home} from the backup belongs to a disabled package; HOME not changed")
        elif new_pkg in state.installed or new_pkg in pre_ids:
            set_home_id = f"set_home:{backup.home}"
            deps = (pre_ids[new_pkg],) if new_pkg in pre_ids else ()
            home_steps.append(
                Step(set_home_id, "set_home", backup.home, state.home, backup.home, deps, {"activity": backup.home})
            )
            if old_home_pkg and old_home_pkg != new_pkg and old_home_pkg != ime_pkg:
                extra.discard(old_home_pkg)
        else:
            warnings.append(f"{backup.home} from the backup is not on the device; HOME not changed")

    # pass 2: disable / uninstall
    def disable(pkg: str, depends_on: tuple[str, ...]) -> None:
        if is_protected(pkg, config, extra):
            warnings.append(f"{pkg} is protected, not disabling")
            return
        if pkg == old_home_pkg and set_home_id:
            depends_on = (*depends_on, set_home_id)
        post.append(Step(f"disable_pkg:{pkg}", "disable_pkg", pkg, "enabled", "disabled", depends_on))

    for pkg in sorted(backup.known):
        was_disabled = pkg in backup.disabled
        if pkg in pre_ids and pre_ids[pkg].startswith("reinstall_pkg:"):
            if was_disabled:
                disable(pkg, (pre_ids[pkg],))
        elif was_disabled and pkg in state.installed and pkg not in state.disabled:
            disable(pkg, ())
        elif backup.installed is not None and pkg not in backup.installed and pkg in state.installed:
            if is_protected(pkg, config, extra):
                warnings.append(f"{pkg} is protected, not uninstalling")
                continue
            deps = (set_home_id,) if pkg == old_home_pkg and set_home_id else ()
            post.append(Step(f"uninstall_pkg:{pkg}", "uninstall_pkg", pkg, "installed", "uninstalled", deps))

    return Plan([*pre, *home_steps, *post], warnings)
