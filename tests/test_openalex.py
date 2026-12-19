import contextlib
import io
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from openalex import (
    OpenAlexClient,
    carry_over_cache,
    enrich_profiles,
    merge_cache_into_citation,
)


NOW = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self.payload = payload if payload is not None else {}
        self.headers = headers if headers is not None else {"x-ratelimit-remaining": "9000"}

    def json(self):
        return self.payload


class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        self.headers.append(dict(headers or {}))
        if not self.responses:
            raise AssertionError(f"Unexpected OpenAlex request: {url} {params}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def work(title, year=2026, authors=("Zhixi Cai", "Hamid Rezatofighi"), work_id="W1", **extra):
    data = {
        "id": f"https://openalex.org/{work_id}",
        "doi": f"https://doi.org/10.1/{work_id}",
        "display_name": title,
        "publication_date": f"{year}-07-13",
        "publication_year": year,
        "authorships": [{"author": {"display_name": name}} for name in authors],
        "primary_location": {"source": {"display_name": "CVPR", "type": "conference"}},
        "type": "article",
    }
    data.update(extra)
    return data


def search_hit(*works, remaining="9000"):
    return FakeResponse(
        payload={"results": list(works)},
        headers={"x-ratelimit-remaining": remaining},
    )


def budget_exhausted():
    return FakeResponse(status_code=429, headers={"x-ratelimit-remaining": "0"})


def pub(pub_id, title, year="2026", authors="Z Cai, H Rezatofighi"):
    return {"author_pub_id": pub_id, "title": title, "year": year, "authors": authors}


class OpenAlexTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="openalex-test-"))
        self.sleeps = []

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def profile(self, scholar_id, publications):
        profile_dir = self.temp_dir / scholar_id
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "citation.json").write_text(
            json.dumps(
                {"google_scholar": {"status": "success", "publications": publications}}
            ),
            encoding="utf-8",
        )
        return profile_dir

    def record_path(self, profile_dir, pub_id):
        return profile_dir / "openalex" / f"{pub_id.replace(':', '_')}.json"

    def write_record(self, profile_dir, pub_id, record):
        path = self.record_path(profile_dir, pub_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")

    def read_record(self, profile_dir, pub_id):
        return json.loads(self.record_path(profile_dir, pub_id).read_text(encoding="utf-8"))

    def client(self, http, api_key="key"):
        return OpenAlexClient(http, api_key=api_key, sleep=self.sleeps.append)

    def enrich(self, profile_dirs, http, **kwargs):
        return enrich_profiles(profile_dirs, self.client(http, **kwargs), now=NOW)


class MatchingTest(OpenAlexTestCase):
    def test_new_publication_is_matched_and_written(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "LLM Planning: Two Dissociations")])
        http = FakeHttp([search_hit(work("LLM planning: two dissociations"))])

        summary = self.enrich([profile_dir], http)

        record = self.read_record(profile_dir, "id1:p1")
        self.assertEqual(record["status"], "matched")
        self.assertEqual(record["author_pub_id"], "id1:p1")
        self.assertEqual(record["openalex_id"], "https://openalex.org/W1")
        self.assertEqual(record["publication_date"], "2026-07-13")
        self.assertEqual(record["authors"], ["Zhixi Cai", "Hamid Rezatofighi"])
        self.assertEqual(record["venue"], "CVPR")
        self.assertEqual(record["fetched_at"], NOW.isoformat())
        self.assertEqual(summary["status"], "complete")
        self.assertEqual(summary["matched"], 1)
        self.assertEqual(http.headers[0], {"Authorization": "Bearer key"})
        self.assertNotIn("api_key", http.calls[0][1])

    def test_search_filter_strips_filter_syntax_characters(self):
        profile_dir = self.profile(
            "id1", [pub("id1:p1", "JRDB-AVR: Active, Visual|Reasoning")]
        )
        http = FakeHttp([search_hit()])

        self.enrich([profile_dir], http, api_key=None)

        url, params = http.calls[0]
        self.assertEqual(url, "https://api.openalex.org/works")
        self.assertEqual(params["filter"], "title.search:jrdb avr active visual reasoning")
        self.assertEqual(http.headers[0], {})

    def test_candidate_without_author_overlap_is_not_found(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "Same Title")])
        http = FakeHttp([search_hit(work("Same Title", authors=("Someone Else",)))])

        summary = self.enrich([profile_dir], http)

        record = self.read_record(profile_dir, "id1:p1")
        self.assertEqual(record["status"], "not_found")
        self.assertEqual(record["checked_at"], NOW.isoformat())
        self.assertEqual(summary["not_found"], 1)

    def test_candidate_with_distant_year_is_not_found(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "Same Title", year="2026")])
        http = FakeHttp([search_hit(work("Same Title", year=2020))])

        self.enrich([profile_dir], http)

        self.assertEqual(self.read_record(profile_dir, "id1:p1")["status"], "not_found")

    def test_closest_year_non_repository_candidate_wins(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "Same Title", year="2026")])
        arxiv = work(
            "Same Title",
            year=2025,
            work_id="W_ARXIV",
            primary_location={"source": {"display_name": "arXiv", "type": "repository"}},
        )
        published = work("Same Title", year=2026, work_id="W_PUB")
        http = FakeHttp([search_hit(arxiv, published)])

        self.enrich([profile_dir], http)

        record = self.read_record(profile_dir, "id1:p1")
        self.assertEqual(record["openalex_id"], "https://openalex.org/W_PUB")


