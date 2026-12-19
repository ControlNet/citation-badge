import http.client
import json
import os
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from service.config import Settings
from service.promote import current_release_path
from service.server import (
    CitationServiceHTTPServer,
    ServiceRuntime,
    _request_shutdown,
)
from service.storage import ensure_state_layout, safe_load_status


REPO_ROOT = Path(__file__).resolve().parents[1]
MAIN_PATH = REPO_ROOT / "main.py"


def _write_offline_main_standin(script_path: Path) -> Path:
    """Write a stand-in worker that mocks scholarly/requests offline and invokes main.py."""

    script_path.write_text(
        textwrap.dedent(
            f"""
            import json
            import os
            import runpy
            import sys
            import types

            sys.path.insert(0, {str(REPO_ROOT)!r})

            scenario_path = os.environ["TEST_WORKER_SCENARIO"]
            with open(scenario_path, "r", encoding="utf-8") as handle:
                scenario = json.load(handle)

            class FakeMaxTriesExceededException(Exception):
                pass

            class FakeScholarly:
                def fill(self, author_seed, sections=None, sortby=None):
                    scholar_id = author_seed["scholar_id"]
                    entry = scenario["authors"][scholar_id]
                    if "error" in entry:
                        raise RuntimeError(entry["error"])
                    citations = entry["citations"]
                    return {{
                        "citedby": citations,
                        "citedby5y": max(0, citations - 1),
                        "hindex": 4,
                        "hindex5y": 3,
                        "i10index": 2,
                        "i10index5y": 1,
                        "cites_per_year": {{"2026": citations}},
                        "publications": [
                            {{
                                "author_pub_id": f"{{scholar_id}}:paper",
                                "num_citations": citations // 2,
                                "bib": {{
                                    "title": f"Paper {{scholar_id}}",
                                    "pub_year": "2026",
                                    "citation": "Example Journal 2026",
                                    "author_line": "A Author",
                                }},
                            }}
                        ],
                    }}

            class FakePublicationParser:
                def _citation_pub(self, data, publication):
                    return publication

            class FakeResponse:
                def __init__(self, url, status_code=200, content=None):
                    self.status_code = status_code
                    self.content = (
                        f"<svg>{{url}}</svg>".encode("utf-8")
                        if content is None
                        else content
                    )

                def raise_for_status(self):
                    if self.status_code >= 400:
                        raise RuntimeError(f"HTTP {{self.status_code}}")

            def fake_get(url, **kwargs):
                if scenario.get("fail_review_badge") and "peer reviews-" in url:
                    raise ConnectionError(scenario["fail_review_badge"])
                return FakeResponse(url)

            sys.modules["requests"] = types.SimpleNamespace(get=fake_get)
            sys.modules["scholarly"] = types.SimpleNamespace(scholarly=FakeScholarly())
            sys.modules["scholarly._proxy_generator"] = types.SimpleNamespace(
                MaxTriesExceededException=FakeMaxTriesExceededException
            )
            sys.modules["scholarly.publication_parser"] = types.SimpleNamespace(
                PublicationParser=FakePublicationParser
            )

            runpy.run_path({str(MAIN_PATH)!r}, run_name="__main__")
            """
        ),
        encoding="utf-8",
    )
    return script_path


