"""Plain-language labels for plan steps; the raw action codes stay available for debugging."""

import re
from typing import Any

from sword.config import Config

Names = dict[str, str]  # package or app id -> display name

ACTION_LABELS = {
    "install_apk": "Install/Update",
    "open_playstore": "Install from Play Store",
    "set_ime": "Set keyboard",
    "set_home": "Set launcher",
    "disable_pkg": "Disable",
    "uninstall_pkg": "Remove",
    "enable_pkg": "Enable",
    "reinstall_pkg": "Reinstall",
    "put_setting": "Set setting",
    "delete_setting": "Delete setting",
    "grant_perm": "Grant permission",
}
_PACKAGE_ACTIONS = ("disable_pkg", "uninstall_pkg", "enable_pkg", "reinstall_pkg")


def names_for(config: Config | None) -> Names:
    """Configured apps by package and by app id (install and keyboard steps target the app id)."""
    if config is None:
        return {}
    names = {a.package: a.name for a in config.apps.values()}
    names.update({app_id: a.name for app_id, a in config.apps.items()})
    return names


def name(pkg_or_component: str, names: Names) -> str:
    pkg = pkg_or_component.split("/", 1)[0]
    return names.get(pkg, pkg)


def display(value: str | None, names: Names) -> str:
    if not value:
        return "not set"
    if "/" in value and not value.startswith("/") and "." in value.split("/", 1)[0]:
        return name(value, names)
    return names.get(value, value)


def describe(action: str, target: str, after: str | None, names: Names) -> str:
    label = ACTION_LABELS.get(action, action)
    if action == "set_ime":
        return f"Set keyboard to {name(after or target, names)}"
    if action == "set_home":
        return f"Set launcher to {name(after or target, names)}"
    if action in ("install_apk", "open_playstore"):
        return f"{label} {name(target, names)}" + (f" to {after}" if after else "")
    if action in _PACKAGE_ACTIONS:
        return f"{label} {name(target, names)}"
    if action == "grant_perm":
        perm = (after or "").rsplit(".", 1)[-1] or after or ""
        return f"Grant {perm} to {name(target, names)}"
    if action == "put_setting":
        return f"Set {target} to {after}"
    if action == "delete_setting":
        return f"Delete setting {target}"
    return f"{label} {target}"


_EXCEPTION = re.compile(r"([A-Z]\w*(?:Error|Exception)): (.+)", re.DOTALL)


def plain_failure(summary: str | None) -> str | None:
    """A run summary without the Python exception class in front: the class stays on the run page."""
    if not summary:
        return summary
    m = _EXCEPTION.fullmatch(summary)
    return f"Unexpected error: {m.group(2)}" if m else summary


def run_summary(run: Any, steps: list[Any], names: Names) -> str:
    """One line in plain words for the activity feed."""
    if run.status in ("failed", "unreachable", "aborted", "running"):
        return plain_failure(run.summary) or run.status
    if run.kind in ("plan", "check"):
        if not steps:
            return "In sync, nothing to change"
        first = describe(steps[0].action, steps[0].target, steps[0].after, names)
        n = len(steps)
        return f"{n} change{'' if n == 1 else 's'} planned: {first[:1].lower()}{first[1:]}"
    if run.kind == "backup":
        return "Packages, settings, launcher and keyboard saved"
    return run.summary or run.status


def drift_reason(items: list[dict], names: Names) -> str | None:
    """Why a device drifted, in plain words (the first finding, plus how many more)."""
    if not items:
        return None
    i = items[0]
    if i["action"] == "set_ime":
        text = f"Keyboard is not {name(i.get('after') or i['target'], names)}. Apply switches it back."
    else:
        text = f"{describe(i['action'], i['target'], i.get('after'), names)} is pending."
    return text + (f" (+{len(items) - 1} more)" if len(items) > 1 else "")
