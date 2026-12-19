"""APScheduler-backed cron helpers for the self-hosted citation service."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import logging
import re
import threading
from typing import Any
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import SchedulerNotRunningError
from apscheduler.triggers.cron import CronTrigger


from .config import Settings
from .storage import safe_load_status, save_status

JOB_ID = "citation-refresh"
_UNSET = object()
_LOGGER = logging.getLogger("citation_badge.service")
_CRON_WEEKDAY_NAMES = {
    0: "sun",
    1: "mon",
    2: "tue",
    3: "wed",
    4: "thu",
    5: "fri",
    6: "sat",
    7: "sun",
}
_NUMERIC_WEEKDAY_PART = re.compile(
    r"^(?P<first>\d+)(?:-(?P<last>\d+))?(?:/(?P<step>\d+))?$"
)

RefreshCallback = Callable[[str], Any]
ShutdownCallback = Callable[[], Any]


class OverlapGuard:
    """A non-blocking lock used to skip overlapping refresh runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def acquire(self) -> bool:
        return self._lock.acquire(blocking=False)

    def release(self) -> None:
        if self._lock.locked():
            self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


def overlap_guard() -> OverlapGuard:
    """Build a fresh overlap guard using skip-on-contention semantics."""

    return OverlapGuard()


def _noop_refresh(_: str) -> None:
    return None


def _timestamp_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _serialize_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _translate_cron_day_of_week(day_of_week: str) -> str:
    """Translate standard cron numeric weekdays (0/7=Sun, 1=Mon) to APScheduler names."""

    translated: list[str] = []
    for part in day_of_week.split(","):
        match = _NUMERIC_WEEKDAY_PART.fullmatch(part)
        if match is None:
            translated.append(part)
            continue

        first = int(match.group("first"))
        last_raw = match.group("last")
        step_raw = match.group("step")

        if first not in _CRON_WEEKDAY_NAMES:
            raise ValueError(f"Invalid cron day-of-week value: {part!r}")

        if step_raw is not None:
            step = int(step_raw)
            if step <= 0:
                raise ValueError(f"Cron day-of-week step must be positive: {part!r}")
        else:
            step = 1

        if last_raw is None:
            if step_raw is None:
                translated.append(_CRON_WEEKDAY_NAMES[first])
                continue
            last = 7 if first == 7 else 6
        else:
            last = int(last_raw)
            if last not in _CRON_WEEKDAY_NAMES:
                raise ValueError(f"Invalid cron day-of-week value: {part!r}")
            if first > last:
                raise ValueError(
                    f"Cron day-of-week range start exceeds end: {part!r}"
                )

        seen_in_range: set[str] = set()
        for day in range(first, last + 1, step):
            name = _CRON_WEEKDAY_NAMES[day]
            if name not in seen_in_range:
                seen_in_range.add(name)
                translated.append(name)

    return ",".join(translated)


def _normalize_crontab(cron_schedule: str) -> str:
    fields = cron_schedule.split()
    if len(fields) != 5:
        return cron_schedule
    fields[4] = _translate_cron_day_of_week(fields[4])
    return " ".join(fields)


def build_scheduler(
    cron_schedule: str,
    timezone_name: str,
    job: Callable[[], Any] | None = None,
) -> BackgroundScheduler:
    """Create a scheduler with one cron job configured from the runtime settings."""

    scheduler = BackgroundScheduler(timezone=timezone_name, daemon=True)
    scheduler.add_job(
        job or (lambda: None),
        trigger=CronTrigger.from_crontab(
            _normalize_crontab(cron_schedule),
            timezone=timezone_name,
        ),
        id=JOB_ID,
        replace_existing=True,
        coalesce=False,
        max_instances=1,
    )
    return scheduler


