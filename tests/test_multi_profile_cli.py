import contextlib
import io
import json
import os
import runpy
import shutil
import sys
import tempfile
import time
import types
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
MAIN_PATH = REPO_ROOT / "main.py"


class MultiProfileCliTest(unittest.TestCase):
    def run_main(
        self,
        scholar_arg,
        authors,
        *,
        peer_review=None,
        extra_env=None,
        workdir=None,
        timeout=180,
        extra_args=(),
        openalex_requests=None,
        openalex_status_code=429,
        badge_handler=None,
        badge_requests=None,
    ):
        temp_dir = workdir or tempfile.mkdtemp(prefix="citation-badge-test-")
        old_cwd = os.getcwd()
        old_argv = sys.argv[:]
        old_env = os.environ.copy()
        old_modules = {
            name: sys.modules.get(name)
            for name in [
                "requests",
                "scholarly",
                "scholarly._proxy_generator",
                "scholarly.publication_parser",
            ]
        }

        class FakeMaxTriesExceededException(Exception):
            pass

        class FakeScholarly:
            def fill(self, author_seed, sections=None, sortby=None):
                self.assert_sortby(sortby)
                # Only the sections that feed the badges; the others cost
                # extra Google Scholar requests.
                if sorted(sections or []) != ["basics", "counts", "indices", "publications"]:
                    raise AssertionError(f"Unexpected sections: {sections!r}")
                scholar_id = author_seed["scholar_id"]
                result = authors[scholar_id]
                if isinstance(result, Exception):
                    raise result
                if callable(result):
                    return result()
                return result

            @staticmethod
            def assert_sortby(sortby):
                if sortby != "year":
                    raise AssertionError(f"Expected sortby='year', got {sortby!r}")

        class FakePublicationParser:
            def _citation_pub(self, data, publication):
                return publication

        class FakeResponse:
            def __init__(self, url, *, status_code=200, content=None):
                self.status_code = status_code
                self.content = (
                    f"<svg>{url}</svg>".encode("utf-8") if content is None else content
                )

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

        class FakeOpenAlexResponse:
            status_code = openalex_status_code
            headers = {"x-ratelimit-remaining": "0"}

            def json(self):
                return {}

        def fake_get(url, **kwargs):
            if url.startswith("https://api.openalex.org"):
                if openalex_requests is None:
                    raise AssertionError(f"Unexpected OpenAlex request: {url}")
                openalex_requests.append((url, kwargs.get("params"), kwargs.get("headers")))
                return FakeOpenAlexResponse()
            if badge_requests is not None:
                badge_requests.append((url, kwargs))
            if badge_handler is not None:
                result = badge_handler(url, FakeResponse)
                if result is not None:
                    return result
            return FakeResponse(url)

        fake_requests = types.SimpleNamespace(get=fake_get)
        fake_scholarly_module = types.SimpleNamespace(scholarly=FakeScholarly())
        fake_proxy_module = types.SimpleNamespace(
            MaxTriesExceededException=FakeMaxTriesExceededException
        )

        sys.modules["requests"] = fake_requests
        sys.modules["scholarly"] = fake_scholarly_module
        sys.modules["scholarly._proxy_generator"] = fake_proxy_module
        sys.modules["scholarly.publication_parser"] = types.SimpleNamespace(
            PublicationParser=FakePublicationParser
        )

        os.chdir(temp_dir)
        sys.argv = [
            str(MAIN_PATH),
            f"--scholar={scholar_arg}",
            "--timeout",
            str(timeout),
            "--gen_summary",
            *extra_args,
        ]
        os.environ.clear()
        if peer_review is not None:
            os.environ["PEER_REVIEW"] = str(peer_review)
        if extra_env is not None:
            os.environ.update(extra_env)

        stdout = io.StringIO()
        try:
            with contextlib.redirect_stdout(stdout):
                runpy.run_path(str(MAIN_PATH), run_name="__main__")
        finally:
            sys.argv = old_argv
            os.environ.clear()
            os.environ.update(old_env)
            os.chdir(old_cwd)
            for name, module in old_modules.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

        return Path(temp_dir), stdout.getvalue()

    def tearDown(self):
        temp_dir = getattr(self, "temp_dir", None)
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def author(self, scholar_id, citations):
        return {
            "citedby": citations,
            "citedby5y": citations - 1,
            "hindex": 4,
            "hindex5y": 3,
            "i10index": 2,
            "i10index5y": 1,
            "cites_per_year": {"2026": citations},
            "publications": [
                {
                    "author_pub_id": f"{scholar_id}:paper",
                    "num_citations": citations // 2,
                    "bib": {
                        "title": f"Paper {scholar_id}",
                        "pub_year": "2026",
                        "citation": "Example Journal 12 (3), 45-67, 2026",
                        "author_line": "A Author, B Author, ...",
                    },
                }
            ],
        }

    def test_downstream_fingerprint_uses_actual_generated_feed_schema(self):
        from profile_deploy import STATE_FILE, acknowledge, needs_deployment

        target = "example/homepage@master:deploy.yml"
        first = self.author("id1", 100)
        second = self.author("id2", 50)
        self.temp_dir, _ = self.run_main(
            "id1,id2", {"id1": first, "id2": second}, peer_review=12,
        )
        dist = self.temp_dir / "dist"
        changed, fingerprint = needs_deployment(dist, target)
        self.assertTrue(changed)
        assert fingerprint is not None
        acknowledge(dist, target, fingerprint)
        receipt = (dist / STATE_FILE).read_bytes()

        second["citedby"] += 1
        second["publications"][0]["num_citations"] += 1
        self.run_main(
            "id1,id2", {"id1": first, "id2": second}, peer_review=13,
            workdir=self.temp_dir,
        )
        self.assertEqual((self.temp_dir / "citation_updated.flag").read_text(), "true")
        self.assertEqual(needs_deployment(dist, target), (False, fingerprint))
        self.assertEqual((dist / STATE_FILE).read_bytes(), receipt)

        first["publications"][0]["num_citations"] -= 1
        self.run_main("id1,id2", {"id1": first, "id2": second}, workdir=self.temp_dir)
        self.assertTrue(needs_deployment(dist, target)[0])

    def test_scrape_failure_preserves_downstream_receipt_and_root_semantics(self):
        from profile_deploy import STATE_FILE, acknowledge, needs_deployment

        target = "example/homepage@master:deploy.yml"
        self.temp_dir, _ = self.run_main("id1", {"id1": self.author("id1", 100)})
        dist = self.temp_dir / "dist"
        _, fingerprint = needs_deployment(dist, target)
        assert fingerprint is not None
        acknowledge(dist, target, fingerprint)
        receipt = (dist / STATE_FILE).read_bytes()
        self.run_main("id1", {"id1": RuntimeError("fixture scrape failure")}, workdir=self.temp_dir)
        self.assertEqual((self.temp_dir / "citation_updated.flag").read_text(), "false")
        self.assertEqual(needs_deployment(dist, target), (False, fingerprint))
        self.assertEqual((dist / STATE_FILE).read_bytes(), receipt)

    def test_multi_profile_success_writes_profiles_and_first_profile_root_mirror(self):
        self.temp_dir, _ = self.run_main(
            " id1, id2,,id1 ",
            {"id1": self.author("id1", 12), "id2": self.author("id2", 20)},
            peer_review=7,
        )

        dist = self.temp_dir / "dist"
        self.assertTrue((dist / "id1" / "citation.json").exists())
        self.assertTrue((dist / "id1" / "all.svg").exists())
        self.assertTrue((dist / "id1" / "id1_paper.svg").exists())
        self.assertTrue((dist / "id2" / "citation.json").exists())
        self.assertTrue((dist / "id2" / "all.svg").exists())
        self.assertTrue((dist / "id2" / "id2_paper.svg").exists())
        self.assertTrue((dist / "all.svg").exists())
        self.assertTrue((dist / "id1_paper.svg").exists())
        self.assertFalse((dist / "id2_paper.svg").exists())
        self.assertTrue((dist / "review.svg").exists())
        self.assertTrue((dist / "id1" / "review.svg").exists())
        self.assertFalse((dist / "id2" / "review.svg").exists())

        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        id1_data = json.loads((dist / "id1" / "citation.json").read_text(encoding="utf-8"))
        id2_data = json.loads((dist / "id2" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(root_data, id1_data)
        self.assertEqual(root_data["google_scholar"]["total_citations"], 12)
        self.assertEqual(
            root_data["google_scholar"]["publications"][0]["venue"],
            "Example Journal 12 (3), 45-67, 2026",
        )
        self.assertEqual(
            root_data["google_scholar"]["publications"][0]["authors"],
            "A Author, B Author, ...",
        )
        self.assertEqual(root_data["web_of_science"]["peer_reviews"], 7)
        self.assertEqual(root_data["web_of_science"]["status"], "success")
        self.assertEqual(id2_data["web_of_science"]["status"], "skipped")
        self.assertEqual((self.temp_dir / "citation_updated.flag").read_text(), "true")

    def test_first_profile_failure_does_not_let_later_success_take_root(self):
        self.temp_dir, _ = self.run_main(
            "id1,id2",
            {"id1": RuntimeError("scholar timeout"), "id2": self.author("id2", 20)},
        )

        dist = self.temp_dir / "dist"
        self.assertFalse((dist / "citation.json").exists())
        self.assertFalse((dist / "all.svg").exists())
        self.assertFalse((dist / "id1").exists())
        self.assertTrue((dist / "id2" / "citation.json").exists())
        self.assertTrue((dist / "id2" / "all.svg").exists())
        self.assertEqual((self.temp_dir / "citation_updated.flag").read_text(), "true")

    def test_failed_refresh_preserves_existing_artifacts_without_update_flag(self):
        temp_dir = Path(tempfile.mkdtemp(prefix="citation-badge-test-"))
        self.temp_dir = temp_dir
        dist = temp_dir / "dist"
        (dist / "id1").mkdir(parents=True)
        root_json = {
            "google_scholar": {"status": "success", "total_citations": 99},
            "web_of_science": {"status": "success", "peer_reviews": 5},
        }
        profile_json = {
            "google_scholar": {"status": "success", "total_citations": 88},
            "web_of_science": {"status": "skipped", "peer_reviews": 0},
        }
        (dist / "citation.json").write_text(json.dumps(root_json), encoding="utf-8")
        (dist / "all.svg").write_text("old-root", encoding="utf-8")
        (dist / "id1" / "citation.json").write_text(
            json.dumps(profile_json), encoding="utf-8"
        )
        (dist / "id1" / "all.svg").write_text("old-profile", encoding="utf-8")

        old_cwd = os.getcwd()
        os.chdir(temp_dir)
        try:
            _, _ = self.run_main(
                "id1", {"id1": RuntimeError("scholar timeout")}, workdir=temp_dir
            )
        finally:
            os.chdir(old_cwd)

        self.assertEqual((dist / "all.svg").read_text(encoding="utf-8"), "old-root")
        self.assertEqual(
            json.loads((dist / "citation.json").read_text(encoding="utf-8")), root_json
        )
        self.assertEqual(
            json.loads((dist / "id1" / "citation.json").read_text(encoding="utf-8")),
            profile_json,
        )
        self.assertEqual((temp_dir / "citation_updated.flag").read_text(), "false")

    def test_peer_review_only_same_artifact_does_not_set_update_flag(self):
        self.temp_dir, _ = self.run_main(
            "id1",
            {"id1": self.author("id1", 12)},
            peer_review=7,
        )
        dist = self.temp_dir / "dist"
        before = {
            path.relative_to(dist): path.read_bytes()
            for path in dist.rglob("*")
            if path.is_file()
        }

        badge_requests = []
        _, _ = self.run_main(
            "id1",
            {"id1": RuntimeError("scholar timeout")},
            peer_review=7,
            workdir=self.temp_dir,
            badge_requests=badge_requests,
        )

        self.assertEqual(len(badge_requests), 1)
        self.assertIn("peer reviews-7-", badge_requests[0][0])
        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("| Peer review     | ✅ Success|", summary)
        after = {
            path.relative_to(dist): path.read_bytes()
            for path in dist.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, before)
        self.assertEqual((self.temp_dir / "citation_updated.flag").read_text(), "false")

    def test_success_without_peer_review_keeps_root_and_first_profile_review_consistent(self):
        temp_dir = Path(tempfile.mkdtemp(prefix="citation-badge-test-"))
        self.temp_dir = temp_dir

        self.run_main(
            "id1",
            {"id1": self.author("id1", 12)},
            peer_review=7,
            workdir=temp_dir,
        )
        self.run_main("id1", {"id1": self.author("id1", 13)}, workdir=temp_dir)

        dist = temp_dir / "dist"
        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        profile_data = json.loads(
            (dist / "id1" / "citation.json").read_text(encoding="utf-8")
        )
        self.assertEqual(root_data, profile_data)
        self.assertEqual(root_data["web_of_science"]["status"], "success")
        self.assertEqual(root_data["web_of_science"]["peer_reviews"], 7)
        self.assertEqual(
            (dist / "review.svg").exists(), (dist / "id1" / "review.svg").exists()
        )
        self.assertTrue((dist / "id1" / "review.svg").exists())

    def test_openalex_cache_survives_profile_promotion(self):
        workdir = tempfile.mkdtemp(prefix="citation-badge-test-")
        cache_dir = Path(workdir) / "dist" / "id1" / "openalex"
        cache_dir.mkdir(parents=True)
        cached = {"status": "matched", "fetched_at": "2026-10-18T00:00:00+00:00"}
        (cache_dir / "id1_paper.json").write_text(json.dumps(cached), encoding="utf-8")
        (cache_dir / "id1_removed.json").write_text(json.dumps(cached), encoding="utf-8")

        self.temp_dir, _ = self.run_main(
            "id1", {"id1": self.author("id1", 12)}, workdir=workdir
        )

        self.assertEqual(
            sorted(p.name for p in cache_dir.iterdir()), ["id1_paper.json"]
        )
        self.assertEqual(
            json.loads((cache_dir / "id1_paper.json").read_text(encoding="utf-8")), cached
        )

    def test_openalex_budget_exhaustion_keeps_badges_and_reports_pending(self):
        openalex_requests = []

        self.temp_dir, stdout = self.run_main(
            "id1",
            {"id1": self.author("id1", 12)},
            extra_args=("--openalex",),
            extra_env={"OPENALEX_API_KEY": "test-key"},
            openalex_requests=openalex_requests,
        )

        dist = self.temp_dir / "dist"
        self.assertTrue((dist / "id1" / "citation.json").exists())
        self.assertTrue((dist / "all.svg").exists())
        self.assertFalse((dist / "id1" / "openalex").exists())
        self.assertEqual(len(openalex_requests), 1)
        self.assertNotIn("api_key", openalex_requests[0][1])
        self.assertEqual(openalex_requests[0][2], {"Authorization": "Bearer test-key"})
        self.assertEqual((self.temp_dir / "citation_updated.flag").read_text(), "true")
        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("| OpenAlex", summary)
        self.assertIn("budget exhausted", summary.lower())
        self.assertIn("1 pending", summary)

    def test_openalex_disabled_by_default(self):
        self.temp_dir, _ = self.run_main("id1", {"id1": self.author("id1", 12)})

        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertNotIn("OpenAlex", summary)
        data = json.loads((self.temp_dir / "dist" / "citation.json").read_text(encoding="utf-8"))
        self.assertNotIn("openalex", data["google_scholar"]["publications"][0])

    def test_openalex_cache_is_merged_into_profile_and_root_citation_json(self):
        workdir = tempfile.mkdtemp(prefix="citation-badge-test-")
        cache_dir = Path(workdir) / "dist" / "id1" / "openalex"
        cache_dir.mkdir(parents=True)
        fetched_at = datetime.now(timezone.utc).isoformat()
        (cache_dir / "id1_paper.json").write_text(
            json.dumps(
                {"status": "matched", "fetched_at": fetched_at,
                 "openalex_id": "https://openalex.org/W1", "doi": None,
                 "publication_date": "2026-03-01", "authors": ["A Author"],
                 "venue": "Example Journal"}
            ),
            encoding="utf-8",
        )

        self.temp_dir, _ = self.run_main(
            "id1,id2",
            {"id1": self.author("id1", 12), "id2": self.author("id2", 20)},
            peer_review=7,
            workdir=workdir,
            extra_args=("--openalex",),
            openalex_requests=[],
        )

        dist = self.temp_dir / "dist"
        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        id1_data = json.loads((dist / "id1" / "citation.json").read_text(encoding="utf-8"))
        id2_data = json.loads((dist / "id2" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(root_data, id1_data)
        self.assertEqual(root_data["web_of_science"]["peer_reviews"], 7)
        self.assertEqual(
            id1_data["google_scholar"]["publications"][0]["openalex"],
            {"id": "https://openalex.org/W1", "doi": None, "publication_date": "2026-03-01",
             "authors": ["A Author"], "venue": "Example Journal"},
        )
        self.assertIsNone(id2_data["google_scholar"]["publications"][0]["openalex"])

    def test_legacy_wos_overwrite_is_not_used(self):
        self.temp_dir, _ = self.run_main(
            "id1",
            {"id1": self.author("id1", 12)},
            extra_env={"WOS_OVERWRITE": "7"},
        )

        dist = self.temp_dir / "dist"
        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(root_data["web_of_science"]["status"], "skipped")
        self.assertFalse((dist / "review.svg").exists())
        self.assertIn(
            "PEER_REVIEW not provided",
            (self.temp_dir / "summary.md").read_text(encoding="utf-8"),
        )

    def test_later_profile_timeout_preserves_first_profile_update(self):
        def slow_id2():
            time.sleep(2)
            return self.author("id2", 20)

        self.temp_dir, _ = self.run_main(
            "id1,id2",
            {"id1": self.author("id1", 12), "id2": slow_id2},
            timeout=1,
        )

        dist = self.temp_dir / "dist"
        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        id1_data = json.loads((dist / "id1" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(root_data, id1_data)
        self.assertEqual(root_data["google_scholar"]["total_citations"], 12)
        self.assertTrue((dist / "id1" / "all.svg").exists())
        self.assertFalse((dist / "id2" / "citation.json").exists())
        self.assertEqual((self.temp_dir / "citation_updated.flag").read_text(), "true")

    def test_profile_larger_than_pipe_buffer_does_not_time_out(self):
        author = self.author("id1", sum(range(600)))
        author["publications"] = [
            {
                "author_pub_id": f"id1:paper{index}",
                "num_citations": index,
                "bib": {
                    "title": f"A reasonably long publication title number {index}",
                    "pub_year": "2026",
                    "citation": "Example Journal 12 (3), 45-67, 2026",
                    "author_line": "A Author, B Author, C Author, D Author, ...",
                },
                "citedby_url": f"https://scholar.google.com/scholar?cites={index:020d}",
            }
            for index in range(600)
        ]

        self.temp_dir, _ = self.run_main("id1", {"id1": author}, timeout=5)

        data = json.loads((self.temp_dir / "dist" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(data["google_scholar"]["status"], "success")
        self.assertEqual(len(data["google_scholar"]["publications"]), 600)

    def test_timeout_skips_remaining_profiles(self):
        def slow_id2():
            time.sleep(2)
            return self.author("id2", 20)

        self.temp_dir, output = self.run_main(
            "id1,id2,id3",
            {
                "id1": self.author("id1", 12),
                "id2": slow_id2,
                "id3": self.author("id3", 30),
            },
            timeout=1,
        )

        dist = self.temp_dir / "dist"
        self.assertTrue((dist / "id1" / "citation.json").exists())
        self.assertFalse((dist / "id2").exists())
        self.assertFalse((dist / "id3").exists())
        self.assertNotIn("Loading Google Scholar profile id3", output)
        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("Google Scholar (id3) | ❌ Failed", summary)
        self.assertIn("Skipped: Google Scholar stopped responding at id2", summary)

    def test_non_blocking_failure_does_not_skip_remaining_profiles(self):
        self.temp_dir, _ = self.run_main(
            "id1,id2",
            {"id1": RuntimeError("profile page could not be parsed"), "id2": self.author("id2", 20)},
        )

        self.assertTrue((self.temp_dir / "dist" / "id2" / "citation.json").exists())

    def test_badge_download_uses_timeout_and_preserves_existing_badge_on_http_error(self):
        self.temp_dir, _ = self.run_main(
            "id1,id2",
            {"id1": self.author("id1", 12), "id2": self.author("id2", 20)},
        )
        dist = self.temp_dir / "dist"
        old_all_svg = (dist / "id1" / "all.svg").read_bytes()

        badge_requests = []

        def fail_total_badge(url, response_cls):
            if "citations-14-" in url:
                return response_cls(url, status_code=502, content=b"<html>502</html>")
            return None

        self.run_main(
            "id1,id2",
            {"id1": self.author("id1", 14), "id2": self.author("id2", 22)},
            workdir=self.temp_dir,
            badge_handler=fail_total_badge,
            badge_requests=badge_requests,
        )

        self.assertTrue(badge_requests)
        for _, kwargs in badge_requests:
            self.assertGreater(kwargs.get("timeout", 0), 0)
        self.assertEqual((dist / "id1" / "all.svg").read_bytes(), old_all_svg)
        self.assertEqual((dist / "all.svg").read_bytes(), old_all_svg)
        self.assertIn(b"citations-7-", (dist / "id1" / "id1_paper.svg").read_bytes())
        self.assertIn(b"citations-7-", (dist / "id1_paper.svg").read_bytes())
        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        id2_data = json.loads((dist / "id2" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(root_data["google_scholar"]["total_citations"], 14)
        self.assertEqual(id2_data["google_scholar"]["total_citations"], 22)
        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("badge", summary.lower())

    def test_slow_badge_downloads_stop_at_run_budget_and_keep_previous_badges(self):
        self.temp_dir, _ = self.run_main(
            "id1,id2",
            {"id1": self.author("id1", 12), "id2": self.author("id2", 20)},
        )
        dist = self.temp_dir / "dist"
        old_id2_all_svg = (dist / "id2" / "all.svg").read_bytes()

        badge_requests = []
        clock_offset = [0.0]
        real_monotonic = time.monotonic

        def slow_badge(_url, _response_cls):
            # Each download appears to take 200 s without the test waiting.
            clock_offset[0] += 200
            return None

        with mock.patch("time.monotonic", lambda: real_monotonic() + clock_offset[0]):
            _, output = self.run_main(
                "id1,id2",
                {"id1": self.author("id1", 14), "id2": self.author("id2", 22)},
                workdir=self.temp_dir,
                badge_handler=slow_badge,
                badge_requests=badge_requests,
            )

        # id1's two downloads use up the budget, so id2 makes no request.
        self.assertEqual(len(badge_requests), 2)
        self.assertIn(b"citations-14-", (dist / "id1" / "all.svg").read_bytes())
        self.assertEqual((dist / "id2" / "all.svg").read_bytes(), old_id2_all_svg)
        id2_data = json.loads((dist / "id2" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(id2_data["google_scholar"]["total_citations"], 22)
        self.assertIn("Failed to generate badge all.svg for id2", output)
        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("2 badge download(s) failed", summary)

    def test_blocked_run_is_reported_to_the_workflow(self):
        def slow_id1():
            time.sleep(2)
            return self.author("id1", 12)

        self.temp_dir = Path(tempfile.mkdtemp(prefix="citation-badge-test-"))
        github_output = self.temp_dir / "github_output"

        self.run_main(
            "id1",
            {"id1": slow_id1},
            workdir=self.temp_dir,
            timeout=1,
            extra_env={"GITHUB_OUTPUT": str(github_output)},
        )
        self.assertEqual(github_output.read_text(), "blocked=true\n")

        github_output.unlink()
        self.run_main(
            "id1",
            {"id1": RuntimeError("profile page could not be parsed")},
            workdir=self.temp_dir,
            extra_env={"GITHUB_OUTPUT": str(github_output)},
        )
        self.assertEqual(github_output.read_text(), "blocked=false\n")

        github_output.unlink()
        self.run_main(
            "id1",
            {"id1": self.author("id1", 12)},
            workdir=self.temp_dir,
            extra_env={"GITHUB_OUTPUT": str(github_output)},
        )
        self.assertEqual(github_output.read_text(), "blocked=false\n")

    def test_failed_review_badge_request_leaves_existing_review_badge_untouched(self):
        self.temp_dir, _ = self.run_main(
            "id1",
            {"id1": self.author("id1", 12)},
            peer_review=7,
        )
        dist = self.temp_dir / "dist"
        old_review_svg = (dist / "id1" / "review.svg").read_bytes()

        def fail_review_badge(url, _response_cls):
            if "peer reviews-7-" in url:
                raise ConnectionError("shields connection reset")
            return None

        self.run_main(
            "id1",
            {"id1": RuntimeError("scholar down")},
            peer_review=7,
            workdir=self.temp_dir,
            badge_handler=fail_review_badge,
        )

        self.assertEqual((dist / "id1" / "review.svg").read_bytes(), old_review_svg)
        self.assertEqual((dist / "review.svg").read_bytes(), old_review_svg)
        self.assertEqual((self.temp_dir / "citation_updated.flag").read_text(), "false")
        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("| Peer review     | ❌ Failed|", summary)
        self.assertIn("shields connection reset", summary)

    def test_openalex_all_errors_shows_failed_status_and_reason_in_summary(self):
        openalex_requests = []

        self.temp_dir, _ = self.run_main(
            "id1",
            {"id1": self.author("id1", 12)},
            extra_args=("--openalex",),
            extra_env={"OPENALEX_API_KEY": "bad-key"},
            openalex_requests=openalex_requests,
            openalex_status_code=401,
        )

        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("| OpenAlex        | ❌ Failed|", summary)
        self.assertIn("1 errors", summary)
        self.assertIn("1 pending", summary)
        self.assertIn("HTTP 401 for /works", summary)

    def test_invalid_scholar_id_rejected_before_filesystem_changes(self):
        import main

        self.assertEqual(
            main.parse_scholar_ids(" -rpiDIoAAAAJ, _abc123,, -rpiDIoAAAAJ, WLN3QrAAAAAJ "),
            ["-rpiDIoAAAAJ", "_abc123", "WLN3QrAAAAAJ"],
        )
        for invalid in ("/abs/path", "../escape", ".", "..", "id1/sub", "id 1", "id1,../bad"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    main.parse_scholar_ids(invalid)

        root = Path(tempfile.mkdtemp(prefix="citation-badge-test-"))
        self.temp_dir = root
        outside = root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("safe", encoding="utf-8")

        workdir = root / "work"
        staging_marker = workdir / "dist" / ".staging" / "keep.txt"
        staging_marker.parent.mkdir(parents=True)
        staging_marker.write_text("existing-staging", encoding="utf-8")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                self.run_main(
                    f"id1,{outside}",
                    {"id1": self.author("id1", 12), str(outside): RuntimeError("boom")},
                    workdir=workdir,
                )

        self.assertEqual(ctx.exception.code, 2)
        self.assertIn(str(outside), stderr.getvalue())
        self.assertTrue((outside / "keep.txt").exists())
        self.assertTrue(staging_marker.exists())
        self.assertFalse((workdir / "dist" / "id1").exists())

        fresh_workdir = root / "fresh"
        fresh_workdir.mkdir()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                self.run_main(
                    "../bad",
                    {"../bad": RuntimeError("boom")},
                    workdir=fresh_workdir,
                )

        self.assertEqual(ctx.exception.code, 2)
        self.assertFalse((fresh_workdir / "dist").exists())

    def test_reordered_first_profile_failure_with_openalex_keeps_root_consistent(self):
        self.temp_dir, _ = self.run_main(
            "id1,id2",
            {"id1": self.author("id1", 12), "id2": self.author("id2", 24)},
        )
        dist = self.temp_dir / "dist"
        old_root_json = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        old_root_all_svg = (dist / "all.svg").read_bytes()

        openalex_requests = []
        self.run_main(
            "id2,id1",
            {"id2": RuntimeError("scholar timeout"), "id1": self.author("id1", 14)},
            workdir=self.temp_dir,
            extra_args=("--openalex",),
            openalex_requests=openalex_requests,
        )

        # id2 failed so the existing root (from id1) must stay consistent across
        # both citation.json and the SVG files even after OpenAlex enrichment.
        self.assertEqual(
            json.loads((dist / "citation.json").read_text(encoding="utf-8")),
            old_root_json,
        )
        self.assertEqual((dist / "all.svg").read_bytes(), old_root_all_svg)
        self.assertTrue((dist / "id1_paper.svg").exists())
        self.assertFalse((dist / "id2_paper.svg").exists())

        # Once id2 succeeds as first profile, root JSON (with OpenAlex) and SVGs
        # both move together to id2.
        self.run_main(
            "id2,id1",
            {"id2": self.author("id2", 26), "id1": self.author("id1", 14)},
            workdir=self.temp_dir,
            extra_args=("--openalex",),
            openalex_requests=[],
        )
        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        id2_data = json.loads((dist / "id2" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(root_data, id2_data)
        self.assertEqual(root_data["google_scholar"]["total_citations"], 26)
        self.assertIn("openalex", root_data["google_scholar"]["publications"][0])
        self.assertIn(b"citations-26-", (dist / "all.svg").read_bytes())
        self.assertTrue((dist / "id2_paper.svg").exists())
        self.assertFalse((dist / "id1_paper.svg").exists())

    def test_blocked_first_profile_with_openalex_still_updates_matching_root_json(self):
        self.temp_dir, _ = self.run_main(
            "id1,id2",
            {"id1": self.author("id1", 12), "id2": self.author("id2", 24)},
            extra_args=("--openalex",),
            openalex_requests=[],
        )
        dist = self.temp_dir / "dist"
        old_root_all_svg = (dist / "all.svg").read_bytes()
        initial_root = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        self.assertIsNone(initial_root["google_scholar"]["publications"][0]["openalex"])

        # Add a fresh OpenAlex cache entry between runs, then fail id1 on Scholar.
        cache_dir = dist / "id1" / "openalex"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "id1_paper.json").write_text(
            json.dumps(
                {
                    "status": "matched",
                    "author_pub_id": "id1:paper",
                    "scholar_title": "Paper id1",
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "openalex_id": "https://openalex.org/W1",
                    "doi": "https://doi.org/10.1/W1",
                    "title": "Paper id1",
                    "publication_date": "2026-03-01",
                    "publication_year": 2026,
                    "authors": ["A Author"],
                    "venue": "Example Journal",
                }
            ),
            encoding="utf-8",
        )

        self.run_main(
            "id1,id2",
            {"id1": RuntimeError("scholar timeout"), "id2": self.author("id2", 24)},
            workdir=self.temp_dir,
            extra_args=("--openalex",),
            openalex_requests=[],
        )

        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        id1_data = json.loads((dist / "id1" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(root_data, id1_data)
        self.assertEqual(
            root_data["google_scholar"]["publications"][0]["openalex"],
            {
                "id": "https://openalex.org/W1",
                "doi": "https://doi.org/10.1/W1",
                "publication_date": "2026-03-01",
                "authors": ["A Author"],
                "venue": "Example Journal",
            },
        )
        self.assertEqual((dist / "all.svg").read_bytes(), old_root_all_svg)
        self.assertEqual((self.temp_dir / "citation_updated.flag").read_text(), "true")

    def test_non_svg_badge_response_preserves_existing_badge(self):
        self.temp_dir, _ = self.run_main(
            "id1",
            {"id1": self.author("id1", 12)},
            peer_review=7,
        )
        dist = self.temp_dir / "dist"
        old_all_svg = (dist / "id1" / "all.svg").read_bytes()
        old_review_svg = (dist / "id1" / "review.svg").read_bytes()

        def mixed_badges(url, response_cls):
            if "citations-14-" in url:
                return response_cls(url, status_code=200, content=b"<html>Maintenance</html>")
            if "citations-7-" in url:
                return response_cls(url, status_code=200, content=b"  \n<svg>paper-7</svg>")
            if "peer reviews-8-" in url:
                return response_cls(url, status_code=200, content=b"   \n")
            return None

        _, output = self.run_main(
            "id1",
            {"id1": self.author("id1", 14)},
            peer_review=8,
            workdir=self.temp_dir,
            badge_handler=mixed_badges,
        )

        self.assertEqual((dist / "id1" / "all.svg").read_bytes(), old_all_svg)
        self.assertEqual((dist / "all.svg").read_bytes(), old_all_svg)
        self.assertEqual(
            (dist / "id1" / "id1_paper.svg").read_bytes(), b"  \n<svg>paper-7</svg>"
        )
        self.assertEqual(
            (dist / "id1_paper.svg").read_bytes(), b"  \n<svg>paper-7</svg>"
        )
        self.assertEqual((dist / "id1" / "review.svg").read_bytes(), old_review_svg)
        self.assertEqual((dist / "review.svg").read_bytes(), old_review_svg)
        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(root_data["google_scholar"]["total_citations"], 14)
        self.assertEqual(root_data["web_of_science"]["peer_reviews"], 7)
        self.assertIn("Failed to generate badge all.svg for id1", output)
        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("1 badge download(s) failed", summary)
        self.assertIn("| Peer review     | ❌ Failed|", summary)

    def test_inconsistent_total_citations_preserves_previous_data_without_blocking(self):
        self.temp_dir, _ = self.run_main(
            "id1,id2",
            {"id1": self.author("id1", 20), "id2": self.author("id2", 30)},
        )
        dist = self.temp_dir / "dist"
        old_root_all_svg = (dist / "all.svg").read_bytes()
        github_output = self.temp_dir / "github_output"

        broken_id1 = self.author("id1", 20)
        broken_id1["citedby"] = 0
        self.run_main(
            "id1,id2",
            {"id1": broken_id1, "id2": self.author("id2", 32)},
            workdir=self.temp_dir,
            extra_env={"GITHUB_OUTPUT": str(github_output)},
        )

        root_data = json.loads((dist / "citation.json").read_text(encoding="utf-8"))
        id1_data = json.loads((dist / "id1" / "citation.json").read_text(encoding="utf-8"))
        id2_data = json.loads((dist / "id2" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(root_data["google_scholar"]["total_citations"], 20)
        self.assertEqual(id1_data["google_scholar"]["total_citations"], 20)
        self.assertEqual((dist / "all.svg").read_bytes(), old_root_all_svg)
        self.assertEqual(id2_data["google_scholar"]["total_citations"], 32)
        self.assertEqual(github_output.read_text(), "blocked=false\n")
        summary = (self.temp_dir / "summary.md").read_text(encoding="utf-8")
        self.assertIn("Google Scholar (id1) | ⚠️ Stale", summary)
        self.assertIn("Unexpected error:", summary)

        # Real profiles with zero citations everywhere must still succeed.
        zero_empty = self.author("id3", 0)
        zero_empty["citedby5y"] = 0
        zero_empty["publications"] = []
        zero_with_pub = self.author("id4", 0)
        zero_with_pub["citedby5y"] = 0
        self.run_main(
            "id3,id4",
            {"id3": zero_empty, "id4": zero_with_pub},
            workdir=self.temp_dir,
        )
        id3_data = json.loads((dist / "id3" / "citation.json").read_text(encoding="utf-8"))
        id4_data = json.loads((dist / "id4" / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(id3_data["google_scholar"]["status"], "success")
        self.assertEqual(id3_data["google_scholar"]["total_citations"], 0)
        self.assertEqual(id4_data["google_scholar"]["status"], "success")
        self.assertEqual(id4_data["google_scholar"]["total_citations"], 0)


if __name__ == "__main__":
    unittest.main()
