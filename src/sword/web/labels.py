"""Plain-language labels for plan steps; the raw action codes stay available for debugging."""

import re
from collections.abc import Collection
from typing import Any

from sword.config import DEFAULT_TEMPORARY_IMES, Config
from sword.drift import _is_temporary

Names = dict[str, str]  # package or app id -> display name
# callers without the config fall back to the default temporary keyboards
DEFAULT_TEMP: tuple[str, ...] = tuple(DEFAULT_TEMPORARY_IMES)
UNFINISHED = ("failed", "unreachable", "aborted", "running")  # runs without a plan result to put in words

ACTION_LABELS = {
    "install_apk": "Install or update",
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


def _field(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def change_kind(step: Any, temporary_imes: Collection[str] = DEFAULT_TEMP) -> str:
    """ "drift", "update" or "temporary" of a plan step: the rule of sword.drift.classify, read from what a step stores.

    An install over an installed version (it has a `before` version) is an update. Switching back from a
    temporary keyboard (`before` is one of `temporary_imes`) is neither: the next apply does it anyway.
    """
    action, before = _field(step, "action"), _field(step, "before")
    if action == "install_apk" and before:
        return "update"
    if action == "set_ime" and before and _is_temporary(before, temporary_imes):
        return "temporary"
    return "drift"


def split_changes(steps: list[Any], temporary_imes: Collection[str] = DEFAULT_TEMP) -> tuple[int, int, int]:
    """(drift, updates, temporary) of plan steps, counted by `change_kind`."""
    kinds = [change_kind(s, temporary_imes) for s in steps]
    return kinds.count("drift"), kinds.count("update"), kinds.count("temporary")


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


SWITCH_BACK = "switch keyboard back"


def change_split(drift: int, updates: int, temporary: int = 0) -> str:
    """The kinds of a change count: "19 drift, 2 updates" (a temporary keyboard step reads "switch keyboard back")."""
    parts = ([f"{drift} drift"] if drift else []) + ([plural(updates, "update")] if updates else [])
    return ", ".join(parts + ([SWITCH_BACK] if temporary else []))


_PLANNED = re.compile(r"(\d+) planned(.*)", re.DOTALL)


def run_result(run: Any, steps: list[Any], temporary_imes: Collection[str] = DEFAULT_TEMP) -> str:
    """A run's outcome in the same words on every page.

    A plan: "21 changes planned" or "Nothing to change". A check plans nothing; it reads "19 drift, 2 updates"
    or "In sync". A failed run shows its error without the exception class; other runs keep their stored summary.
    `steps` are the run's planned steps (only plans and checks need them).
    """
    if run.status in UNFINISHED or run.kind not in ("plan", "check"):
        return plain_failure(run.summary) or run.status
    m = _PLANNED.fullmatch(run.summary or "")
    rest = m.group(2) if m else ""  # e.g. ", 1 failed"
    if run.kind == "check":
        text = change_split(*split_changes(steps, temporary_imes)) if steps else "In sync"
    else:
        text = f"{plural(len(steps), 'change')} planned" if steps else "Nothing to change"
    return text + rest


def run_summary(run: Any, steps: list[Any], names: Names, temporary_imes: Collection[str] = DEFAULT_TEMP) -> str:
    """`run_result` plus the first change, for the activity feed."""
    done = run.status not in UNFINISHED
    if done and run.kind == "backup":
        return "Packages, settings, launcher and keyboard saved"
    text = run_result(run, steps, temporary_imes)
    if done and run.kind in ("plan", "check") and steps:
        first = describe(steps[0].action, steps[0].target, steps[0].after, names)
        text += ": " + first[:1].lower() + first[1:]
    return text


CHANGE_GROUPS = (
    ("apps", "App installs and updates", ("install_apk", "open_playstore", "grant_perm")),
    ("home", "Keyboard and launcher", ("set_ime", "set_home")),
    ("disable", "Disable", ("disable_pkg",)),
    ("remove", "Remove", ("uninstall_pkg",)),
    ("settings", "Settings", ("put_setting", "delete_setting")),
)


def group_changes(items: list[Any]) -> list[dict]:
    """Plan steps (rows or dicts) grouped by kind, in a fixed order; empty groups are left out."""
    groups = [{"key": key, "title": title, "steps": []} for key, title, _ in CHANGE_GROUPS]
    other = {"key": "other", "title": "Other", "steps": []}
    by_action = {a: g for g, (_, _, actions) in zip(groups, CHANGE_GROUPS, strict=True) for a in actions}
    for i in items:
        by_action.get(_field(i, "action"), other)["steps"].append(i)
    return [g for g in [*groups, other] if g["steps"]]


def drift_reason(items: list[Any], names: Names, total: int | None = None) -> str | None:
    """Why a device needs Apply, in plain words: the first finding, plus how many more (`total` counts all changes,
    updates included; it defaults to the number of `items`)."""
    if not items:
        return None
    i = items[0]
    action, target, after = _field(i, "action"), _field(i, "target"), _field(i, "after")
    if action == "set_ime":
        text = f"Keyboard is not {name(after or target, names)}. Apply switches it back."
    else:
        text = f"{describe(action, target, after, names)} is pending."
    more = (len(items) if total is None else total) - 1
    return text + (f" (+{more} more)" if more > 0 else "")
