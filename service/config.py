"""Configuration helpers for the self-hosted service."""

from __future__ import annotations

import os
import re
from typing import Any

SCHOLAR_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")

DEFAULT_APP_HOST = "0.0.0.0"
DEFAULT_APP_PORT = 8000
DEFAULT_STATE_DIR = "/data"
DEFAULT_CRON_SCHEDULE = "0 * * * *"
DEFAULT_TIMEZONE = "UTC"
DEFAULT_REFRESH_ON_STARTUP = True
DEFAULT_PROFILE_TIMEOUT_SECONDS = 180
DEFAULT_PROFILE_OVERHEAD_SECONDS = 30
DEFAULT_BADGE_BUDGET_SECONDS = 300
DEFAULT_WORKER_BASE_OVERHEAD_SECONDS = 60
DEFAULT_WORKER_TIMEOUT_SECONDS = (
    DEFAULT_PROFILE_TIMEOUT_SECONDS
    + DEFAULT_PROFILE_OVERHEAD_SECONDS
    + DEFAULT_BADGE_BUDGET_SECONDS
    + DEFAULT_WORKER_BASE_OVERHEAD_SECONDS
)


def _get_env_str(name: str, default: str) -> str:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value or default


def _get_env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default

    value = value.strip()
    if not value:
        return default

    try:
        return int(value)
    except ValueError:
        return default


def _get_env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default

    normalized = value.strip().lower()
    if not normalized:
        return default

    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _get_env_optional_str(name: str) -> str:
    value = os.getenv(name)
    if value is None:
        return ""
    return value.strip()


def parse_scholar_ids(raw: str) -> list[str]:
    """Parse comma-separated Scholar IDs using the same rules as main.py."""

    scholar_ids: list[str] = []
    seen: set[str] = set()
    for scholar_id in raw.split(","):
        scholar_id = scholar_id.strip()
        if not scholar_id:
            continue
        if not SCHOLAR_ID_PATTERN.fullmatch(scholar_id):
            raise ValueError(
                f"Invalid Google Scholar ID {scholar_id!r}: must match {SCHOLAR_ID_PATTERN.pattern}"
            )
        if scholar_id in seen:
            continue
        scholar_ids.append(scholar_id)
        seen.add(scholar_id)
    return scholar_ids


def default_worker_timeout_seconds(scholar: str) -> int:
    """Compute a worker timeout budget that covers every configured profile."""

    profile_count = max(1, len(parse_scholar_ids(scholar)))
    return (
        profile_count
        * (DEFAULT_PROFILE_TIMEOUT_SECONDS + DEFAULT_PROFILE_OVERHEAD_SECONDS)
        + DEFAULT_BADGE_BUDGET_SECONDS
        + DEFAULT_WORKER_BASE_OVERHEAD_SECONDS
    )


class Settings:
    """Env-backed runtime settings with frozen task-one defaults."""

    def __init__(self) -> None:
        self.app_host = _get_env_str("APP_HOST", DEFAULT_APP_HOST)
        self.app_port = _get_env_int("APP_PORT", DEFAULT_APP_PORT)
        self.state_dir = _get_env_str("STATE_DIR", DEFAULT_STATE_DIR)
        self.scholar = _get_env_optional_str("SCHOLAR")
        parse_scholar_ids(self.scholar)
        self.peer_review = _get_env_optional_str("PEER_REVIEW")
        self.cron_schedule = _get_env_str("CRON_SCHEDULE", DEFAULT_CRON_SCHEDULE)
        self.timezone = _get_env_str("TIMEZONE", DEFAULT_TIMEZONE)
        self.refresh_on_startup = _get_env_bool(
            "REFRESH_ON_STARTUP",
            DEFAULT_REFRESH_ON_STARTUP,
        )
        self.worker_timeout_seconds = _get_env_int(
            "WORKER_TIMEOUT_SECONDS",
            default_worker_timeout_seconds(self.scholar),
        )

    @property
    def scholar_ids(self) -> list[str]:
        return parse_scholar_ids(self.scholar)

    @property
    def peer_review_enabled(self) -> bool:
        return bool(self.peer_review)

    def model_dump(self) -> dict[str, Any]:
        return {
            "app_host": self.app_host,
            "app_port": self.app_port,
            "state_dir": self.state_dir,
            "cron_schedule": self.cron_schedule,
            "timezone": self.timezone,
            "refresh_on_startup": self.refresh_on_startup,
            "worker_timeout_seconds": self.worker_timeout_seconds,
            "peer_review_configured": bool(self.peer_review),
        }