class CacheTest(OpenAlexTestCase):
    def test_fresh_records_skip_api(self):
        profile_dir = self.profile(
            "id1", [pub("id1:p1", "Matched"), pub("id1:p2", "Missing")]
        )
        self.write_record(
            profile_dir,
            "id1:p1",
            {"status": "matched", "openalex_id": "https://openalex.org/W1",
             "fetched_at": (NOW - timedelta(days=29)).isoformat()},
        )
        self.write_record(
            profile_dir,
            "id1:p2",
            {"status": "not_found", "checked_at": (NOW - timedelta(days=6)).isoformat()},
        )
        http = FakeHttp([])

        summary = self.enrich([profile_dir], http)

        self.assertEqual(http.calls, [])
        self.assertEqual(summary["status"], "complete")

    def test_stale_not_found_is_retried(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "Late Paper")])
        self.write_record(
            profile_dir,
            "id1:p1",
            {"status": "not_found", "checked_at": (NOW - timedelta(days=8)).isoformat()},
        )
        http = FakeHttp([search_hit(work("Late Paper"))])

        self.enrich([profile_dir], http)

        self.assertEqual(self.read_record(profile_dir, "id1:p1")["status"], "matched")

    def test_stale_match_is_refreshed_with_free_lookup(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "Old Paper")])
        self.write_record(
            profile_dir,
            "id1:p1",
            {"status": "matched", "openalex_id": "https://openalex.org/W7",
             "fetched_at": (NOW - timedelta(days=31)).isoformat()},
        )
        http = FakeHttp([FakeResponse(payload=work("Old Paper", work_id="W8"))])

        self.enrich([profile_dir], http)

        self.assertEqual(http.calls[0][0], "https://api.openalex.org/works/W7")
        record = self.read_record(profile_dir, "id1:p1")
        self.assertEqual(record["openalex_id"], "https://openalex.org/W8")
        self.assertEqual(record["fetched_at"], NOW.isoformat())

    def test_corrupt_record_is_treated_as_missing(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "Paper")])
        path = self.record_path(profile_dir, "id1:p1")
        path.parent.mkdir(parents=True)
        path.write_text("{truncated", encoding="utf-8")
        http = FakeHttp([search_hit(work("Paper"))])

        self.enrich([profile_dir], http)

        self.assertEqual(self.read_record(profile_dir, "id1:p1")["status"], "matched")

    def test_coauthored_paper_reuses_other_profile_record(self):
        first = self.profile("id1", [pub("id1:p1", "Shared Paper")])
        second = self.profile("id2", [pub("id2:q1", "Shared  paper")])
        self.write_record(
            first,
            "id1:p1",
            {"status": "matched", "author_pub_id": "id1:p1", "scholar_title": "Shared Paper",
             "openalex_id": "https://openalex.org/W1", "fetched_at": NOW.isoformat()},
        )
        http = FakeHttp([])

        summary = self.enrich([first, second], http)

        record = self.read_record(second, "id2:q1")
        self.assertEqual(record["openalex_id"], "https://openalex.org/W1")
        self.assertEqual(record["author_pub_id"], "id2:q1")
        self.assertEqual(record["scholar_title"], "Shared  paper")
        self.assertEqual(summary["reused"], 1)

    def test_coauthored_paper_with_one_year_gap_reuses_other_profile_record(self):
        first = self.profile("id1", [pub("id1:p1", "Shared Paper", year="2023", authors="Z Cai, H Rezatofighi")])
        second = self.profile("id2", [pub("id2:q1", "Shared Paper", year="2023", authors="Z Cai, H Rezatofighi")])
        self.write_record(
            first,
            "id1:p1",
            {"status": "matched", "author_pub_id": "id1:p1", "scholar_title": "Shared Paper",
             "openalex_id": "https://openalex.org/W1", "publication_year": 2024,
             "authors": ["Zhixi Cai", "Hamid Rezatofighi"], "fetched_at": NOW.isoformat()},
        )
        http = FakeHttp([])

        summary = self.enrich([first, second], http)

        record = self.read_record(second, "id2:q1")
        self.assertEqual(record["openalex_id"], "https://openalex.org/W1")
        self.assertEqual(summary["reused"], 1)
        self.assertEqual(http.calls, [])

    def test_not_found_is_not_reused_across_profiles(self):
        first = self.profile("id1", [pub("id1:p1", "Shared Paper", year="2026", authors="A Alpha")])
        second = self.profile("id2", [pub("id2:q1", "Shared Paper", year="2026", authors="B Beta")])
        beta_work = work("Shared Paper", year=2026, authors=("Bob Beta",), work_id="W_BETA")
        http = FakeHttp([search_hit(beta_work), search_hit(beta_work)])

        summary = self.enrich([first, second], http)

        self.assertEqual(self.read_record(first, "id1:p1")["status"], "not_found")
        self.assertEqual(self.read_record(second, "id2:q1")["status"], "matched")
        self.assertEqual(self.read_record(second, "id2:q1")["openalex_id"], "https://openalex.org/W_BETA")
        self.assertEqual(summary["reused"], 0)
        self.assertEqual(len(http.calls), 2)

    def test_empty_normalized_title_is_never_reused(self):
        first = self.profile("id1", [pub("id1:p1", "---", year="2026")])
        second = self.profile("id2", [pub("id2:q1", "...", year="2026")])
        self.write_record(
            first,
            "id1:p1",
            {"status": "matched", "author_pub_id": "id1:p1", "scholar_title": "---",
             "openalex_id": "https://openalex.org/W1", "publication_year": 2026,
             "fetched_at": NOW.isoformat()},
        )
        http = FakeHttp([search_hit(work("", year=2026, work_id="W_EMPTY"))])

        summary = self.enrich([first, second], http)

        self.assertEqual(summary["reused"], 0)
        self.assertEqual(self.read_record(second, "id2:q1")["status"], "not_found")

    def test_same_title_with_different_year_or_authors_is_not_reused(self):
        first = self.profile("id1", [pub("id1:p1", "Editorial", year="2018", authors="A Alpha")])
        second = self.profile(
            "id2",
            [
                pub("id2:q1", "Editorial", year="2026", authors="A Alpha"),
                pub("id2:q2", "Editorial", year="2018", authors="B Beta"),
            ],
        )
        self.write_record(
            first,
            "id1:p1",
            {"status": "matched", "author_pub_id": "id1:p1", "scholar_title": "Editorial",
             "openalex_id": "https://openalex.org/W_OLD", "publication_year": 2018,
             "authors": ["Alice Alpha"], "fetched_at": NOW.isoformat()},
        )
        http = FakeHttp([
            search_hit(work("Editorial", year=2026, authors=("Alice Alpha",), work_id="W_2026")),
            search_hit(work("Editorial", year=2018, authors=("Bob Beta",), work_id="W_BETA")),
        ])

        summary = self.enrich([first, second], http)

        self.assertEqual(summary["reused"], 0)
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(self.read_record(second, "id2:q1")["openalex_id"], "https://openalex.org/W_2026")
        self.assertEqual(self.read_record(second, "id2:q2")["openalex_id"], "https://openalex.org/W_BETA")

    def test_carry_over_keeps_only_current_publications(self):
        old_dir = self.profile("id1", [])
        self.write_record(old_dir, "id1:kept", {"status": "matched"})
        self.write_record(old_dir, "id1:removed", {"status": "matched"})
        (old_dir / "openalex" / "id1_kept.json.tmp").write_text("partial", encoding="utf-8")
        staged_dir = self.temp_dir / "staged"
        staged_dir.mkdir()
        (staged_dir / "citation.json").write_text(
            json.dumps({"google_scholar": {"publications": [pub("id1:kept", "Kept")]}}),
            encoding="utf-8",
        )

        carry_over_cache(old_dir, staged_dir)

        self.assertEqual(
            sorted(p.name for p in (staged_dir / "openalex").iterdir()), ["id1_kept.json"]
        )

    def test_changed_publication_invalidates_cached_match_and_blocks_sharing(self):
        first = self.profile("id1", [pub("id1:p1", "First")])
        self.enrich([first], FakeHttp([search_hit(work("First", work_id="W_FIRST"))]))
        self.enrich([first], FakeHttp([]))
        cached_first = self.read_record(first, "id1:p1")
        self.assertEqual(cached_first["openalex_id"], "https://openalex.org/W_FIRST")

        # Scholar changes the publication title while keeping author_pub_id.
        self.profile("id1", [pub("id1:p1", "Second")])
        second = self.profile("id2", [pub("id2:q1", "Second")])

        # Merging before a fresh lookup must not attach the old work's DOI.
        merge_cache_into_citation(first)
        merged = json.loads((first / "citation.json").read_text(encoding="utf-8"))
        self.assertIsNone(merged["google_scholar"]["publications"][0]["openalex"])

        # Carrying over into a staged profile with the new title must drop the stale cache.
        staged_dir = self.temp_dir / "staged_changed"
        staged_dir.mkdir()
        (staged_dir / "citation.json").write_text(
            json.dumps({"google_scholar": {"publications": [pub("id1:p1", "Second")]}}),
            encoding="utf-8",
        )
        carry_over_cache(first, staged_dir)
        self.assertFalse((staged_dir / "openalex" / "id1_p1.json").exists())

        # Restoring the stale record and enriching must re-search instead of keeping or
        # sharing W_FIRST with id2.
        self.write_record(first, "id1:p1", cached_first)
        http = FakeHttp([search_hit(work("Second", work_id="W_SECOND"))])
        summary = self.enrich([first, second], http)

        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.calls[0][1]["filter"], "title.search:second")
        self.assertEqual(self.read_record(first, "id1:p1")["openalex_id"], "https://openalex.org/W_SECOND")
        self.assertEqual(self.read_record(second, "id2:q1")["openalex_id"], "https://openalex.org/W_SECOND")
        self.assertEqual(summary["reused"], 1)

    def test_matched_record_survives_openalex_title_and_year_changes_including_refresh(self):
        scholar_title = (
            "DifFUSER: Diffusion Model for Robust Multi-Sensor Fusion "
            "in 3D Object Detection and BEV Segmentation"
        )
        openalex_title = (
            "Diffusion Model for Robust Multi-sensor Fusion "
            "in 3D Object Detection and BEV Segmentation"
        )
        publication = pub("id1:p1", scholar_title, year="2022", authors="A Alpha, B Beta")
        profile_dir = self.profile("id1", [publication])
        record = {
            "status": "matched",
            "author_pub_id": "id1:p1",
            "scholar_title": scholar_title,
            "title": openalex_title,
            "publication_year": 2024,
            "publication_date": "2024-06-01",
            "authors": ["Alice Alpha", "Bob Beta"],
            "openalex_id": "https://openalex.org/W_DIFFUSER",
            "doi": "https://doi.org/10.1/W_DIFFUSER",
            "venue": "Example Journal",
            "type": "article",
            "fetched_at": (NOW - timedelta(days=5)).isoformat(),
        }
        self.write_record(profile_dir, "id1:p1", record)

        # Fresh record with unchanged scholar_title is merged, carried over, and
        # skipped by enrichment even when OpenAlex title and year differ.
        merge_cache_into_citation(profile_dir)
        merged = json.loads((profile_dir / "citation.json").read_text(encoding="utf-8"))
        self.assertEqual(
            merged["google_scholar"]["publications"][0]["openalex"]["doi"],
            "https://doi.org/10.1/W_DIFFUSER",
        )

        staged_dir = self.temp_dir / "staged_diffuser"
        staged_dir.mkdir()
        (staged_dir / "citation.json").write_text(
            json.dumps({"google_scholar": {"publications": [publication]}}),
            encoding="utf-8",
        )
        carry_over_cache(profile_dir, staged_dir)
        self.assertTrue((staged_dir / "openalex" / "id1_p1.json").exists())

        self.write_record(profile_dir, "id1:p1", record)
        http = FakeHttp([])
        summary = self.enrich([profile_dir], http)
        self.assertEqual(http.calls, [])
        self.assertEqual(summary["status"], "complete")
        self.assertEqual(
            self.read_record(profile_dir, "id1:p1")["doi"],
            "https://doi.org/10.1/W_DIFFUSER",
        )

        # Periodic 30-day refresh accepts the renamed/re-dated work for the same ID
        # without falling back to a title search.
        self.write_record(
            profile_dir,
            "id1:p1",
            {**record, "fetched_at": (NOW - timedelta(days=31)).isoformat()},
        )
        refreshed_work = work(
            openalex_title,
            year=2024,
            authors=("Alice Alpha", "Bob Beta"),
            work_id="W_DIFFUSER",
        )
        refresh_http = FakeHttp([FakeResponse(payload=refreshed_work)])
        refresh_summary = self.enrich([profile_dir], refresh_http)

        self.assertEqual(
            [url for url, _ in refresh_http.calls],
            ["https://api.openalex.org/works/W_DIFFUSER"],
        )
        refreshed = self.read_record(profile_dir, "id1:p1")
        self.assertEqual(refreshed["status"], "matched")
        self.assertEqual(refreshed["doi"], "https://doi.org/10.1/W_DIFFUSER")
        self.assertEqual(refreshed["title"], openalex_title)
        self.assertEqual(refreshed["fetched_at"], NOW.isoformat())
        self.assertEqual(refresh_summary["matched"], 1)


