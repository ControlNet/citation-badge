import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from service.config import Settings
from service.promote import promote_release
from service.server import CitationServiceHTTPServer


class ServiceRoutesTest(unittest.TestCase):
    temp_dir: Path = Path()
    state_dir: Path = Path()
    server: CitationServiceHTTPServer | None = None
    server_thread: threading.Thread | None = None

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="citation-routes-test-"))
        self.state_dir = self.temp_dir / "state"
        self.state_dir.mkdir()
        self.server = None
        self.server_thread = None

    def tearDown(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.server_thread is not None:
            self.server_thread.join(timeout=2)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _start_server(self, scholar: str = "-rpiDIoAAAAJ,_secondID,VxAuxMwAAAAJ") -> int:
        with patch.dict(
            os.environ,
            {
                "APP_HOST": "127.0.0.1",
                "APP_PORT": "0",
                "STATE_DIR": str(self.state_dir),
                "SCHOLAR": scholar,
                "REFRESH_ON_STARTUP": "false",
            },
            clear=True,
        ):
            settings = Settings()

        self.server = CitationServiceHTTPServer(settings)
        self.server_thread = threading.Thread(
            target=self.server.serve_forever,
            daemon=True,
        )
        self.server_thread.start()
        return self.server.server_address[1]

    def _request(self, port: int, method: str, path: str) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path)
            response = conn.getresponse()
            body = response.read()
            headers = {key.lower(): value for key, value in response.getheaders()}
            return response.status, headers, body
        finally:
            conn.close()

    def _promote_multi_profile_release(self, run_name: str = "run-1") -> None:
        staged = self.temp_dir / run_name
        dist = staged / "dist"
        first_id = "-rpiDIoAAAAJ"
        second_id = "_secondID"
        third_id = "VxAuxMwAAAAJ"

        first_json = {
            "google_scholar": {"status": "success", "total_citations": 100},
            "web_of_science": {"status": "success", "peer_reviews": 12},
        }
        second_json = {
            "google_scholar": {"status": "success", "total_citations": 50},
            "web_of_science": {"status": "skipped", "peer_reviews": 0},
        }
        third_json = {
            "google_scholar": {"status": "success", "total_citations": 25},
            "web_of_science": {"status": "skipped", "peer_reviews": 0},
        }

        for profile_id, payload in (
            (first_id, first_json),
            (second_id, second_json),
            (third_id, third_json),
        ):
            profile_dir = dist / profile_id
            profile_dir.mkdir(parents=True)
            (profile_dir / "citation.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )
            (profile_dir / "all.svg").write_text(
                f"<svg>{profile_id}-all</svg>", encoding="utf-8"
            )
            (profile_dir / f"{profile_id}_pub1.svg").write_text(
                f"<svg>{profile_id}-pub1</svg>", encoding="utf-8"
            )

        (dist / first_id / "review.svg").write_text("<svg>review</svg>", encoding="utf-8")
        # Root mirror matches main.py layout for first profile.
        (dist / "citation.json").write_text(json.dumps(first_json), encoding="utf-8")
        (dist / "all.svg").write_text(f"<svg>{first_id}-all</svg>", encoding="utf-8")
        (dist / "review.svg").write_text("<svg>review</svg>", encoding="utf-8")
        (dist / f"{first_id}_pub1.svg").write_text(
            f"<svg>{first_id}-pub1</svg>", encoding="utf-8"
        )
        # Also test root badge starting with underscore.
        (dist / "_lead_pub.svg").write_text("<svg>_lead</svg>", encoding="utf-8")

        # Non-public files that must never become reachable.
        (dist / ".profile-deploy-state.json").write_text('{"secret": 1}', encoding="utf-8")
        (dist / ".hidden.svg").write_text("<svg>hidden</svg>", encoding="utf-8")
        (dist / "CNAME").write_text("example.org\n", encoding="utf-8")
        staging_dir = dist / ".staging" / first_id
        staging_dir.mkdir(parents=True)
        (staging_dir / "all.svg").write_text("<svg>staging</svg>", encoding="utf-8")
        (staging_dir / "citation.json").write_text("{}", encoding="utf-8")
        openalex_dir = dist / first_id / "openalex"
        openalex_dir.mkdir(parents=True)
        (openalex_dir / f"{first_id}_pub1.json").write_text(
            '{"status": "matched"}', encoding="utf-8"
        )
        (dist / first_id / "other.json").write_text('{"x": 1}', encoding="utf-8")
        (dist / first_id / ".hidden.svg").write_text("<svg>hidden</svg>", encoding="utf-8")

        promote_release(str(self.state_dir), str(staged))

    def test_serves_root_and_per_profile_routes_including_dash_and_underscore_ids(self):
        self._promote_multi_profile_release()
        port = self._start_server()

        svg_cases = [
            ("/all.svg", b"<svg>-rpiDIoAAAAJ-all</svg>"),
            ("/review.svg", b"<svg>review</svg>"),
            ("/-rpiDIoAAAAJ_pub1.svg", b"<svg>-rpiDIoAAAAJ-pub1</svg>"),
            ("/_lead_pub.svg", b"<svg>_lead</svg>"),
            ("/-rpiDIoAAAAJ/all.svg", b"<svg>-rpiDIoAAAAJ-all</svg>"),
            ("/-rpiDIoAAAAJ/review.svg", b"<svg>review</svg>"),
            ("/-rpiDIoAAAAJ/-rpiDIoAAAAJ_pub1.svg", b"<svg>-rpiDIoAAAAJ-pub1</svg>"),
            ("/_secondID/all.svg", b"<svg>_secondID-all</svg>"),
            ("/_secondID/_secondID_pub1.svg", b"<svg>_secondID-pub1</svg>"),
            ("/VxAuxMwAAAAJ/all.svg", b"<svg>VxAuxMwAAAAJ-all</svg>"),
            ("/VxAuxMwAAAAJ/VxAuxMwAAAAJ_pub1.svg", b"<svg>VxAuxMwAAAAJ-pub1</svg>"),
        ]
        for path, expected_body in svg_cases:
            with self.subTest(path=path):
                status, headers, body = self._request(port, "GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(headers["content-type"], "image/svg+xml")
                self.assertEqual(body, expected_body)

                head_status, head_headers, head_body = self._request(port, "HEAD", path)
                self.assertEqual(head_status, 200)
                self.assertEqual(head_headers["content-length"], str(len(expected_body)))
                self.assertEqual(head_body, b"")

        json_cases = [
            ("/citation.json", 100),
            ("/-rpiDIoAAAAJ/citation.json", 100),
            ("/_secondID/citation.json", 50),
            ("/VxAuxMwAAAAJ/citation.json", 25),
        ]
        for path, expected_citations in json_cases:
            with self.subTest(path=path):
                status, headers, body = self._request(port, "GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(
                    headers["content-type"], "application/json; charset=utf-8"
                )
                payload = json.loads(body.decode("utf-8"))
                self.assertEqual(
                    payload["google_scholar"]["total_citations"], expected_citations
                )

    def test_missing_profile_returns_404_when_release_exists_and_503_before_first_release(self):
        port = self._start_server()

        status, _, _ = self._request(port, "GET", "/citation.json")
        self.assertEqual(status, 503)
        status, _, _ = self._request(port, "GET", "/VxAuxMwAAAAJ/citation.json")
        self.assertEqual(status, 503)

        self._promote_multi_profile_release()

        status, _, _ = self._request(port, "GET", "/unknownID/citation.json")
        self.assertEqual(status, 404)
        status, _, _ = self._request(port, "GET", "/unknownID/all.svg")
        self.assertEqual(status, 404)

    def test_blocks_path_traversal_and_non_public_release_files(self):
        self._promote_multi_profile_release()
        # Plant a symlink inside promoted dist pointing outside dist.
        current_dist = self.state_dir / "current" / "dist"
        os.symlink(self.state_dir / "status.json", current_dist / "escape.svg")
        os.symlink(
            self.state_dir / "status.json",
            current_dist / "-rpiDIoAAAAJ" / "escape.svg",
        )
        port = self._start_server()

        blocked_paths = [
            "/../status.json",
            "/../../etc/passwd",
            "/%2e%2e/status.json",
            "/-rpiDIoAAAAJ/../status.json",
            "/-rpiDIoAAAAJ/../../status.json",
            "/.staging/-rpiDIoAAAAJ/all.svg",
            "/.staging/citation.json",
            "/.profile-deploy-state.json",
            "/.hidden.svg",
            "/-rpiDIoAAAAJ/.hidden.svg",
            "/CNAME",
            "/-rpiDIoAAAAJ/other.json",
            "/-rpiDIoAAAAJ/openalex/-rpiDIoAAAAJ_pub1.json",
            "/-rpiDIoAAAAJ/openalex/citation.json",
            "/-rpiDIoAAAAJ/sub/all.svg",
            "/escape.svg",
            "/-rpiDIoAAAAJ/escape.svg",
        ]
        for path in blocked_paths:
            with self.subTest(path=path):
                status, _, _ = self._request(port, "GET", path)
                self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
