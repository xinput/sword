"""Why a package may not be disabled, uninstalled or force-stopped: shared by the debloat page and the package explorer."""

from collections.abc import Set as AbstractSet

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from sword.config import Config, is_protected, resolve_profile
from sword.db import Snapshot


def component_package(component: str | None) -> set[str]:
    """Package part of `pkg/.Class` (IME id, home activity)."""
    if not component:
        return set()
    return {component.split("/", 1)[0].strip()} - {""}


def profile_roles(config: Config, profile: str) -> dict[str, str]:
    """Packages of the profile's configured keyboard and launcher apps -> role (`keyboard`, `launcher`)."""
    prof = resolve_profile(config, profile)
    roles: dict[str, str] = {}
    for role, app_id in (("keyboard", prof.keyboard), ("launcher", prof.launcher.app if prof.launcher else None)):
        if app_id is not None and app_id in config.apps:
            roles[config.apps[app_id].package] = role
    return roles


def protection_reason(
    config: Config, profile: str, pkg: str, live: AbstractSet[str], roles: dict[str, str] | None = None
) -> str | None:
    """The lock reason for `pkg`, or None when it may be changed.

    `live` holds the current keyboard and launcher packages (live read or snapshot); `roles` the profile's
    keyboard/launcher packages (`profile_roles`, computed when omitted; pass `{}` to leave them out).
    """
    roles = profile_roles(config, profile) if roles is None else roles
    if pkg in roles:
        return f"{roles[pkg]} of profile {profile}"
    if is_protected(pkg, config, live):
        return "current keyboard or launcher" if pkg in live else "protected package"
    return None


def snapshot_live(sessions: sessionmaker[Session], config: Config, profile: str) -> set[str]:
    """Keyboard and launcher packages of the devices using `profile`, from their latest snapshots."""
    found: set[str] = set()
    with sessions() as s:
        for d in config.devices:
            if d.profile != profile:
                continue
            snap = s.scalars(
                select(Snapshot).where(Snapshot.device == d.name).order_by(Snapshot.taken_at.desc(), Snapshot.id.desc())
            ).first()
            if snap is not None:
                found |= component_package(snap.ime) | component_package(snap.home)
    return found
