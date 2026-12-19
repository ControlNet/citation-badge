"""Release promotion helpers for staged worker output."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import uuid
from typing import Any

from .config import SCHOLAR_ID_PATTERN
from .storage import CURRENT_RELEASE_POINTER, get_state_layout

DIST_DIRNAME = "dist"
REQUIRED_DIST_FILENAMES = ("citation.json", "all.svg")
_LOGGER = logging.getLogger("citation_badge.service")


def staged_dist_path(staged_run_dir: str) -> str:
    """Return the canonical dist directory for a staged worker run."""

    return os.path.join(os.path.abspath(os.fspath(staged_run_dir)), DIST_DIRNAME)


def _has_valid_artifact_dir(directory: str, *, require_success: bool = False) -> bool:
    if not os.path.isdir(directory):
        return False

    for filename in REQUIRED_DIST_FILENAMES:
        if not os.path.isfile(os.path.join(directory, filename)):
            return False

    citation_json_path = os.path.join(directory, "citation.json")
    try:
        with open(citation_json_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return False

    if not isinstance(payload, dict):
        return False

    if require_success:
        google_scholar = payload.get("google_scholar")
        if (
            not isinstance(google_scholar, dict)
            or str(google_scholar.get("status", "")).strip().lower() != "success"
        ):
            return False

    return True


def _has_any_root_artifact(dist_dir: str) -> bool:
    return any(
        os.path.lexists(os.path.join(dist_dir, filename))
        for filename in REQUIRED_DIST_FILENAMES
    )


def _has_valid_profile_dir(dist_dir: str) -> bool:
    try:
        entries = list(os.scandir(dist_dir))
    except OSError:
        return False

    for entry in entries:
        if not SCHOLAR_ID_PATTERN.fullmatch(entry.name):
            continue
        if not entry.is_dir(follow_symlinks=False):
            continue
        if _has_valid_artifact_dir(entry.path, require_success=True):
            return True
    return False


def validate_staged_release(staged_run_dir: str) -> bool:
    """Return True only when the staged run contains promotable public artifacts."""

    dist_dir = staged_dist_path(staged_run_dir)
    if not os.path.isdir(dist_dir):
        return False

    if _has_valid_artifact_dir(dist_dir):
        return True

    if _has_any_root_artifact(dist_dir):
        return False

    return _has_valid_profile_dir(dist_dir)


def _resolve_run_id(staged_run_dir: str) -> str:
    run_id = os.path.basename(
        os.path.normpath(os.path.abspath(os.fspath(staged_run_dir)))
    )
    if not run_id:
        raise ValueError("Unable to derive a release run id from staged_run_dir")
    return run_id


def _copy_release(staged_run_dir: str, release_dir: str) -> str:
    staged_dist_dir = staged_dist_path(staged_run_dir)
    releases_dir = os.path.dirname(release_dir)
    temp_release_dir = tempfile.mkdtemp(
        dir=releases_dir,
        prefix=f".{os.path.basename(release_dir)}.",
        suffix=".tmp",
    )

    try:
        shutil.copytree(staged_dist_dir, os.path.join(temp_release_dir, DIST_DIRNAME))
        os.replace(temp_release_dir, release_dir)
    except Exception:
        shutil.rmtree(temp_release_dir, ignore_errors=True)
        raise

    return release_dir


def _ensure_switchable_current_pointer(current_pointer: str) -> None:
    if os.path.isdir(current_pointer) and not os.path.islink(current_pointer):
        raise RuntimeError(
            f"Current release pointer must not be a directory: {current_pointer}"
        )


def _atomic_switch_current(current_pointer: str, release_dir: str) -> None:
    state_dir = os.path.dirname(current_pointer)
    relative_release_target = os.path.relpath(release_dir, start=state_dir)
    temp_pointer = os.path.join(
        state_dir,
        f".{CURRENT_RELEASE_POINTER}.{uuid.uuid4().hex}.tmp",
    )

    _ensure_switchable_current_pointer(current_pointer)

    try:
        os.symlink(relative_release_target, temp_pointer)
        os.replace(temp_pointer, current_pointer)
    except Exception:
        if os.path.lexists(temp_pointer):
            os.unlink(temp_pointer)
        raise


def _is_managed_release(releases_dir: str, release_dir: str) -> bool:
    resolved_releases_dir = os.path.realpath(os.fspath(releases_dir))
    resolved_release_dir = os.path.realpath(os.fspath(release_dir))
    if resolved_release_dir == resolved_releases_dir:
        return False
    try:
        return (
            os.path.commonpath([resolved_releases_dir, resolved_release_dir])
            == resolved_releases_dir
        )
    except ValueError:
        return False


def _delete_previous_release(
    layout: Any, previous_release_dir: str | None, release_dir: str
) -> None:
    if previous_release_dir is None:
        return
    if os.path.realpath(previous_release_dir) == os.path.realpath(release_dir):
        return
    if not _is_managed_release(layout.releases_dir, previous_release_dir):
        _LOGGER.warning(
            "skipping deletion of unmanaged previous release: %s",
            previous_release_dir,
        )
        return
    if not os.path.exists(previous_release_dir):
        return

    try:
        shutil.rmtree(previous_release_dir)
    except OSError as error:
        _LOGGER.warning(
            "failed to delete previous release: previous_release=%s error=%s",
            previous_release_dir,
            error,
        )


def promote_release(state_dir: str, staged_run_dir: str) -> str:
    """Promote a validated staged run into the public current release pointer."""

    layout = get_state_layout(state_dir)
    previous_release_dir = current_release_path(state_dir)
    os.makedirs(layout.state_dir, exist_ok=True)
    os.makedirs(layout.releases_dir, exist_ok=True)

    if not validate_staged_release(staged_run_dir):
        raise ValueError(
            "Staged release is incomplete; expected valid root artifacts or a complete profile directory"
        )

    run_id = _resolve_run_id(staged_run_dir)
    release_dir = os.path.join(layout.releases_dir, run_id)
    if os.path.exists(release_dir):
        raise FileExistsError(f"Release already exists for run id '{run_id}'")

    _ensure_switchable_current_pointer(layout.current_pointer)
    _copy_release(staged_run_dir, release_dir)
    try:
        _atomic_switch_current(layout.current_pointer, release_dir)
    except Exception:
        active_release = current_release_path(state_dir)
        if active_release is None or os.path.realpath(
            active_release
        ) != os.path.realpath(release_dir):
            shutil.rmtree(release_dir, ignore_errors=True)
        raise
    _delete_previous_release(layout, previous_release_dir, release_dir)
    return release_dir


def current_release_path(state_dir: str) -> str | None:
    """Resolve the currently published release directory, if any."""

    current_pointer = get_state_layout(state_dir).current_pointer
    if not os.path.lexists(current_pointer):
        return None

    if os.path.islink(current_pointer):
        resolved_release = os.path.realpath(current_pointer)
    elif os.path.isdir(current_pointer):
        resolved_release = os.path.abspath(current_pointer)
    else:
        return None

    if not os.path.isdir(resolved_release):
        return None

    return resolved_release


__all__ = [
    "current_release_path",
    "promote_release",
    "staged_dist_path",
    "validate_staged_release",
]