class MergeTest(OpenAlexTestCase):
    def test_merge_adds_openalex_summary_or_null_per_publication(self):
        profile_dir = self.profile(
            "id1",
            [pub("id1:matched", "A"), pub("id1:missing", "B"), pub("id1:none", "C")],
        )
        citation_path = profile_dir / "citation.json"
        citation = json.loads(citation_path.read_text(encoding="utf-8"))
        citation["web_of_science"] = {"status": "success", "peer_reviews": 7}
        citation_path.write_text(json.dumps(citation), encoding="utf-8")
        self.write_record(
            profile_dir,
            "id1:matched",
            {"status": "matched", "fetched_at": NOW.isoformat(),
             "openalex_id": "https://openalex.org/W1", "doi": "https://doi.org/10.1/W1",
             "title": "A", "publication_date": "2026-07-13", "publication_year": 2026,
             "authors": ["Zhixi Cai"], "venue": "CVPR", "type": "article"},
        )
        self.write_record(
            profile_dir, "id1:missing", {"status": "not_found", "checked_at": NOW.isoformat()}
        )

        merge_cache_into_citation(profile_dir)

        merged = json.loads(citation_path.read_text(encoding="utf-8"))
        publications = merged["google_scholar"]["publications"]
        self.assertEqual(
            publications[0]["openalex"],
            {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1/W1",
             "publication_date": "2026-07-13", "authors": ["Zhixi Cai"], "venue": "CVPR"},
        )
        self.assertIsNone(publications[1]["openalex"])
        self.assertIsNone(publications[2]["openalex"])
        self.assertEqual(publications[0]["title"], "A")
        self.assertEqual(merged["web_of_science"], {"status": "success", "peer_reviews": 7})


