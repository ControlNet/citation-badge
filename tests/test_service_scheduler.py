from datetime import datetime, timedelta, timezone
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from service.config import Settings
from service.scheduler import JOB_ID, OverlapGuard, ServiceScheduler, build_scheduler
from service.server import CitationServiceHTTPServer, _RefreshEvaluation
from service.storage import ensure_state_layout, safe_load_status


class ServiceStatusConcurrencyTest(unittest.TestCase):
    temp_dir: Path = Path()
    state_dir: Path = Path()

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="citation-scheduler-test-"))
        self.state_dir = self.temp_dir / "state"
        self.state_dir.mkdir()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_settings(self) -> Settings:
        with patch.dict(
            os.environ,
            {
                "APP_HOST": "127.0.0.1",
                "APP_PORT": "0",
                "STATE_DIR": str(self.state_dir),
                "SCHOLAR": "id1",
                "REFRESH_ON_STARTUP": "false",
            },
            clear=True,
        ):
            return Settings()

    def test_concurrent_schedule_and_runtime_updates_do_not_clobber_each_other(self):
        settings = self._make_settings()
        server = CitationServiceHTTPServer(settings)
        self.addCleanup(server.server_close)

        status_file = server.state_layout.status_file
        initial = server.runtime._begin_running_status("2026-12-13T09:00:00+00:00")

        scheduler_loaded = threading.Event()
        runtime_finished = threading.Event()
        scheduler_tid: list[int] = []
        original_safe_load = safe_load_status

        def intercepted_safe_load(path: str, *, settings: Settings | None = None) -> dict[str, Any]:
            payload = original_safe_load(path, settings=settings)
            if scheduler_tid and threading.get_ident() == scheduler_tid[0]:
                scheduler_loaded.set()
                runtime_finished.wait(timeout=0.3)
            return payload

        def run_scheduler_update() -> None:
            scheduler_tid.append(threading.get_ident())
            server.scheduler._write_schedule_status(
                next_run_at="2026-12-13T10:00:00+00:00"
            )

        def run_runtime_terminal_update() -> None:
            server.runtime._write_evaluated_terminal_status(
                service_status="ready",
                previous_status=initial,
                attempted_at="2026-12-13T09:00:00+00:00",
                finished_at="2026-12-13T09:01:00+00:00",
                evaluation=_RefreshEvaluation(
                    should_promote=True,
                    google_scholar_fresh=True,
                    google_scholar_error="",
                    peer_review_fresh=True,
                    peer_review_error="",
                ),
            )
            runtime_finished.set()

        with (
            patch("service.scheduler.safe_load_status", side_effect=intercepted_safe_load),
            patch("service.storage.safe_load_status", side_effect=intercepted_safe_load),
        ):
            thread_a = threading.Thread(target=run_scheduler_update)
            thread_b = threading.Thread(target=run_runtime_terminal_update)
            thread_a.start()
            self.assertTrue(scheduler_loaded.wait(timeout=2.0))
            thread_b.start()
            thread_a.join(timeout=5.0)
            thread_b.join(timeout=5.0)

        final_status = safe_load_status(status_file, settings=settings)
        self.assertEqual(final_status["service"]["status"], "ready")
        self.assertEqual(final_status["sources"]["google_scholar"]["status"], "success")
        self.assertEqual(
            final_status["schedule"]["next_run_at"],
            "2026-12-13T10:00:00+00:00",
        )

    def test_overlap_guard_is_released_only_after_running_false_is_persisted(self):
        settings = self._make_settings()
        layout = ensure_state_layout(settings.state_dir, settings=settings)
        observed_on_release: list[dict[str, Any]] = []

        class ObservingGuard(OverlapGuard):
            def release(self) -> None:
                observed_on_release.append(
                    safe_load_status(layout.status_file, settings=settings)
                )
                super().release()

        guard = ObservingGuard()
        scheduler = ServiceScheduler(
            settings=settings,
            status_path=layout.status_file,
            refresh=lambda _reason: None,
            guard=guard,
        )

        executed = scheduler._execute_refresh("schedule")
        self.assertTrue(executed)
        self.assertEqual(len(observed_on_release), 1)
        self.assertFalse(observed_on_release[0]["schedule"]["running"])
        self.assertIsNotNone(observed_on_release[0]["schedule"]["last_finished_at"])

    def test_overlap_guard_releases_even_when_status_write_fails(self):
        settings = self._make_settings()
        layout = ensure_state_layout(settings.state_dir, settings=settings)
        guard = OverlapGuard()
        scheduler = ServiceScheduler(
            settings=settings,
            status_path=layout.status_file,
            refresh=lambda _reason: None,
            guard=guard,
        )

        call_count = 0
        original_write = scheduler._write_schedule_status

        def fail_on_second_write(**kwargs: Any) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise OSError("disk full")
            return original_write(**kwargs)

        with patch.object(
            scheduler, "_write_schedule_status", side_effect=fail_on_second_write
        ):
            with self.assertRaises(OSError):
                scheduler._execute_refresh("schedule")

        self.assertFalse(guard.locked())