class ServiceRuntimePreservationTest(unittest.TestCase):
    temp_dir: Path = Path()
    state_dir: Path = Path()
    worker_script: Path = Path()
    scenario_file: Path = Path()

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="citation-runtime-test-"))
        self.state_dir = self.temp_dir / "state"
        self.state_dir.mkdir()
        self.worker_script = _write_offline_main_standin(
            self.temp_dir / "offline_worker.py"
        )
        self.scenario_file = self.temp_dir / "scenario.json"

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _run_refresh(
        self,
        *,
        scholar: str,
        scenario: dict[str, Any],
        peer_review: str | None = None,
    ) -> dict[str, Any]:
        self.scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
        env = {
            "STATE_DIR": str(self.state_dir),
            "SCHOLAR": scholar,
            "REFRESH_ON_STARTUP": "false",
            "TEST_WORKER_SCENARIO": str(self.scenario_file),
        }
        if peer_review is not None:
            env["PEER_REVIEW"] = peer_review

        with patch.dict(os.environ, env, clear=True):
            settings = Settings()
            layout = ensure_state_layout(settings.state_dir, settings=settings)
            runtime = ServiceRuntime(
                settings=settings,
                state_layout=layout,
                worker_python_executable=sys.executable,
                worker_script_path=str(self.worker_script),
            )
            runtime.refresh("manual")
            return safe_load_status(layout.status_file, settings=settings)

    def test_partial_profile_failure_preserves_prior_profile_files_and_marks_status_stale(self):
        status1 = self._run_refresh(
            scholar="id1,id2",
            scenario={"authors": {"id1": {"citations": 12}, "id2": {"citations": 20}}},
        )
        self.assertEqual(status1["service"]["status"], "ready")
        self.assertEqual(status1["sources"]["google_scholar"]["status"], "success")
        run1_success_at = status1["sources"]["google_scholar"]["last_success_at"]
        self.assertIsNotNone(run1_success_at)

        status2 = self._run_refresh(
            scholar="id1,id2",
            scenario={
                "authors": {
                    "id1": {"citations": 15},
                    "id2": {"error": "scholar down"},
                }
            },
        )

        release_dir = current_release_path(str(self.state_dir))
        assert release_dir is not None
        dist = Path(release_dir) / "dist"
        self.assertEqual(
            json.loads((dist / "citation.json").read_text(encoding="utf-8"))[
                "google_scholar"
            ]["total_citations"],
            15,
        )
        self.assertTrue((dist / "id2" / "citation.json").is_file())
        self.assertTrue((dist / "id2" / "all.svg").is_file())
        self.assertTrue((dist / "id2" / "id2_paper.svg").is_file())
        self.assertEqual(
            json.loads((dist / "id2" / "citation.json").read_text(encoding="utf-8"))[
                "google_scholar"
            ]["total_citations"],
            20,
        )

        self.assertEqual(status2["service"]["status"], "stale")
        self.assertEqual(status2["sources"]["google_scholar"]["status"], "stale")
        self.assertEqual(
            status2["sources"]["google_scholar"]["last_success_at"], run1_success_at
        )
        self.assertIn("id2", status2["sources"]["google_scholar"]["last_error"])

    def test_review_badge_failure_preserves_prior_review_svg_and_marks_status_stale(self):
        status1 = self._run_refresh(
            scholar="id1",
            peer_review="12",
            scenario={"authors": {"id1": {"citations": 12}}},
        )
        self.assertEqual(status1["service"]["status"], "ready")
        self.assertEqual(status1["sources"]["web_of_science"]["status"], "success")
        run1_wos_success_at = status1["sources"]["web_of_science"]["last_success_at"]

        release1 = current_release_path(str(self.state_dir))
        assert release1 is not None
        old_review_bytes = (Path(release1) / "dist" / "review.svg").read_bytes()

        status2 = self._run_refresh(
            scholar="id1",
            peer_review="12",
            scenario={
                "authors": {"id1": {"citations": 14}},
                "fail_review_badge": "shields connection reset",
            },
        )

        release2 = current_release_path(str(self.state_dir))
        assert release2 is not None
        dist = Path(release2) / "dist"
        self.assertEqual(
            json.loads((dist / "citation.json").read_text(encoding="utf-8"))[
                "google_scholar"
            ]["total_citations"],
            14,
        )
        self.assertEqual((dist / "review.svg").read_bytes(), old_review_bytes)
        self.assertEqual((dist / "id1" / "review.svg").read_bytes(), old_review_bytes)

        self.assertEqual(status2["service"]["status"], "stale")
        self.assertEqual(status2["sources"]["google_scholar"]["status"], "success")
        self.assertEqual(status2["sources"]["web_of_science"]["status"], "stale")
        self.assertEqual(
            status2["sources"]["web_of_science"]["last_success_at"],
            run1_wos_success_at,
        )
        self.assertIn(
            "shields connection reset",
            status2["sources"]["web_of_science"]["last_error"],
        )

    def test_total_profile_failure_preserves_release_without_churn_and_marks_stale(self):
        status1 = self._run_refresh(
            scholar="id1,id2",
            scenario={"authors": {"id1": {"citations": 12}, "id2": {"citations": 20}}},
        )
        run1_release = current_release_path(str(self.state_dir))
        run1_success_at = status1["sources"]["google_scholar"]["last_success_at"]

        status2 = self._run_refresh(
            scholar="id1,id2",
            scenario={
                "authors": {
                    "id1": {"error": "scholar down"},
                    "id2": {"error": "scholar down"},
                }
            },
        )

        self.assertEqual(current_release_path(str(self.state_dir)), run1_release)
        self.assertEqual(status2["service"]["status"], "stale")
        self.assertEqual(status2["sources"]["google_scholar"]["status"], "stale")
        self.assertEqual(
            status2["sources"]["google_scholar"]["last_success_at"], run1_success_at
        )

    def test_first_profile_failure_with_second_success_updates_second_and_recovers(self):
        self._run_refresh(
            scholar="id1,id2",
            scenario={"authors": {"id1": {"citations": 12}, "id2": {"citations": 20}}},
        )

        status2 = self._run_refresh(
            scholar="id1,id2",
            scenario={
                "authors": {
                    "id1": {"error": "parse error"},
                    "id2": {"citations": 25},
                }
            },
        )
        release2 = current_release_path(str(self.state_dir))
        assert release2 is not None
        dist2 = Path(release2) / "dist"
        self.assertEqual(
            json.loads((dist2 / "citation.json").read_text(encoding="utf-8"))[
                "google_scholar"
            ]["total_citations"],
            12,
        )
        self.assertEqual(
            json.loads((dist2 / "id2" / "citation.json").read_text(encoding="utf-8"))[
                "google_scholar"
            ]["total_citations"],
            25,
        )
        self.assertEqual(status2["service"]["status"], "stale")
        self.assertEqual(status2["sources"]["google_scholar"]["status"], "stale")
        self.assertIn("id1", status2["sources"]["google_scholar"]["last_error"])

        status3 = self._run_refresh(
            scholar="id1,id2",
            scenario={"authors": {"id1": {"citations": 16}, "id2": {"citations": 26}}},
        )
        self.assertEqual(status3["service"]["status"], "ready")
        self.assertEqual(status3["sources"]["google_scholar"]["status"], "success")

    def test_cold_start_first_profile_failure_promotes_secondary_profile_without_root(self):
        status1 = self._run_refresh(
            scholar="id1,id2",
            scenario={
                "authors": {
                    "id1": {"error": "parse error"},
                    "id2": {"citations": 25},
                }
            },
        )
        self.assertTrue(status1["storage"]["has_data"])
        self.assertEqual(status1["service"]["status"], "stale")
        self.assertEqual(status1["sources"]["google_scholar"]["status"], "failed")
        self.assertIn("id1", status1["sources"]["google_scholar"]["last_error"])

        release1 = current_release_path(str(self.state_dir))
        assert release1 is not None
        dist1 = Path(release1) / "dist"
        self.assertFalse((dist1 / "citation.json").exists())
        self.assertFalse((dist1 / "all.svg").exists())
        self.assertFalse((dist1 / "id2_paper.svg").exists())
        self.assertTrue((dist1 / "id2" / "citation.json").is_file())
        self.assertTrue((dist1 / "id2" / "all.svg").is_file())

        with patch.dict(
            os.environ,
            {
                "APP_HOST": "127.0.0.1",
                "APP_PORT": "0",
                "STATE_DIR": str(self.state_dir),
                "SCHOLAR": "id1,id2",
                "REFRESH_ON_STARTUP": "false",
            },
            clear=True,
        ):
            server = CitationServiceHTTPServer(Settings())
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            port = server.server_address[1]

            def get(path: str) -> tuple[int, bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    return resp.status, resp.read()
                finally:
                    conn.close()

            code, body = get("/id2/citation.json")
            self.assertEqual(code, 200)
            self.assertEqual(
                json.loads(body.decode("utf-8"))["google_scholar"]["total_citations"],
                25,
            )
            self.assertEqual(get("/id2/all.svg")[0], 200)
            self.assertEqual(get("/id2/id2_paper.svg")[0], 200)
            self.assertEqual(get("/citation.json")[0], 503)
            self.assertEqual(get("/all.svg")[0], 404)
            self.assertEqual(get("/id2_paper.svg")[0], 404)
            self.assertEqual(get("/id1/citation.json")[0], 404)

            status2 = self._run_refresh(
                scholar="id1,id2",
                scenario={
                    "authors": {
                        "id1": {"error": "parse error"},
                        "id2": {"citations": 30},
                    }
                },
            )
            self.assertEqual(status2["service"]["status"], "stale")
            code, body = get("/id2/citation.json")
            self.assertEqual(code, 200)
            self.assertEqual(
                json.loads(body.decode("utf-8"))["google_scholar"]["total_citations"],
                30,
            )
            self.assertEqual(get("/citation.json")[0], 503)
            self.assertEqual(get("/all.svg")[0], 404)

            status3 = self._run_refresh(
                scholar="id1,id2",
                scenario={
                    "authors": {
                        "id1": {"citations": 12},
                        "id2": {"citations": 31},
                    }
                },
            )
            self.assertEqual(status3["service"]["status"], "ready")
            self.assertEqual(status3["sources"]["google_scholar"]["status"], "success")
            code, body = get("/citation.json")
            self.assertEqual(code, 200)
            self.assertEqual(
                json.loads(body.decode("utf-8"))["google_scholar"]["total_citations"],
                12,
            )
            self.assertEqual(get("/all.svg")[0], 200)
            code, body = get("/id2/citation.json")
            self.assertEqual(code, 200)
            self.assertEqual(
                json.loads(body.decode("utf-8"))["google_scholar"]["total_citations"],
                31,
            )
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

    def test_promotion_failure_does_not_record_sources_as_successful(self):
        with patch(
            "service.server.promote_release",
            side_effect=OSError("No space left on device"),
        ):
            status = self._run_refresh(
                scholar="id1",
                peer_review="12",
                scenario={"authors": {"id1": {"citations": 12}}},
            )

        self.assertFalse(status["storage"]["has_data"])
        self.assertEqual(status["service"]["status"], "failed")
        self.assertEqual(status["sources"]["google_scholar"]["status"], "failed")
        self.assertIsNone(status["sources"]["google_scholar"]["last_success_at"])
        self.assertIn(
            "No space left on device",
            status["sources"]["google_scholar"]["last_error"],
        )
        self.assertEqual(status["sources"]["web_of_science"]["status"], "failed")
        self.assertIsNone(status["sources"]["web_of_science"]["last_success_at"])
        self.assertIn(
            "No space left on device",
            status["sources"]["web_of_science"]["last_error"],
        )

    def test_shutdown_after_staged_write_does_not_record_source_as_successful(self):
        self.scenario_file.write_text(
            json.dumps({"authors": {"id1": {"citations": 12}}}),
            encoding="utf-8",
        )
        env = {
            "STATE_DIR": str(self.state_dir),
            "SCHOLAR": "id1",
            "PEER_REVIEW": "12",
            "REFRESH_ON_STARTUP": "false",
            "TEST_WORKER_SCENARIO": str(self.scenario_file),
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()
            layout = ensure_state_layout(settings.state_dir, settings=settings)
            runtime = ServiceRuntime(
                settings=settings,
                state_layout=layout,
                worker_python_executable=sys.executable,
                worker_script_path=str(self.worker_script),
            )
            original_run_worker = __import__(
                "service.server", fromlist=["run_worker_subprocess"]
            ).run_worker_subprocess

            def run_and_request_shutdown(*args: Any, **kwargs: Any) -> Any:
                completed = original_run_worker(*args, **kwargs)
                runtime._shutdown_requested.set()
                return completed

            with patch(
                "service.server.run_worker_subprocess",
                side_effect=run_and_request_shutdown,
            ):
                runtime.refresh("manual")

            status = safe_load_status(layout.status_file, settings=settings)

        self.assertFalse(status["storage"]["has_data"])
        self.assertEqual(status["service"]["status"], "stopping")
        self.assertEqual(status["sources"]["google_scholar"]["status"], "failed")
        self.assertIsNone(status["sources"]["google_scholar"]["last_success_at"])
        self.assertEqual(status["sources"]["web_of_science"]["status"], "failed")
        self.assertIsNone(status["sources"]["web_of_science"]["last_success_at"])

    def test_worker_failure_with_seeded_release_does_not_record_success(self):
        status1 = self._run_refresh(
            scholar="id1",
            scenario={"authors": {"id1": {"citations": 12}}},
        )
        run1_success_at = status1["sources"]["google_scholar"]["last_success_at"]

        with patch(
            "service.server.run_worker_subprocess",
            side_effect=RuntimeError("worker crashed"),
        ):
            status2 = self._run_refresh(
                scholar="id1",
                scenario={"authors": {"id1": {"citations": 15}}},
            )

        self.assertTrue(status2["storage"]["has_data"])
        self.assertEqual(status2["service"]["status"], "stale")
        self.assertEqual(status2["sources"]["google_scholar"]["status"], "stale")
        self.assertEqual(
            status2["sources"]["google_scholar"]["last_success_at"],
            run1_success_at,
        )
        self.assertIn(
            "worker crashed",
            status2["sources"]["google_scholar"]["last_error"],
        )

    def test_shutdown_waits_for_refresh_cleanup_and_removes_staged_dir(self):
        started_marker = self.temp_dir / "worker.started"
        slow_exit_worker = self.temp_dir / "slow_exit_worker.py"
        slow_exit_worker.write_text(
            textwrap.dedent(
                f"""
                import signal
                import sys
                import time

                def handle_term(_signum, _frame):
                    time.sleep(0.25)
                    sys.exit(0)

                signal.signal(signal.SIGTERM, handle_term)
                with open({str(started_marker)!r}, "w", encoding="utf-8") as handle:
                    handle.write("started")
                time.sleep(10)
                """
            ),
            encoding="utf-8",
        )

        env = {
            "APP_HOST": "127.0.0.1",
            "APP_PORT": "0",
            "STATE_DIR": str(self.state_dir),
            "SCHOLAR": "id1",
            "REFRESH_ON_STARTUP": "true",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()

        server = CitationServiceHTTPServer(
            settings,
            worker_python_executable=sys.executable,
            worker_script_path=str(slow_exit_worker),
        )
        self.addCleanup(server.server_close)
        server.start_background_services()

        deadline = time.monotonic() + 5.0
        while not started_marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(started_marker.exists(), "worker should have started")

        server.stop_background_services()
        leftovers = [
            entry.name
            for entry in self.state_dir.iterdir()
            if entry.name.startswith(".staged-refresh-")
        ]
        self.assertEqual(leftovers, [])

    def test_shutdown_signals_worker_and_stops_http_server_when_status_write_fails(self):
        started_marker = self.temp_dir / "ro_worker.started"
        hanging_worker = self.temp_dir / "ro_hanging_worker.py"
        hanging_worker.write_text(
            textwrap.dedent(
                f"""
                import time

                with open({str(started_marker)!r}, "w", encoding="utf-8") as handle:
                    handle.write("started")
                time.sleep(10)
                """
            ),
            encoding="utf-8",
        )

        env = {
            "APP_HOST": "127.0.0.1",
            "APP_PORT": "0",
            "STATE_DIR": str(self.state_dir),
            "SCHOLAR": "id1",
            "REFRESH_ON_STARTUP": "true",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()

        server = CitationServiceHTTPServer(
            settings,
            worker_python_executable=sys.executable,
            worker_script_path=str(hanging_worker),
        )
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.start_background_services()

        deadline = time.monotonic() + 5.0
        while not started_marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(started_marker.exists(), "worker should have started")

        stop_event = server.runtime._active_worker_stop_event
        process = server.runtime._active_worker_process
        self.assertIsNotNone(stop_event)
        self.assertIsNotNone(process)
        assert stop_event is not None and process is not None
        self.assertIsNone(process.poll())

        with (
            patch("service.storage.save_status", side_effect=OSError("Read-only file system")),
            patch("service.scheduler.save_status", side_effect=OSError("Read-only file system")),
        ):
            _request_shutdown(server)

        server_thread.join(timeout=3.0)
        self.assertTrue(stop_event.is_set(), "worker stop event should be set")
        self.assertIsNotNone(process.poll(), "worker process should have exited")
        self.assertFalse(
            server_thread.is_alive(),
            "HTTP server should have shut down even when status write failed",
        )

    def test_request_shutdown_stops_http_server_even_if_background_shutdown_raises(self):
        env = {
            "APP_HOST": "127.0.0.1",
            "APP_PORT": "0",
            "STATE_DIR": str(self.state_dir),
            "SCHOLAR": "id1",
            "REFRESH_ON_STARTUP": "false",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()

        server = CitationServiceHTTPServer(settings)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with patch.object(
            server,
            "stop_background_services",
            side_effect=RuntimeError("unexpected background failure"),
        ):
            with self.assertRaises(RuntimeError):
                _request_shutdown(server)

        server_thread.join(timeout=3.0)
        self.assertFalse(server_thread.is_alive())

    def test_startup_cleans_up_orphaned_staged_refresh_dirs(self):
        orphan1 = self.state_dir / ".staged-refresh-orphan1"
        orphan2 = self.state_dir / ".staged-refresh-orphan2"
        (orphan1 / "dist").mkdir(parents=True)
        (orphan1 / "dist" / "partial.txt").write_text("leftover", encoding="utf-8")
        orphan2.mkdir(parents=True)
        preserved = self.state_dir / "releases" / "keep-me"
        preserved.mkdir(parents=True)

        env = {
            "APP_HOST": "127.0.0.1",
            "APP_PORT": "0",
            "STATE_DIR": str(self.state_dir),
            "SCHOLAR": "id1",
            "REFRESH_ON_STARTUP": "false",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()

        server = CitationServiceHTTPServer(settings)
        self.addCleanup(server.server_close)
        server.start_background_services()

        self.assertFalse(orphan1.exists())
        self.assertFalse(orphan2.exists())
        self.assertTrue(preserved.is_dir())

    def test_startup_resets_running_source_statuses_after_crash_when_refresh_disabled(self):
        # Case 1: crashed during first refresh (no prior successful release).
        env = {
            "APP_HOST": "127.0.0.1",
            "APP_PORT": "0",
            "STATE_DIR": str(self.state_dir),
            "SCHOLAR": "id1",
            "PEER_REVIEW": "12",
            "REFRESH_ON_STARTUP": "false",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()
            layout = ensure_state_layout(settings.state_dir, settings=settings)
            runtime = ServiceRuntime(settings=settings, state_layout=layout)
            runtime._begin_running_status("2026-12-13T08:00:00+00:00")

            server = CitationServiceHTTPServer(settings)
            self.addCleanup(server.server_close)
            server.start_background_services()
            recovered = safe_load_status(layout.status_file, settings=settings)

        self.assertEqual(recovered["service"]["status"], "idle")
        self.assertFalse(recovered["schedule"]["running"])
        self.assertEqual(
            recovered["sources"]["google_scholar"]["status"], "never_succeeded"
        )
        self.assertEqual(
            recovered["sources"]["web_of_science"]["status"], "never_succeeded"
        )

        # Case 2: crashed during a subsequent refresh (prior release exists).
        status1 = self._run_refresh(
            scholar="id1",
            peer_review="12",
            scenario={"authors": {"id1": {"citations": 12}}},
        )
        gs_last_success = status1["sources"]["google_scholar"]["last_success_at"]
        wos_last_success = status1["sources"]["web_of_science"]["last_success_at"]

        with patch.dict(os.environ, env, clear=True):
            settings2 = Settings()
            layout2 = ensure_state_layout(settings2.state_dir, settings=settings2)
            runtime2 = ServiceRuntime(settings=settings2, state_layout=layout2)
            runtime2._begin_running_status("2026-12-13T09:00:00+00:00")

            server2 = CitationServiceHTTPServer(settings2)
            self.addCleanup(server2.server_close)
            server2.start_background_services()
            recovered2 = safe_load_status(layout2.status_file, settings=settings2)

        self.assertEqual(recovered2["service"]["status"], "ready")
        self.assertFalse(recovered2["schedule"]["running"])
        self.assertEqual(recovered2["sources"]["google_scholar"]["status"], "stale")
        self.assertEqual(
            recovered2["sources"]["google_scholar"]["last_success_at"],
            gs_last_success,
        )
        self.assertEqual(recovered2["sources"]["web_of_science"]["status"], "stale")
        self.assertEqual(
            recovered2["sources"]["web_of_science"]["last_success_at"],
            wos_last_success,
        )


if __name__ == "__main__":
    unittest.main()