class BudgetTest(OpenAlexTestCase):
    def test_budget_exhausted_mid_run_keeps_completed_records(self):
        profile_dir = self.profile(
            "id1", [pub("id1:p1", "First"), pub("id1:p2", "Second"), pub("id1:p3", "Third")]
        )
        http = FakeHttp([search_hit(work("First")), budget_exhausted()])

        summary = self.enrich([profile_dir], http)

        self.assertEqual(summary["status"], "budget_exhausted")
        self.assertEqual(summary["matched"], 1)
        self.assertEqual(summary["pending"], 2)
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(
            sorted(p.name for p in (profile_dir / "openalex").iterdir()), ["id1_p1.json"]
        )

    def test_rate_limit_with_remaining_budget_is_retried(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "Paper")])
        per_second = FakeResponse(status_code=429, headers={"x-ratelimit-remaining": "500"})
        http = FakeHttp([per_second, search_hit(work("Paper"))])

        summary = self.enrich([profile_dir], http)

        self.assertEqual(summary["status"], "complete")
        self.assertEqual(self.sleeps, [1])
        self.assertEqual(http.headers, [{"Authorization": "Bearer key"}] * 2)
        self.assertEqual(self.read_record(profile_dir, "id1:p1")["status"], "matched")

    def test_rate_limit_requiring_more_credits_than_remaining_is_budget(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "Paper")])
        response = FakeResponse(
            status_code=429,
            headers={"x-ratelimit-remaining": "5", "x-ratelimit-credits-required": "10"},
        )
        http = FakeHttp([response])

        summary = self.enrich([profile_dir], http)

        self.assertEqual(summary["status"], "budget_exhausted")
        self.assertEqual(self.sleeps, [])

    def test_search_is_skipped_when_remaining_is_below_search_cost(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "First"), pub("id1:p2", "Second")])
        http = FakeHttp([search_hit(work("First"), remaining="5")])

        summary = self.enrich([profile_dir], http)

        self.assertEqual(len(http.calls), 1)
        self.assertEqual(summary["status"], "budget_exhausted")
        self.assertEqual(summary["pending"], 1)

    def test_budget_is_shared_round_robin_across_profiles(self):
        first = self.profile("id1", [pub("id1:p1", "A1"), pub("id1:p2", "A2")])
        second = self.profile("id2", [pub("id2:p1", "B1"), pub("id2:p2", "B2")])
        http = FakeHttp([search_hit(work("A1")), search_hit(work("B1")), budget_exhausted()])

        self.enrich([first, second], http)

        self.assertTrue(self.record_path(first, "id1:p1").exists())
        self.assertTrue(self.record_path(second, "id2:p1").exists())
        self.assertFalse(self.record_path(first, "id1:p2").exists())

    def test_paid_request_cap_stops_run(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "First"), pub("id1:p2", "Second")])
        http = FakeHttp([search_hit(work("First"))])
        client = OpenAlexClient(http, api_key="key", max_paid_requests=1)

        summary = enrich_profiles([profile_dir], client, now=NOW)

        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["pending"], 1)

    def test_network_error_skips_publication_without_leaking_url(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "First"), pub("id1:p2", "Second")])
        leaky = ConnectionError("https://api.openalex.org/works?api_key=secret")
        http = FakeHttp([leaky, search_hit(work("Second"))])

        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            summary = self.enrich([profile_dir], http)

        self.assertEqual(summary["errors"], 1)
        self.assertTrue(self.record_path(profile_dir, "id1:p2").exists())
        self.assertNotIn("secret", stdout.getvalue())

    def test_server_error_skips_publication_and_continues(self):
        profile_dir = self.profile("id1", [pub("id1:p1", "First"), pub("id1:p2", "Second")])
        http = FakeHttp([FakeResponse(status_code=500), search_hit(work("Second"))])

        summary = self.enrich([profile_dir], http)

        self.assertFalse(self.record_path(profile_dir, "id1:p1").exists())
        self.assertTrue(self.record_path(profile_dir, "id1:p2").exists())
        self.assertEqual(summary["status"], "partial")
        self.assertIn("500", summary["reason"])
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(summary["pending"], 1)

    def test_all_lookup_errors_report_failed_with_reason(self):
        profile_dir = self.profile(
            "id1", [pub("id1:p1", "First"), pub("id1:p2", "Second")]
        )
        http = FakeHttp([FakeResponse(status_code=401), FakeResponse(status_code=401)])

        with contextlib.redirect_stdout(io.StringIO()):
            summary = self.enrich([profile_dir], http)

        self.assertEqual(summary["status"], "failed")
        self.assertIn("401", summary["reason"])
        self.assertEqual(summary["errors"], 2)
        self.assertEqual(summary["pending"], 2)


if __name__ == "__main__":
    unittest.main()
