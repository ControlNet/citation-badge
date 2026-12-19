"""HTTP server skeleton for the self-hosted citation service."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
import json
import logging
import os
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
from types import FrameType, ModuleType
from typing import Any, cast
from urllib.parse import urlsplit

from service.config import Settings
from service.promote import (
    current_release_path,
    promote_release,
    validate_staged_release,
)
from service.scheduler import create_service_scheduler
from service.worker import (
    PYTHON_EXECUTABLE,
    WorkerShutdownError,
    build_worker_argv,
    google_scholar_failure_result,
    run_worker_subprocess,
    terminate_worker_process,
    web_of_science_failure_result,
)


JSON_COMPATIBILITY_PATH = "/citation.json"
SVG_CONTENT_TYPE = "image/svg+xml"
_SCHOLAR_ID_SEGMENT = re.compile(r"^[A-Za-z0-9_-]+$")
_SVG_FILENAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*\.svg$")
_STAGED_REFRESH_PREFIX = ".staged-refresh-"
_SHUTDOWN_WAIT_SECONDS = 12
_WORKER_SCRIPT_PATH = "/app/main.py"
_LOGGER = logging.getLogger("citation_badge.service")


def _configure_runtime_logging() -> None:
    if _LOGGER.handlers:
        return

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
    )
    _LOGGER.addHandler(handler)
    _LOGGER.setLevel(logging.INFO)
    _LOGGER.propagate = False


def _storage_module() -> ModuleType:
    return import_module("service.storage")


def _timestamp_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _last_success_at(previous: Mapping[str, Any] | None) -> str | None:
    if not isinstance(previous, Mapping):
        return None

    value = previous.get("last_success_at")
    if not isinstance(value, str):
        return None

    value = value.strip()
    return value or None


def _disabled_source_state(previous: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        "enabled": False,
        "status": "disabled",
        "last_attempt_at": None,
        "last_success_at": _last_success_at(previous),
        "last_error": None,
    }


def _running_source_state(
    previous: Mapping[str, Any] | None,
    attempted_at: str,
) -> dict[str, Any]:
    return {
        "enabled": True,
        "status": "running",
        "last_attempt_at": attempted_at,
        "last_success_at": _last_success_at(previous),
        "last_error": None,
    }


def _successful_source_state(
    attempted_at: str,
    finished_at: str,
) -> dict[str, Any]:
    return {
        "enabled": True,
        "status": "success",
        "last_attempt_at": attempted_at,
        "last_success_at": finished_at,
        "last_error": None,
    }


def _source_payload(
    citation_payload: Mapping[str, Any] | None,
    source_name: str,
) -> Mapping[str, Any] | None:
    if not isinstance(citation_payload, Mapping):
        return None

    source_payload = citation_payload.get(source_name)
    if not isinstance(source_payload, Mapping):
        return None
    return source_payload


def _source_succeeded(
    citation_payload: Mapping[str, Any] | None,
    source_name: str,
) -> bool:
    source_payload = _source_payload(citation_payload, source_name)
    if source_payload is None:
        return False
    return str(source_payload.get("status", "")).strip().lower() == "success"


def _source_error(
    citation_payload: Mapping[str, Any] | None,
    source_name: str,
    fallback_error: str,
) -> str:
    source_payload = _source_payload(citation_payload, source_name)
    if source_payload is None:
        return fallback_error

    value = source_payload.get("error")
    if isinstance(value, str) and value.strip():
        return value.strip()

    status = str(source_payload.get("status", "")).strip().lower()
    if status and status not in {"success", "skipped"}:
        return f"{source_name} refresh ended with status '{status}'"
    return fallback_error


def _worker_failure_message(
    error: BaseException,
    completed: subprocess.CompletedProcess[str] | None = None,
) -> str:
    if isinstance(error, WorkerShutdownError):
        return str(error)
    if isinstance(error, subprocess.TimeoutExpired):
        return f"Worker timed out after {int(error.timeout)} seconds"
    if isinstance(error, subprocess.CalledProcessError):
        return str(error)

    if completed is not None and completed.returncode != 0:
        stderr = completed.stderr.strip()
        stdout = completed.stdout.strip()
        if stderr:
            return stderr.splitlines()[-1]
        if stdout:
            return stdout.splitlines()[-1]
        return f"Worker exited with code {completed.returncode}"

    message = str(error).strip()
    return message or error.__class__.__name__


def _default_worker_script_path() -> str:
    if os.path.isfile(_WORKER_SCRIPT_PATH):
        return _WORKER_SCRIPT_PATH
    return os.path.join(os.path.dirname(os.path.dirname(__file__)), "main.py")


@dataclass(frozen=True)
class _CitationSnapshot:
    exists: bool
    generated_at: str | None
    payload: Mapping[str, Any] | None
    fingerprint: tuple[bytes, int, int] | None


@dataclass(frozen=True)
class _DistSnapshot:
    root: _CitationSnapshot
    review_fingerprint: tuple[bytes, int, int] | None
    profiles: dict[str, _CitationSnapshot]


@dataclass(frozen=True)
class _RefreshEvaluation:
    should_promote: bool
    google_scholar_fresh: bool
    google_scholar_error: str
    peer_review_fresh: bool
    peer_review_error: str


def _file_fingerprint(path: str) -> tuple[bytes, int, int] | None:
    try:
        stat_result = os.stat(path)
        with open(path, "rb") as handle:
            digest = hashlib.sha256(handle.read()).digest()
    except OSError:
        return None
    return (digest, stat_result.st_ino, stat_result.st_mtime_ns)


def _read_citation_snapshot(path: str) -> _CitationSnapshot:
    fingerprint = _file_fingerprint(path)
    if fingerprint is None:
        return _CitationSnapshot(
            exists=False,
            generated_at=None,
            payload=None,
            fingerprint=None,
        )

    try:
        payload = _storage_module().load_json_file(path)
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        payload = None

    if not isinstance(payload, Mapping):
        return _CitationSnapshot(
            exists=True,
            generated_at=None,
            payload=None,
            fingerprint=fingerprint,
        )

    raw_generated_at = payload.get("generated_at")
    generated_at = (
        raw_generated_at.strip()
        if isinstance(raw_generated_at, str) and raw_generated_at.strip()
        else None
    )
    return _CitationSnapshot(
        exists=True,
        generated_at=generated_at,
        payload=payload,
        fingerprint=fingerprint,
    )


def _snapshot_dist(dist_dir: str, scholar_ids: list[str]) -> _DistSnapshot:
    return _DistSnapshot(
        root=_read_citation_snapshot(os.path.join(dist_dir, "citation.json")),
        review_fingerprint=_file_fingerprint(os.path.join(dist_dir, "review.svg")),
        profiles={
            scholar_id: _read_citation_snapshot(
                os.path.join(dist_dir, scholar_id, "citation.json")
            )
            for scholar_id in scholar_ids
        },
    )


def _parse_worker_stdout(
    stdout: str,
    scholar_ids: list[str],
) -> tuple[dict[str, str], dict[str, list[str]], str | None, bool]:
    profile_errors: dict[str, str] = {}
    badge_errors: dict[str, list[str]] = {}
    peer_review_error: str | None = None
    peer_review_generated = False

    peer_error_prefix = "An error occurred during peer review processing: "
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "Review badge generated":
            peer_review_generated = True
            continue
        if line.startswith(peer_error_prefix):
            peer_review_error = (
                line[len(peer_error_prefix) :].strip() or "Peer review refresh failed"
            )
            continue

        for scholar_id in scholar_ids:
            skip_suffix = f", skip google scholar badges for {scholar_id}"
            if line.endswith(skip_suffix):
                reason = line[: -len(skip_suffix)].strip()
                profile_errors[scholar_id] = (
                    reason or f"Google Scholar refresh failed for {scholar_id}"
                )
                break

            unexpected_prefix = (
                f"An unexpected error occurred with Google Scholar profile {scholar_id}: "
            )
            if line.startswith(unexpected_prefix):
                reason = line[len(unexpected_prefix) :].strip()
                profile_errors[scholar_id] = (
                    reason or f"Google Scholar refresh failed for {scholar_id}"
                )
                break

            badge_marker = f" for {scholar_id}: "
            if line.startswith("Failed to generate badge ") and badge_marker in line:
                badge_errors.setdefault(scholar_id, []).append(line)
                break

    return profile_errors, badge_errors, peer_review_error, peer_review_generated


class ServiceRuntime:
    """Own refresh execution, staged promotion, and worker shutdown wiring."""

    def __init__(
        self,
        *,
        settings: Settings,
        state_layout: Any,
        worker_python_executable: str = PYTHON_EXECUTABLE,
        worker_script_path: str | None = None,
        status_lock: threading.Lock | None = None,
    ) -> None:
        self.settings = settings
        self.state_layout = state_layout
        self.worker_python_executable = worker_python_executable
        self.worker_script_path = worker_script_path or _default_worker_script_path()
        self.status_lock = status_lock or threading.Lock()
        self._shutdown_requested = threading.Event()
        self._refresh_idle = threading.Event()
        self._refresh_idle.set()
        self._active_worker_lock = threading.Lock()
        self._active_worker_process: subprocess.Popen[str] | None = None
        self._active_worker_stop_event: threading.Event | None = None
        self._active_staged_run_dir: str | None = None

    def cleanup_orphaned_staging_dirs(self) -> None:
        state_dir = self.state_layout.state_dir
        if not os.path.isdir(state_dir):
            return
        with self._active_worker_lock:
            active_dir = (
                os.path.realpath(self._active_staged_run_dir)
                if self._active_staged_run_dir is not None
                else None
            )
        try:
            entries = list(os.scandir(state_dir))
        except OSError:
            return
        for entry in entries:
            if not entry.name.startswith(_STAGED_REFRESH_PREFIX):
                continue
            if active_dir is not None and os.path.realpath(entry.path) == active_dir:
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)

    def synchronize_status(self) -> dict[str, Any]:
        self.cleanup_orphaned_staging_dirs()
        with self.status_lock:
            payload = self._load_status()
            payload["schedule"]["running"] = False
            payload["storage"]["current_release"] = current_release_path(
                self.settings.state_dir
            )
            payload["storage"]["has_data"] = (
                payload["storage"]["current_release"] is not None
            )

            google_scholar = payload["sources"]["google_scholar"]
            google_scholar["enabled"] = True
            if google_scholar.get("status") in {"disabled", "running"}:
                google_scholar["status"] = (
                    "stale"
                    if _last_success_at(google_scholar)
                    else "never_succeeded"
                )

            if self.settings.peer_review_enabled:
                web_of_science = payload["sources"]["web_of_science"]
                web_of_science["enabled"] = True
                if web_of_science.get("status") in {"disabled", "running"}:
                    web_of_science["status"] = (
                        "stale"
                        if _last_success_at(web_of_science)
                        else "never_succeeded"
                    )
            else:
                payload["sources"]["web_of_science"] = _disabled_source_state(
                    payload["sources"]["web_of_science"]
                )

            if payload["service"].get("status") in {"running", "stopping"}:
                payload["service"]["status"] = (
                    "ready" if payload["storage"]["has_data"] else "idle"
                )
            elif (
                payload["storage"]["has_data"]
                and payload["service"].get("status") == "idle"
            ):
                payload["service"]["status"] = "ready"
            elif not payload["storage"]["has_data"] and payload["service"].get(
                "status"
            ) in {"ready", "stale"}:
                payload["service"]["status"] = "idle"

            payload = self._save_status(payload)
        _LOGGER.info(
            "service status synchronized: service_status=%s has_data=%s current_release=%s",
            payload["service"].get("status"),
            payload["storage"].get("has_data"),
            payload["storage"].get("current_release"),
        )
        return payload

    def refresh(self, trigger_reason: str) -> None:
        with self._active_worker_lock:
            if self._shutdown_requested.is_set():
                _LOGGER.info(
                    "refresh skipped: trigger=%s reason=shutdown_requested",
                    trigger_reason,
                )
                return
            self._refresh_idle.clear()

        try:
            self._execute_refresh(trigger_reason)
        finally:
            self._refresh_idle.set()

    def _execute_refresh(self, trigger_reason: str) -> None:
        attempted_at = _timestamp_now()
        previous_status = self._begin_running_status(attempted_at)
        _LOGGER.info(
            "refresh started: trigger=%s attempted_at=%s state_dir=%s",
            trigger_reason,
            attempted_at,
            self.settings.state_dir,
        )

        scholar_ids = self.settings.scholar_ids
        if not scholar_ids:
            finished_at = _timestamp_now()
            service_status = self._failure_service_status()
            _LOGGER.warning(
                "refresh aborted: trigger=%s reason=missing_SCHOLAR",
                trigger_reason,
            )
            self._write_terminal_status(
                service_status=service_status,
                previous_status=previous_status,
                attempted_at=attempted_at,
                finished_at=finished_at,
                citation_payload=None,
                fallback_error="SCHOLAR must be configured",
            )
            return

        staged_run_dir = tempfile.mkdtemp(
            dir=self.state_layout.state_dir,
            prefix=_STAGED_REFRESH_PREFIX,
        )
        with self._active_worker_lock:
            self._active_staged_run_dir = staged_run_dir
        completed: subprocess.CompletedProcess[str] | None = None

        try:
            staged_dist_dir = os.path.join(staged_run_dir, "dist")
            self._seed_staged_dist(staged_dist_dir)
            pre_snapshot = _snapshot_dist(staged_dist_dir, scholar_ids)

            if self._shutdown_requested.is_set():
                raise WorkerShutdownError()

            worker_stop_event = threading.Event()
            argv = build_worker_argv(
                scholar=self.settings.scholar,
                python_executable=self.worker_python_executable,
                script_path=self.worker_script_path,
            )
            _LOGGER.info(
                "worker starting: trigger=%s staged_run_dir=%s "
                "scholar_configured=%s peer_review_enabled=%s",
                trigger_reason,
                staged_run_dir,
                bool(self.settings.scholar),
                self.settings.peer_review_enabled,
            )
            completed = run_worker_subprocess(
                argv,
                working_directory=staged_run_dir,
                timeout_seconds=self.settings.worker_timeout_seconds,
                started_callback=lambda process: self._set_active_worker(
                    process,
                    worker_stop_event,
                ),
                stop_event=worker_stop_event,
            )
            _LOGGER.info(
                "worker finished: trigger=%s returncode=%s stdout_bytes=%s stderr_bytes=%s",
                trigger_reason,
                completed.returncode,
                len(completed.stdout.encode("utf-8")),
                len(completed.stderr.encode("utf-8")),
            )

            if self._shutdown_requested.is_set():
                raise WorkerShutdownError(
                    stdout=completed.stdout,
                    stderr=completed.stderr,
                    returncode=completed.returncode,
                )
            if completed.returncode != 0:
                raise RuntimeError(_worker_failure_message(RuntimeError(), completed))
            if not validate_staged_release(staged_run_dir):
                raise ValueError(
                    "Staged release is incomplete; expected valid root artifacts or a complete profile directory"
                )

            post_snapshot = _snapshot_dist(staged_dist_dir, scholar_ids)
            evaluation = self._evaluate_refresh_run(
                scholar_ids=scholar_ids,
                pre_snapshot=pre_snapshot,
                post_snapshot=post_snapshot,
                stdout=completed.stdout,
            )
            if evaluation.should_promote:
                promote_release(self.settings.state_dir, staged_run_dir)
                _LOGGER.info(
                    "promotion completed: trigger=%s staged_run_dir=%s current_release=%s",
                    trigger_reason,
                    staged_run_dir,
                    current_release_path(self.settings.state_dir),
                )
            else:
                _LOGGER.warning(
                    "promotion skipped: trigger=%s reason=no_fresh_source_updates",
                    trigger_reason,
                )

            service_status = (
                "ready"
                if evaluation.google_scholar_fresh and evaluation.peer_review_fresh
                else self._failure_service_status()
            )
            self._write_evaluated_terminal_status(
                service_status=service_status,
                previous_status=previous_status,
                attempted_at=attempted_at,
                finished_at=_timestamp_now(),
                evaluation=evaluation,
            )
            _LOGGER.info(
                "refresh completed: trigger=%s service_status=%s",
                trigger_reason,
                service_status,
            )
        except Exception as error:
            failure_message = _worker_failure_message(error, completed)
            service_status = (
                "stopping"
                if isinstance(error, WorkerShutdownError)
                else self._failure_service_status()
            )
            try:
                self._write_terminal_status(
                    service_status=service_status,
                    previous_status=previous_status,
                    attempted_at=attempted_at,
                    finished_at=_timestamp_now(),
                    citation_payload=None,
                    fallback_error=failure_message,
                )
            except Exception as status_error:
                if not isinstance(error, WorkerShutdownError):
                    raise
                _LOGGER.warning(
                    "failed to persist shutdown status: trigger=%s error=%s",
                    trigger_reason,
                    status_error,
                )
            _LOGGER.warning(
                "refresh failed: trigger=%s service_status=%s error=%s",
                trigger_reason,
                service_status,
                failure_message,
            )
        finally:
            self._clear_active_worker()
            shutil.rmtree(staged_run_dir, ignore_errors=True)
            with self._active_worker_lock:
                self._active_staged_run_dir = None
            _LOGGER.info(
                "refresh finished: trigger=%s cleaned_staged_run_dir=%s",
                trigger_reason,
                staged_run_dir,
            )

    def shutdown_worker(self) -> None:
        with self._active_worker_lock:
            self._shutdown_requested.set()
            stop_event = self._active_worker_stop_event
            process = self._active_worker_process

        try:
            with self.status_lock:
                payload = self._load_status()
                payload["service"]["status"] = "stopping"
                self._save_status(payload)
        except Exception as error:
            _LOGGER.warning(
                "failed to persist stopping status during shutdown: error=%s",
                error,
            )
        finally:
            _LOGGER.info(
                "worker shutdown requested: active_worker=%s",
                process is not None and process.poll() is None,
            )

            if stop_event is not None:
                stop_event.set()
            if process is not None and process.poll() is None:
                terminate_worker_process(process)

            self._refresh_idle.wait(timeout=_SHUTDOWN_WAIT_SECONDS)

    def _seed_staged_dist(self, staged_dist_dir: str) -> None:
        previous_release_dir = current_release_path(self.settings.state_dir)
        if previous_release_dir is None:
            return
        previous_dist_dir = os.path.join(previous_release_dir, "dist")
        if not os.path.isdir(previous_dist_dir):
            return
        shutil.copytree(
            previous_dist_dir,
            staged_dist_dir,
            ignore=shutil.ignore_patterns(".staging", ".git"),
        )

    def _evaluate_refresh_run(
        self,
        *,
        scholar_ids: list[str],
        pre_snapshot: _DistSnapshot,
        post_snapshot: _DistSnapshot,
        stdout: str,
    ) -> _RefreshEvaluation:
        (
            profile_errors,
            badge_errors,
            peer_review_stdout_error,
            peer_review_generated,
        ) = _parse_worker_stdout(stdout, scholar_ids)

        any_profile_refreshed = False
        gs_errors: list[str] = []

        for scholar_id in scholar_ids:
            pre_profile = pre_snapshot.profiles[scholar_id]
            post_profile = post_snapshot.profiles[scholar_id]
            if (
                len(scholar_ids) == 1
                and not pre_profile.exists
                and not post_profile.exists
            ):
                pre_profile = pre_snapshot.root
                post_profile = post_snapshot.root

            if scholar_id in profile_errors:
                gs_errors.append(f"{scholar_id}: {profile_errors[scholar_id]}")
                continue

            if not _source_succeeded(post_profile.payload, "google_scholar"):
                error = _source_error(
                    post_profile.payload,
                    "google_scholar",
                    "Google Scholar refresh failed",
                )
                gs_errors.append(f"{scholar_id}: {error}")
                continue

            if not pre_profile.exists:
                refreshed = True
            elif (
                pre_profile.generated_at is not None
                and post_profile.generated_at is not None
            ):
                refreshed = post_profile.generated_at != pre_profile.generated_at
            else:
                refreshed = post_profile.fingerprint != pre_profile.fingerprint

            if not refreshed:
                gs_errors.append(
                    f"{scholar_id}: previous data preserved (not refreshed)"
                )
                continue

            any_profile_refreshed = True
            if scholar_id in badge_errors:
                gs_errors.append(f"{scholar_id}: {'; '.join(badge_errors[scholar_id])}")

        google_scholar_fresh = not gs_errors
        google_scholar_error = "; ".join(gs_errors)

        peer_review_refreshed = False
        peer_review_fresh = True
        peer_review_error = ""
        if self.settings.peer_review_enabled:
            if peer_review_stdout_error is not None:
                peer_review_fresh = False
                peer_review_error = peer_review_stdout_error
            elif peer_review_generated:
                peer_review_refreshed = True
                peer_review_fresh = True
            elif not _source_succeeded(post_snapshot.root.payload, "web_of_science"):
                peer_review_fresh = False
                peer_review_error = _source_error(
                    post_snapshot.root.payload,
                    "web_of_science",
                    "Peer review refresh failed",
                )
            elif not _source_succeeded(pre_snapshot.root.payload, "web_of_science"):
                peer_review_refreshed = True
                peer_review_fresh = True
            elif (
                post_snapshot.review_fingerprint != pre_snapshot.review_fingerprint
                or _source_payload(post_snapshot.root.payload, "web_of_science")
                != _source_payload(pre_snapshot.root.payload, "web_of_science")
            ):
                peer_review_refreshed = True
                peer_review_fresh = True
            elif any_profile_refreshed:
                peer_review_refreshed = True
                peer_review_fresh = True
            else:
                peer_review_fresh = False
                peer_review_error = "Peer review was not refreshed (previous data preserved)"

        return _RefreshEvaluation(
            should_promote=any_profile_refreshed or peer_review_refreshed,
            google_scholar_fresh=google_scholar_fresh,
            google_scholar_error=google_scholar_error,
            peer_review_fresh=peer_review_fresh,
            peer_review_error=peer_review_error,
        )

    def _write_evaluated_terminal_status(
        self,
        *,
        service_status: str,
        previous_status: Mapping[str, Any],
        attempted_at: str,
        finished_at: str,
        evaluation: _RefreshEvaluation,
    ) -> dict[str, Any]:
        with self.status_lock:
            payload = self._load_status()
            payload["service"]["status"] = service_status
            previous_gs = previous_status.get("sources", {}).get("google_scholar")
            if evaluation.google_scholar_fresh:
                payload["sources"]["google_scholar"] = _successful_source_state(
                    attempted_at, finished_at
                )
            else:
                payload["sources"]["google_scholar"] = google_scholar_failure_result(
                    evaluation.google_scholar_error
                    or "Google Scholar refresh incomplete",
                    attempted_at=attempted_at,
                    previous=previous_gs,
                )

            previous_wos = previous_status.get("sources", {}).get("web_of_science")
            if not self.settings.peer_review_enabled:
                payload["sources"]["web_of_science"] = _disabled_source_state(
                    previous_wos
                )
            elif evaluation.peer_review_fresh:
                payload["sources"]["web_of_science"] = _successful_source_state(
                    attempted_at, finished_at
                )
            else:
                payload["sources"]["web_of_science"] = web_of_science_failure_result(
                    evaluation.peer_review_error or "Peer review refresh failed",
                    attempted_at=attempted_at,
                    previous=previous_wos,
                    enable_wos=True,
                )
            return self._save_status(payload)

    def _failure_service_status(self) -> str:
        return "stale" if current_release_path(self.settings.state_dir) else "failed"

    def _load_status(self) -> dict[str, Any]:
        return _storage_module().safe_load_status(
            self.state_layout.status_file,
            settings=self.settings,
        )

    def _save_status(self, payload: dict[str, Any]) -> dict[str, Any]:
        payload["storage"]["current_release"] = current_release_path(
            self.settings.state_dir
        )
        payload["storage"]["has_data"] = (
            payload["storage"]["current_release"] is not None
        )
        return _storage_module().save_status(
            self.state_layout.status_file,
            payload,
            settings=self.settings,
        )

    def _begin_running_status(self, attempted_at: str) -> dict[str, Any]:
        with self.status_lock:
            previous_status = self._load_status()
            payload = deepcopy(previous_status)
            payload["service"]["status"] = "running"
            payload["sources"]["google_scholar"] = _running_source_state(
                previous_status.get("sources", {}).get("google_scholar"),
                attempted_at,
            )
            if self.settings.peer_review_enabled:
                payload["sources"]["web_of_science"] = _running_source_state(
                    previous_status.get("sources", {}).get("web_of_science"),
                    attempted_at,
                )
            else:
                payload["sources"]["web_of_science"] = _disabled_source_state(
                    previous_status.get("sources", {}).get("web_of_science")
                )
            self._save_status(payload)
            return previous_status

    def _write_terminal_status(
        self,
        *,
        service_status: str,
        previous_status: Mapping[str, Any],
        attempted_at: str,
        finished_at: str,
        citation_payload: Mapping[str, Any] | None,
        fallback_error: str,
    ) -> dict[str, Any]:
        with self.status_lock:
            payload = self._load_status()
            payload["service"]["status"] = service_status
            payload["sources"]["google_scholar"] = self._google_scholar_status(
                previous_status=previous_status.get("sources", {}).get(
                    "google_scholar"
                ),
                attempted_at=attempted_at,
                finished_at=finished_at,
                citation_payload=citation_payload,
                fallback_error=fallback_error,
            )
            payload["sources"]["web_of_science"] = self._web_of_science_status(
                previous_status=previous_status.get("sources", {}).get(
                    "web_of_science"
                ),
                attempted_at=attempted_at,
                finished_at=finished_at,
                citation_payload=citation_payload,
                fallback_error=fallback_error,
            )
            return self._save_status(payload)

    def _google_scholar_status(
        self,
        *,
        previous_status: Mapping[str, Any] | None,
        attempted_at: str,
        finished_at: str,
        citation_payload: Mapping[str, Any] | None,
        fallback_error: str,
    ) -> dict[str, Any]:
        if _source_succeeded(citation_payload, "google_scholar"):
            return _successful_source_state(attempted_at, finished_at)

        return google_scholar_failure_result(
            _source_error(citation_payload, "google_scholar", fallback_error),
            attempted_at=attempted_at,
            previous=previous_status,
        )

    def _web_of_science_status(
        self,
        *,
        previous_status: Mapping[str, Any] | None,
        attempted_at: str,
        finished_at: str,
        citation_payload: Mapping[str, Any] | None,
        fallback_error: str,
    ) -> dict[str, Any]:
        if not self.settings.peer_review_enabled:
            return _disabled_source_state(previous_status)

        if _source_succeeded(citation_payload, "web_of_science"):
            return _successful_source_state(attempted_at, finished_at)

        return web_of_science_failure_result(
            _source_error(citation_payload, "web_of_science", fallback_error),
            attempted_at=attempted_at,
            previous=previous_status,
            enable_wos=True,
        )

    def _set_active_worker(
        self,
        process: subprocess.Popen[str],
        stop_event: threading.Event,
    ) -> None:
        with self._active_worker_lock:
            self._active_worker_process = process
            self._active_worker_stop_event = stop_event
            if self._shutdown_requested.is_set():
                stop_event.set()
                if process.poll() is None:
                    terminate_worker_process(process)

    def _clear_active_worker(self) -> None:
        with self._active_worker_lock:
            self._active_worker_process = None
            self._active_worker_stop_event = None


class CitationServiceHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server that owns runtime settings and state paths."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        settings: Settings,
        *,
        worker_python_executable: str = PYTHON_EXECUTABLE,
        worker_script_path: str | None = None,
    ) -> None:
        self.settings = settings
        self._background_services_stopped = False
        self.state_layout = _storage_module().ensure_state_layout(
            settings.state_dir,
            settings=settings,
        )
        self.runtime = ServiceRuntime(
            settings=settings,
            state_layout=self.state_layout,
            worker_python_executable=worker_python_executable,
            worker_script_path=worker_script_path,
        )
        self.scheduler = create_service_scheduler(
            settings=settings,
            status_path=self.state_layout.status_file,
            refresh=self.runtime.refresh,
            shutdown_callback=self.runtime.shutdown_worker,
            status_lock=self.runtime.status_lock,
        )
        super().__init__(
            (settings.app_host, settings.app_port),
            CitationServiceRequestHandler,
        )

    def start_background_services(self) -> None:
        _LOGGER.info(
            "service starting background services: host=%s port=%s state_dir=%s "
            "cron=%s timezone=%s refresh_on_startup=%s peer_review_enabled=%s",
            self.settings.app_host,
            self.settings.app_port,
            self.settings.state_dir,
            self.settings.cron_schedule,
            self.settings.timezone,
            self.settings.refresh_on_startup,
            self.settings.peer_review_enabled,
        )
        self.runtime.synchronize_status()
        self.scheduler.start()
        _LOGGER.info("service background services started")

    def stop_background_services(self) -> None:
        if self._background_services_stopped:
            return
        self._background_services_stopped = True
        _LOGGER.info("service stopping background services")
        self.scheduler.shutdown()
        _LOGGER.info("service background services stopped")

    def server_close(self) -> None:
        try:
            self.stop_background_services()
        finally:
            super().server_close()
        _LOGGER.info("service server closed")


def _parse_public_artifact_route(path: str) -> tuple[str, tuple[str, ...]] | None:
    """Match the public GitHub Pages layout limited to SVGs and citation.json."""

    if not path.startswith("/"):
        return None

    parts = path[1:].split("/")
    if len(parts) == 1:
        filename = parts[0]
        if filename == "citation.json":
            return ("json", (filename,))
        if _SVG_FILENAME.fullmatch(filename):
            return ("svg", (filename,))
        return None

    if len(parts) == 2:
        scholar_id, filename = parts
        if not _SCHOLAR_ID_SEGMENT.fullmatch(scholar_id):
            return None
        if filename == "citation.json":
            return ("json", (scholar_id, filename))
        if _SVG_FILENAME.fullmatch(filename):
            return ("svg", (scholar_id, filename))
        return None

    return None


class CitationServiceRequestHandler(BaseHTTPRequestHandler):
    """Serve the minimal self-hosted HTTP contract for task 3."""

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler naming
        self._dispatch_request(include_body=True)

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib handler naming
        self._dispatch_request(include_body=False)

    def _dispatch_request(self, *, include_body: bool) -> None:
        path = urlsplit(self.path).path
        if path == "/status":
            self._handle_status(include_body=include_body)
            return
        route = _parse_public_artifact_route(path)
        if route is not None:
            kind, relative_parts = route
            if kind == "json":
                self._handle_citation_json(relative_parts, include_body=include_body)
                return
            self._handle_svg(relative_parts, include_body=include_body)
            return
        self._respond_text(
            HTTPStatus.NOT_FOUND, "Not Found\n", include_body=include_body
        )

    def _service_server(self) -> CitationServiceHTTPServer:
        return cast(CitationServiceHTTPServer, self.server)

    def _handle_status(self, *, include_body: bool) -> None:
        server = self._service_server()
        payload = _storage_module().safe_load_status(
            server.state_layout.status_file,
            settings=server.settings,
        )
        self._respond_json(HTTPStatus.OK, payload, include_body=include_body)

    def _handle_citation_json(
        self,
        relative_parts: tuple[str, ...],
        *,
        include_body: bool,
    ) -> None:
        has_release, body = self._read_current_release_artifact(relative_parts)
        if not has_release or (
            relative_parts == ("citation.json",) and body is None
        ):
            self._respond_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "no_data", "message": "No successful refresh yet"},
                include_body=include_body,
            )
            return
        if body is None:
            self._respond_text(
                HTTPStatus.NOT_FOUND, "Not Found\n", include_body=include_body
            )
            return

        self._respond_bytes(
            HTTPStatus.OK,
            body,
            content_type="application/json; charset=utf-8",
            include_body=include_body,
        )

    def _handle_svg(
        self,
        relative_parts: tuple[str, ...],
        *,
        include_body: bool,
    ) -> None:
        _, body = self._read_current_release_artifact(relative_parts)
        if body is None:
            self._respond_text(
                HTTPStatus.NOT_FOUND, "Not Found\n", include_body=include_body
            )
            return

        self._respond_bytes(
            HTTPStatus.OK,
            body,
            content_type=SVG_CONTENT_TYPE,
            include_body=include_body,
        )

    def _resolve_release_artifact_path(
        self,
        release_dir: str,
        relative_parts: tuple[str, ...],
    ) -> str | None:
        dist_root = os.path.realpath(os.path.join(release_dir, "dist"))
        artifact_path = os.path.realpath(os.path.join(dist_root, *relative_parts))
        try:
            if (
                os.path.commonpath([dist_root, artifact_path]) != dist_root
                or artifact_path == dist_root
            ):
                return None
        except ValueError:
            return None
        return artifact_path

    def _read_current_release_artifact(
        self,
        relative_parts: tuple[str, ...],
    ) -> tuple[bool, bytes | None]:
        state_dir = self._service_server().settings.state_dir
        for _ in range(3):
            release_dir = current_release_path(state_dir)
            if release_dir is None:
                continue

            artifact_path = self._resolve_release_artifact_path(
                release_dir, relative_parts
            )
            if artifact_path is None:
                if current_release_path(state_dir) != release_dir:
                    continue
                return True, None

            try:
                with open(artifact_path, "rb") as handle:
                    return True, handle.read()
            except (FileNotFoundError, NotADirectoryError):
                if current_release_path(state_dir) != release_dir:
                    continue
                return True, None
            except IsADirectoryError:
                return True, None

        return current_release_path(state_dir) is not None, None

    def _respond_json(
        self,
        status: HTTPStatus,
        payload: Any,
        *,
        include_body: bool,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self._respond_bytes(
            status,
            body,
            content_type="application/json; charset=utf-8",
            include_body=include_body,
        )

    def _respond_text(
        self,
        status: HTTPStatus,
        message: str,
        *,
        include_body: bool,
    ) -> None:
        body = message.encode("utf-8")
        self._respond_bytes(
            status,
            body,
            content_type="text/plain; charset=utf-8",
            include_body=include_body,
        )

    def _respond_bytes(
        self,
        status: HTTPStatus,
        body: bytes,
        *,
        content_type: str,
        include_body: bool,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def create_server(
    settings: Settings | None = None,
    *,
    worker_python_executable: str = PYTHON_EXECUTABLE,
    worker_script_path: str | None = None,
) -> CitationServiceHTTPServer:
    """Build the service server with resolved runtime settings."""

    return CitationServiceHTTPServer(
        settings or Settings(),
        worker_python_executable=worker_python_executable,
        worker_script_path=worker_script_path,
    )


def _request_shutdown(server: CitationServiceHTTPServer) -> None:
    _LOGGER.info("service shutdown requested")
    try:
        server.stop_background_services()
    finally:
        server.shutdown()


def _install_signal_handlers(
    server: CitationServiceHTTPServer,
) -> dict[signal.Signals, Any]:
    handled_signals = (signal.SIGINT, signal.SIGTERM)
    previous_handlers = {signum: signal.getsignal(signum) for signum in handled_signals}
    shutdown_requested = threading.Event()

    def _handle_signal(signum: int, _: FrameType | None) -> None:
        if shutdown_requested.is_set():
            return
        shutdown_requested.set()
        _LOGGER.info("signal received: signum=%s", signum)
        threading.Thread(
            target=_request_shutdown,
            args=(server,),
            name=f"citation-service-shutdown-{signum}",
            daemon=True,
        ).start()

    for signum in handled_signals:
        signal.signal(signum, _handle_signal)

    return previous_handlers


def _restore_signal_handlers(previous_handlers: dict[signal.Signals, Any]) -> None:
    for signum, handler in previous_handlers.items():
        signal.signal(signum, handler)


def main() -> None:
    """Start the self-hosted HTTP service."""

    _configure_runtime_logging()
    server = create_server()
    _LOGGER.info("service process initialized")
    previous_handlers = _install_signal_handlers(server)
    server.start_background_services()
    try:
        _LOGGER.info(
            "service listening: http://%s:%s",
            server.settings.app_host,
            server.settings.app_port,
        )
        server.serve_forever()
    except KeyboardInterrupt:
        _LOGGER.info("keyboard interrupt received")
        pass
    finally:
        _restore_signal_handlers(previous_handlers)
        server.server_close()
        _LOGGER.info("service stopped")


if __name__ == "__main__":
    main()