class ServiceScheduler:
    """Own the APScheduler lifecycle and persisted schedule metadata."""

    def __init__(
        self,
        *,
        settings: Settings,
        status_path: str,
        refresh: RefreshCallback | None = None,
        shutdown_callback: ShutdownCallback | None = None,
        guard: OverlapGuard | None = None,
        status_lock: threading.Lock | None = None,
    ) -> None:
        self.settings = settings
        self.status_path = status_path
        self.shutdown_event = threading.Event()
        self._refresh = refresh or _noop_refresh
        self._shutdown_callback = shutdown_callback
        self._guard = guard or overlap_guard()
        self._status_lock = status_lock or threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._started = False
        self._stopped = False
        self._scheduler = build_scheduler(
            settings.cron_schedule,
            settings.timezone,
            job=self._run_scheduled_refresh,
        )

    @property
    def scheduler(self) -> BackgroundScheduler:
        return self._scheduler

    def start(self) -> None:
        """Start cron scheduling and optionally run the startup refresh hook."""

        with self._lifecycle_lock:
            if self._started:
                return
            self._started = True

        self._write_schedule_status(running=False)
        self._scheduler.start()
        self._sync_next_run_time()

        if self.settings.refresh_on_startup and not self.shutdown_event.is_set():
            threading.Thread(
                target=self._run_startup_refresh,
                name="citation-startup-refresh",
                daemon=True,
            ).start()

    def shutdown(self) -> None:
        """Stop future scheduling and invoke the optional worker shutdown callback."""

        with self._lifecycle_lock:
            if self._stopped:
                return
            self._stopped = True

        self.shutdown_event.set()

        try:
            self._scheduler.shutdown(wait=False)
        except SchedulerNotRunningError:
            pass

        try:
            if self._shutdown_callback is not None:
                self._shutdown_callback()
        finally:
            try:
                self._write_schedule_status(next_run_at=None)
            except Exception as error:
                _LOGGER.warning(
                    "failed to persist schedule status during shutdown: error=%s",
                    error,
                )

    def _run_startup_refresh(self) -> None:
        try:
            self._execute_refresh("startup")
        except Exception:
            return

    def _run_scheduled_refresh(self) -> None:
        self._execute_refresh("schedule")

    def _execute_refresh(self, trigger_reason: str) -> bool:
        if self.shutdown_event.is_set():
            return False
        if not self._guard.acquire():
            self._sync_next_run_time()
            return False

        try:
            self._write_schedule_status(
                running=True,
                last_started_at=_timestamp_now(),
            )
            self._refresh(trigger_reason)
        finally:
            try:
                self._write_schedule_status(
                    running=False,
                    last_finished_at=_timestamp_now(),
                    next_run_at=self._next_run_time(),
                )
            finally:
                self._guard.release()

        return True

    def _next_run_time(self) -> str | None:
        if self.shutdown_event.is_set():
            return None
        job = self._scheduler.get_job(JOB_ID)
        return _serialize_datetime(
            getattr(job, "next_run_time", None) if job is not None else None
        )

    def _sync_next_run_time(self) -> None:
        self._write_schedule_status(next_run_at=self._next_run_time())

    def _write_schedule_status(
        self,
        *,
        running: bool | object = _UNSET,
        next_run_at: str | None | object = _UNSET,
        last_started_at: str | None | object = _UNSET,
        last_finished_at: str | None | object = _UNSET,
    ) -> dict[str, Any]:
        with self._status_lock:
            payload = safe_load_status(self.status_path, settings=self.settings)
            schedule = payload["schedule"]
            schedule["cron"] = self.settings.cron_schedule
            schedule["timezone"] = self.settings.timezone
            schedule["refresh_on_startup"] = self.settings.refresh_on_startup
            schedule["overlap_policy"] = "skip"

            if running is not _UNSET:
                schedule["running"] = running
            if next_run_at is not _UNSET:
                schedule["next_run_at"] = next_run_at
            if last_started_at is not _UNSET:
                schedule["last_started_at"] = last_started_at
            if last_finished_at is not _UNSET:
                schedule["last_finished_at"] = last_finished_at

            return save_status(self.status_path, payload, settings=self.settings)


def create_service_scheduler(
    *,
    settings: Settings,
    status_path: str,
    refresh: RefreshCallback | None = None,
    shutdown_callback: ShutdownCallback | None = None,
    guard: OverlapGuard | None = None,
    status_lock: threading.Lock | None = None,
) -> ServiceScheduler:
    """Create the service scheduler runtime wrapper."""

    return ServiceScheduler(
        settings=settings,
        status_path=status_path,
        refresh=refresh,
        shutdown_callback=shutdown_callback,
        guard=guard,
        status_lock=status_lock,
    )


__all__ = [
    "JOB_ID",
    "OverlapGuard",
    "ServiceScheduler",
    "build_scheduler",
    "create_service_scheduler",
    "overlap_guard",
]
