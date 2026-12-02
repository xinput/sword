"""Backups: list, download and start a restore (a `plan` run first, then "Apply this restore")."""

import re
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from sword.backup import list_backups
from sword.config import Config, ConfigError
from sword.executor import RestoreSpec, RunRequest
from sword.runs import RunBusy
from sword.web.deps import AppState, get_state, local, redirect, render, require_config

router = APIRouter()
BACKUP_NAME_RE = re.compile(r"^\d{8}-\d{6}Z?\.txt$")


def _safe_file(st: AppState, device: str, file: str) -> Path:
    """Path of a backup file inside backups_dir/<device>, or 404 (bad name, symlink, outside, missing)."""
    if not BACKUP_NAME_RE.fullmatch(file) or not device or "/" in device or "\\" in device or device.startswith("."):
        raise HTTPException(404, "unknown backup")
    base = st.settings.backups_dir
    folder, path = base / device, base / device / file
    if folder.is_symlink() or path.is_symlink() or not path.is_file():
        raise HTTPException(404, "unknown backup")
    if not path.resolve().is_relative_to(folder.resolve()) or not folder.resolve().is_relative_to(base.resolve()):
        raise HTTPException(404, "unknown backup")
    return path


def _stamp(name: str) -> str:
    """Local time of a backup file name: `...Z` names are UTC, older ones already local."""
    name = name.removesuffix(".txt")
    try:
        if name.endswith("Z"):
            return local(datetime.strptime(name[:-1], "%Y%m%d-%H%M%S")).strftime("%Y-%m-%d %H:%M:%S")
        return datetime.strptime(name, "%Y%m%d-%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return name


@router.get("/backups")
def backups(request: Request, device: str = "") -> Response:
    st = get_state(request)
    base = st.settings.backups_dir
    names = {d.name for d in st.config.devices} if st.config else set()
    if base.is_dir():
        names |= {p.name for p in base.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")}
    shown = [device] if device else sorted(names)
    groups = []
    for name in shown:
        try:
            files = [p for p in list_backups(base, name) if BACKUP_NAME_RE.fullmatch(p.name) and not p.is_symlink()]
        except ValueError:
            raise HTTPException(404, "unknown device") from None
        configured = bool(st.config and any(d.name == name for d in st.config.devices))
        groups.append(
            {
                "device": name,
                "configured": configured,
                # the same rule as _start_restore: with settings to restore and no backup to read
                # their original values from, the restore would delete every one of them
                "can_restore_profile": configured and (bool(files) or not _profile_settings(st, name)),
                "files": [{"name": p.name, "when": _stamp(p.name), "size": p.stat().st_size} for p in files],
            }
        )
    return render(request, "backups.html", groups=groups, devices=sorted(names), selected=device)


@router.get("/backups/{device}/{file}")
def download(request: Request, device: str, file: str) -> Response:
    path = _safe_file(get_state(request), device, file)
    return FileResponse(path, media_type="text/plain", filename=file, content_disposition_type="attachment")


def _profile_settings(st: AppState, device: str) -> bool:
    """Whether the device's profile sets any settings (False when the config cannot say)."""
    if st.config is None:
        return False
    try:
        return bool(st.config.profile_for(st.config.device(device)).settings)
    except (KeyError, ConfigError):
        return False


def _start_restore(
    request: Request, config: Config, name: str, source: str, backup: str | None, include_ota: bool, apply: bool
) -> Response:
    st = get_state(request)
    try:
        device = config.device(name)
    except KeyError:
        raise HTTPException(404, "unknown device") from None
    if source not in ("profile", "backup"):
        raise HTTPException(400, "source must be profile or backup")
    path: Path | None = None
    # without a backup the original values are unknown, and the restore would wipe every profile setting
    if source == "profile" and config.profile_for(device).settings and not list_backups(st.settings.backups_dir, name):
        return redirect(f"/devices/{quote(name, safe='')}", f"no backup of {name} to restore profile defaults from")
    if source == "backup":
        known = {p.name: p for p in list_backups(st.settings.backups_dir, name)}
        if not backup or backup not in known:
            raise HTTPException(404, "unknown backup")
        path = _safe_file(st, name, backup)
    req = RunRequest(
        kind="restore" if apply else "plan",
        device=name,
        trigger="manual",
        restore=RestoreSpec(source, path, include_ota),  # type: ignore[arg-type]
    )
    try:
        run_id = st.manager.start(req)
    except RunBusy as e:
        return redirect(f"/devices/{quote(name, safe='')}", str(e))
    return redirect(f"/runs/{run_id}")


@router.post("/devices/{name}/restore")
def restore(
    request: Request,
    name: str,
    config: Annotated[Config, Depends(require_config)],
    source: Annotated[str, Form()] = "",
    source_q: Annotated[str, Query(alias="source")] = "",
    backup: Annotated[str, Form()] = "",
    include_ota: Annotated[str, Form()] = "",
    apply: Annotated[str, Form()] = "",
) -> Response:
    return _start_restore(request, config, name, source or source_q, backup, include_ota == "1", apply == "1")


@router.post("/backups/{device}/{file}/restore")
def restore_backup(
    request: Request,
    device: str,
    file: str,
    config: Annotated[Config, Depends(require_config)],
    include_ota: Annotated[str, Form()] = "",
) -> Response:
    return _start_restore(request, config, device, "backup", file, include_ota == "1", False)