class CronWeekdayMappingTest(unittest.TestCase):
    def _weekdays_in_week(self, cron_schedule: str) -> set[int]:
        scheduler = build_scheduler(cron_schedule, "UTC")
        job = scheduler.get_job(JOB_ID)
        assert job is not None
        trigger = job.trigger

        week_start = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc)  # Sunday
        week_end = week_start + timedelta(days=7)
        fired_weekdays: set[int] = set()
        cursor = week_start
        while True:
            nxt = trigger.get_next_fire_time(None, cursor)
            if nxt is None or nxt >= week_end:
                break
            fired_weekdays.add(nxt.weekday())
            cursor = nxt + timedelta(seconds=1)
        return fired_weekdays

    def test_numeric_cron_weekdays_use_standard_sunday_zero_numbering(self):
        cases = [
            ("0 9 * * 0", {6}),
            ("0 9 * * 7", {6}),
            ("0 9 * * 1", {0}),
            ("0 9 * * 6", {5}),
            ("0 9 * * 1-5", {0, 1, 2, 3, 4}),
            ("0 9 * * 0-2", {6, 0, 1}),
            ("0 9 * * 5-7", {4, 5, 6}),
            ("0 9 * * 0-7", {0, 1, 2, 3, 4, 5, 6}),
            ("0 9 * * 0,3,6", {6, 2, 5}),
            ("0 9 * * 0-4/2", {6, 1, 3}),
            ("0 9 * * 0-2,fri,7", {6, 0, 1, 4}),
        ]
        for cron_schedule, expected_weekdays in cases:
            with self.subTest(cron_schedule=cron_schedule):
                self.assertEqual(
                    self._weekdays_in_week(cron_schedule),
                    expected_weekdays,
                )

    def test_named_and_wildcard_cron_weekdays_pass_through_unchanged(self):
        cases = [
            ("0 9 * * *", {0, 1, 2, 3, 4, 5, 6}),
            ("0 9 * * sun", {6}),
            ("0 9 * * MON-FRI", {0, 1, 2, 3, 4}),
            ("0 9 * * mon,wed,fri", {0, 2, 4}),
        ]
        for cron_schedule, expected_weekdays in cases:
            with self.subTest(cron_schedule=cron_schedule):
                self.assertEqual(
                    self._weekdays_in_week(cron_schedule),
                    expected_weekdays,
                )

    def test_invalid_numeric_cron_weekdays_raise_value_error(self):
        for cron_schedule in (
            "0 9 * * 8",
            "0 9 * * 0-8",
            "0 9 * * 5-1",
            "0 9 * * 1-5/0",
        ):
            with self.subTest(cron_schedule=cron_schedule):
                with self.assertRaises(ValueError):
                    build_scheduler(cron_schedule, "UTC")


if __name__ == "__main__":
    unittest.main()
