import argparse
import functools
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import time
import traceback
from datetime import datetime
from pathlib import Path

import requests
from scholarly import scholarly
from scholarly._proxy_generator import MaxTriesExceededException
from scholarly.publication_parser import PublicationParser

from openalex import (
    OpenAlexClient,
    carry_over_cache,
    enrich_profiles,
    merge_cache_into_citation,
)


DIST_DIR = Path("dist")
STAGING_DIR = DIST_DIR / ".staging"
# Only what the badges and citation.json use. The other sections (coauthors,
# public_access) cost extra Google Scholar requests per profile.
PROFILE_SECTIONS = ("basics", "indices", "counts", "publications")
BADGE_TIMEOUT_SECONDS = 30
# All badge downloads of one run share this budget. shields.io normally answers
# in about 0.1 s; once a slow shields.io has used the budget up, the remaining
# badges keep their previously published file.
BADGE_BUDGET_SECONDS = 300
SCHOLAR_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_badge_seconds_spent = 0.0


class ScholarProfileTimeout(TimeoutError):
    pass


def _keep_author_line(citation_pub):
    # scholarly keeps only the second gray line (venue) of a profile row and
    # drops the first one, which holds the (possibly truncated) author list.
    @functools.wraps(citation_pub)
    def wrapper(self, data, publication):
        publication = citation_pub(self, data, publication)
        gray_lines = data.find_all("div", class_="gs_gray")
        publication["bib"]["author_line"] = gray_lines[0].text if gray_lines else ""
        return publication

    return wrapper


PublicationParser._citation_pub = _keep_author_line(PublicationParser._citation_pub)


def _get_env_str(name: str) -> str | None:
    value = os.getenv(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def parse_scholar_ids(raw: str) -> list[str]:
    scholar_ids = []
    seen = set()
    for scholar_id in raw.split(","):
        scholar_id = scholar_id.strip()
        if not scholar_id:
            continue
        if not SCHOLAR_ID_PATTERN.fullmatch(scholar_id):
            raise ValueError(f"Invalid Google Scholar ID: {scholar_id!r}")
        if scholar_id in seen:
            continue
        scholar_ids.append(scholar_id)
        seen.add(scholar_id)
    return scholar_ids


def _new_citation_metadata() -> dict:
    return {
        "generated_at": datetime.now().isoformat(),
        "google_scholar": {
            "status": "not_attempted",
            "total_citations": 0,
            "5y_citations": 0,
            "total_hindex": 0,
            "5y_hindex": 0,
            "total_i10index": 0,
            "5y_i10index": 0,
            "cites_per_year": {},
            "publications": [],
            "error": None,
        },
        "web_of_science": {"status": "skipped", "peer_reviews": 0, "error": None},
    }


def _write_badge(path: Path, label: str, value: str, color: str) -> None:
    global _badge_seconds_spent
    if _badge_seconds_spent >= BADGE_BUDGET_SECONDS:
        raise TimeoutError(
            f"badge downloads already took {BADGE_BUDGET_SECONDS} s in this run"
        )
    started = time.monotonic()
    try:
        response = requests.get(
            f"https://img.shields.io/badge/{label}-{value}-_.svg?color={color}&style=flat-square",
            timeout=BADGE_TIMEOUT_SECONDS,
        )
    finally:
        _badge_seconds_spent += time.monotonic() - started
    response.raise_for_status()
    if not response.content.lstrip().startswith(b"<svg"):
        raise ValueError("badge response is not an SVG")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(response.content)


def _write_review_badge(output_dir: Path, review_count: str) -> None:
    _write_badge(output_dir / "review.svg", "peer reviews", review_count, "8A2BE2")


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Could not load previous citation data from {path}: {e}", flush=True)
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _has_successful_google_scholar(path: Path) -> bool:
    return _load_json(path).get("google_scholar", {}).get("status") == "success"


def _dist_snapshot() -> dict[str, str]:
    snapshot = {}
    if not DIST_DIR.exists():
        return snapshot

    for path in DIST_DIR.rglob("*"):
        if not path.is_file():
            continue
        relative_parts = path.relative_to(DIST_DIR).parts
        if relative_parts[0] in {".git", ".staging"}:
            continue
        snapshot[str(path.relative_to(DIST_DIR))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


def _fill_author_worker(author_seed: dict, sender) -> None:
    try:
        # scholarly sorts the sections list in place, so pass a fresh one.
        author = scholarly.fill(author_seed, sections=list(PROFILE_SECTIONS), sortby="year")
        sender.send(("success", author))
    except Exception as e:
        sender.send(("error", e.__class__.__name__, str(e), traceback.format_exc()))
    finally:
        sender.close()


def _fill_author_with_timeout(author_seed: dict, timeout_seconds: int) -> dict:
    context = multiprocessing.get_context("fork")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_fill_author_worker, args=(author_seed, sender))
    process.start()
    # Keep the child as the only writer, so its death shows up as EOF.
    sender.close()
    try:
        # Read before joining: a child sending more than the pipe buffer holds
        # cannot exit until the result is consumed.
        if not receiver.poll(timeout_seconds):
            process.terminate()
            raise ScholarProfileTimeout(
                f"Google Scholar profile timed out after {timeout_seconds} seconds"
            )
        try:
            result = receiver.recv()
        except EOFError:
            raise RuntimeError("Google Scholar profile worker exited without a result") from None
    finally:
        receiver.close()
        process.join(5)
        if process.is_alive():
            process.kill()
            process.join()

    if result[0] == "success":
        return result[1]

    _, error_name, error_message, remote_traceback = result
    if error_name == MaxTriesExceededException.__name__:
        raise MaxTriesExceededException(error_message)
    raise RuntimeError(f"{error_message}\n{remote_traceback}")


def generate_scholar_to_dir(
    scholar_id: str, output_dir: Path, profile_timeout_seconds: int
) -> dict:
    citation_metadata = _new_citation_metadata()

    try:
        author_seed = {
            "affiliation": "",
            "citedby": 0,
            "email_domain": "",
            "filled": [],
            "interests": [],
            "name": "",
            "scholar_id": scholar_id,
            "source": "",
            "url_picture": "",
            "container_type": "Author",
        }
        print(f"Loading Google Scholar profile {scholar_id}...", flush=True)
        print("Google Scholar profile found", flush=True)
        author = _fill_author_with_timeout(author_seed, profile_timeout_seconds)
        print("Google Scholar profile filled", flush=True)
        total_cite = author["citedby"]
        max_pub_cite = max(
            (pub["num_citations"] for pub in author["publications"]),
            default=0,
        )
        if total_cite < max_pub_cite:
            raise ValueError(
                f"Inconsistent citation counts: total {total_cite} "
                f"is lower than highest publication count {max_pub_cite}"
            )

        citation_metadata["google_scholar"]["status"] = "success"
        citation_metadata["google_scholar"]["total_citations"] = total_cite
        citation_metadata["google_scholar"]["5y_citations"] = author.get(
            "citedby5y", 0
        )
        citation_metadata["google_scholar"]["total_hindex"] = author.get("hindex", 0)
        citation_metadata["google_scholar"]["5y_hindex"] = author.get("hindex5y", 0)
        citation_metadata["google_scholar"]["total_i10index"] = author.get(
            "i10index", 0
        )
        citation_metadata["google_scholar"]["5y_i10index"] = author.get(
            "i10index5y", 0
        )
        citation_metadata["google_scholar"]["cites_per_year"] = author.get(
            "cites_per_year", {}
        )

        failed_badges = []
        try:
            _write_badge(output_dir / "all.svg", "citations", str(total_cite), "3388ee")
            print("All.svg generated", flush=True)
        except Exception as e:
            failed_badges.append("all.svg")
            print(f"Failed to generate badge all.svg for {scholar_id}: {e}", flush=True)

        publications_data = []
        for pub in author["publications"]:
            pub_id = pub["author_pub_id"].replace(":", "_")
            pub_cite = pub["num_citations"]
            publications_data.append(
                {
                    "author_pub_id": pub.get("author_pub_id", ""),
                    "title": pub.get("bib", {}).get("title", ""),
                    "year": pub.get("bib", {}).get("pub_year", ""),
                    "authors": pub.get("bib", {}).get("author_line", ""),
                    "venue": pub.get("bib", {}).get("citation", ""),
                    "citations": pub_cite,
                }
            )
            badge_name = f"{pub_id}.svg"
            try:
                _write_badge(output_dir / badge_name, "citations", str(pub_cite), "3388ee")
            except Exception as e:
                failed_badges.append(badge_name)
                print(
                    f"Failed to generate badge {badge_name} for {scholar_id}: {e}",
                    flush=True,
                )

        citation_metadata["google_scholar"]["publications"] = publications_data
        _write_json(output_dir / "citation.json", citation_metadata)
        print("All pub svg generated", flush=True)
        reason = f"Total citations: {total_cite}"
        if failed_badges:
            reason += f" ({len(failed_badges)} badge download(s) failed)"
        return {
            "success": True,
            "metadata": citation_metadata,
            "reason": reason,
            "failed_badges": failed_badges,
        }
    except MaxTriesExceededException:
        print(f"Max tries exceeded, skip google scholar badges for {scholar_id}", flush=True)
        citation_metadata["google_scholar"]["status"] = "failed"
        citation_metadata["google_scholar"]["error"] = "Max proxy retries exceeded"
        return {
            "success": False,
            "blocked": True,
            "metadata": citation_metadata,
            "reason": "Max proxy retries exceeded",
        }
    except ScholarProfileTimeout as e:
        print(f"{e}, skip google scholar badges for {scholar_id}", flush=True)
        citation_metadata["google_scholar"]["status"] = "failed"
        citation_metadata["google_scholar"]["error"] = str(e)
        return {
            "success": False,
            "blocked": True,
            "metadata": citation_metadata,
            "reason": str(e),
        }
    except Exception as e:
        print(
            f"An unexpected error occurred with Google Scholar profile {scholar_id}: {e}",
            flush=True,
        )
        traceback.print_exc()
        citation_metadata["google_scholar"]["status"] = "failed"
        citation_metadata["google_scholar"]["error"] = str(e)
        return {
            "success": False,
            "metadata": citation_metadata,
            "reason": f"Unexpected error: {e}",
        }


def _promote_profile(
    staged_profile_dir: Path,
    profile_dir: Path,
    preserve_badges: list[str] | tuple[str, ...] = (),
) -> None:
    carry_over_cache(profile_dir, staged_profile_dir)
    for badge_name in preserve_badges:
        previous_badge = profile_dir / badge_name
        if previous_badge.is_file():
            shutil.copy2(previous_badge, staged_profile_dir / badge_name)
    if profile_dir.exists():
        shutil.rmtree(profile_dir)
    shutil.move(str(staged_profile_dir), str(profile_dir))


def _mirror_first_profile_to_root(profile_dir: Path) -> None:
    for svg_path in DIST_DIR.glob("*.svg"):
        svg_path.unlink()

    for svg_path in profile_dir.glob("*.svg"):
        shutil.copy2(svg_path, DIST_DIR / svg_path.name)
    shutil.copy2(profile_dir / "citation.json", DIST_DIR / "citation.json")


def _profile_peer_review_metadata(
    peer_review_raw: str | None, first_profile_dir: Path | None
) -> tuple[dict, dict]:
    if peer_review_raw is None:
        return (
            {"status": "skipped", "peer_reviews": 0, "error": None},
            {"success": False, "reason": "PEER_REVIEW not provided"},
        )

    if first_profile_dir is None:
        return (
            {
                "status": "failed",
                "peer_reviews": 0,
                "error": "No successful first profile for PEER_REVIEW",
            },
            {
                "success": False,
                "reason": "No successful first profile for PEER_REVIEW",
            },
        )

    print(f"Using peer review count: {peer_review_raw}", flush=True)
    try:
        review_count = int(peer_review_raw)
        if review_count < 0:
            raise ValueError("PEER_REVIEW must be a non-negative integer")

        _write_review_badge(first_profile_dir, str(review_count))
        print("Review badge generated", flush=True)
        return (
            {"status": "success", "peer_reviews": review_count, "error": None},
            {"success": True, "reason": f"Peer reviews: {review_count}"},
        )
    except Exception as e:
        print(f"An error occurred during peer review processing: {e}", flush=True)
        return (
            {"status": "failed", "peer_reviews": 0, "error": str(e)},
            {"success": False, "reason": f"Peer Review Error: {e}"},
        )


def _select_profile_peer_review(
    previous_profile_data: dict, current_peer_review: dict
) -> dict:
    if current_peer_review["status"] == "success":
        return current_peer_review
    if previous_profile_data.get("web_of_science", {}).get("status") == "success":
        return previous_profile_data["web_of_science"]
    return current_peer_review


def _enrich_with_openalex(scholar_ids: list[str]) -> dict:
    profile_dirs = [
        DIST_DIR / scholar_id
        for scholar_id in scholar_ids
        if _has_successful_google_scholar(DIST_DIR / scholar_id / "citation.json")
    ]
    client = OpenAlexClient(requests.get, api_key=_get_env_str("OPENALEX_API_KEY"))
    try:
        summary = enrich_profiles(profile_dirs, client)
        print(f"OpenAlex enrichment: {summary}", flush=True)
    except Exception as e:
        print(f"An unexpected error occurred during OpenAlex enrichment: {e}", flush=True)
        traceback.print_exc()
        summary = {"status": "failed", "reason": f"Unexpected error: {e}"}

    # Merge whatever is cached, even after a partial or failed enrichment.
    for profile_dir in profile_dirs:
        merge_cache_into_citation(profile_dir)
    return summary


def _openalex_summary_row(openalex_status: dict) -> str:
    status = openalex_status["status"]
    if status == "complete":
        icon = "✅ Complete"
    elif status == "failed":
        icon = "❌ Failed"
    elif status == "budget_exhausted":
        icon = "⚠️ Budget exhausted"
    else:
        icon = "⚠️ Partial"
    if "matched" not in openalex_status:
        details = openalex_status["reason"]
    else:
        details = (
            f"{openalex_status['matched']} matched, {openalex_status['not_found']} not found, "
            f"{openalex_status['reused']} reused, {openalex_status['errors']} errors, "
            f"{openalex_status['pending']} pending"
        )
        if openalex_status["reason"]:
            details += f" ({openalex_status['reason']})"
    return f"| OpenAlex        | {icon:<8}| {details:<32} |\n"


def _save_update_flag(updated: bool) -> None:
    with open("citation_updated.flag", "w") as f:
        f.write("true" if updated else "false")


def _write_github_output(name: str, value: str) -> None:
    output_path = _get_env_str("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a") as output:
            output.write(f"{name}={value}\n")


def _write_summary(
    profile_statuses: list[dict],
    peer_review_status: dict,
    include_peer_review: bool,
    openalex_status: dict | None = None,
) -> None:
    summary_content = """
# Citation Badge Generation

| Source          | Status  | Details                          |
|-----------------|---------|----------------------------------|
"""
    for profile_status in profile_statuses:
        if profile_status["status"] == "success":
            icon = "✅ Success"
        elif profile_status["status"] == "stale":
            icon = "⚠️ Stale"
        else:
            icon = "❌ Failed"
        summary_content += (
            f"| Google Scholar ({profile_status['scholar_id']}) | {icon:<8}| "
            f"{profile_status['reason']:<32} |\n"
        )

    if include_peer_review:
        peer_review_icon = (
            "✅ Success" if peer_review_status["success"] else "❌ Failed"
        )
        summary_content += (
            f"| Peer review     | {peer_review_icon:<8}| "
            f"{peer_review_status['reason']:<32} |\n"
        )
    else:
        summary_content += (
            f"| Peer review     | ⚠️ Skipped | "
            f"{peer_review_status['reason']:<32} |\n"
        )

    if openalex_status is not None:
        summary_content += _openalex_summary_row(openalex_status)

    with open("summary.md", "w", encoding="utf-8") as f:
        f.write(summary_content)
    print("Summary written to summary.md", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Get citations from Google Scholar")
    parser.add_argument("--scholar", type=str, required=True, help="Google Scholar ID")
    parser.add_argument(
        "--timeout",
        type=int,
        required=True,
        help="Per-profile Google Scholar timeout in seconds",
    )
    parser.add_argument(
        "--gen_summary", action="store_true", help="Generate summary for github actions"
    )
    parser.add_argument(
        "--openalex",
        action="store_true",
        help="Enrich publications with OpenAlex metadata cached per paper",
    )
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be a positive number of seconds")

    try:
        scholar_ids = parse_scholar_ids(args.scholar)
    except ValueError as e:
        parser.error(str(e))
    if not scholar_ids:
        parser.error("--scholar must include at least one non-empty Google Scholar ID")

    DIST_DIR.mkdir(exist_ok=True)
    if STAGING_DIR.exists():
        shutil.rmtree(STAGING_DIR)
    initial_dist_snapshot = _dist_snapshot()
    STAGING_DIR.mkdir(parents=True, exist_ok=True)

    peer_review_raw = _get_env_str("PEER_REVIEW")
    profile_timeout_seconds = args.timeout
    profile_results = {}
    profile_statuses = []
    previous_profile_data = {}
    previous_profile_review = {}
    blocked_at = None

    for scholar_id in scholar_ids:
        staged_profile_dir = STAGING_DIR / scholar_id
        profile_dir = DIST_DIR / scholar_id
        previous_profile_data[scholar_id] = _load_json(profile_dir / "citation.json")
        review_path = profile_dir / "review.svg"
        if review_path.exists():
            previous_profile_review[scholar_id] = review_path.read_bytes()
        elif scholar_id == scholar_ids[0] and (DIST_DIR / "review.svg").exists():
            previous_profile_review[scholar_id] = (DIST_DIR / "review.svg").read_bytes()
        if blocked_at is None:
            result = generate_scholar_to_dir(
                scholar_id, staged_profile_dir, profile_timeout_seconds
            )
            if result.get("blocked"):
                blocked_at = scholar_id
        else:
            # Google Scholar blocks per client IP, so the remaining profiles
            # would only wait out the same timeout and keep hitting the block.
            reason = f"Skipped: Google Scholar stopped responding at {blocked_at}"
            print(f"{reason}, skip google scholar badges for {scholar_id}", flush=True)
            result = {"success": False, "reason": reason}
        profile_results[scholar_id] = result

        if result["success"]:
            _promote_profile(
                staged_profile_dir,
                profile_dir,
                preserve_badges=result.get("failed_badges", ()),
            )
            profile_statuses.append(
                {"scholar_id": scholar_id, "status": "success", "reason": result["reason"]}
            )
        else:
            if staged_profile_dir.exists():
                shutil.rmtree(staged_profile_dir)
            if _has_successful_google_scholar(profile_dir / "citation.json"):
                profile_statuses.append(
                    {
                        "scholar_id": scholar_id,
                        "status": "stale",
                        "reason": f"Refresh failed, previous data preserved ({result['reason']})",
                    }
                )
            else:
                profile_statuses.append(
                    {"scholar_id": scholar_id, "status": "failed", "reason": result["reason"]}
                )

    first_id = scholar_ids[0]
    first_result = profile_results[first_id]
    first_profile_dir = DIST_DIR / first_id
    first_profile_has_data = first_result["success"] or _has_successful_google_scholar(
        first_profile_dir / "citation.json"
    )
    current_peer_review, peer_review_status = _profile_peer_review_metadata(
        peer_review_raw, first_profile_dir if first_profile_has_data else None
    )

    should_refresh_root = first_result["success"] or (
        first_profile_has_data and peer_review_status["success"]
    )
    if should_refresh_root:
        first_profile_data = _load_json(first_profile_dir / "citation.json")
        selected_peer_review = _select_profile_peer_review(
            previous_profile_data[first_id], current_peer_review
        )
        first_profile_data["web_of_science"] = selected_peer_review
        if (
            selected_peer_review.get("status") == "success"
            and current_peer_review.get("status") != "success"
            and first_id in previous_profile_review
        ):
            (first_profile_dir / "review.svg").write_bytes(previous_profile_review[first_id])
        _write_json(first_profile_dir / "citation.json", first_profile_data)

    root_citation_path = DIST_DIR / "citation.json"
    first_citation_path = first_profile_dir / "citation.json"
    root_matches_first_profile = False
    if (
        not should_refresh_root
        and first_profile_has_data
        and root_citation_path.is_file()
        and first_citation_path.is_file()
    ):
        root_citation_data = _load_json(root_citation_path)
        root_matches_first_profile = (
            bool(root_citation_data)
            and root_citation_data == _load_json(first_citation_path)
        )

    openalex_status = _enrich_with_openalex(scholar_ids) if args.openalex else None

    if should_refresh_root:
        _mirror_first_profile_to_root(first_profile_dir)
        print("Citation metadata mirrored from first profile", flush=True)
    elif args.openalex and root_matches_first_profile:
        shutil.copy2(first_citation_path, root_citation_path)
        print("Citation metadata mirrored from first profile after OpenAlex enrichment", flush=True)
    elif not root_citation_path.exists():
        print(
            "No successful root Google Scholar data and no previous citation.json - "
            "skipping citation.json",
            flush=True,
        )
    else:
        print("No root citation metadata update - preserving existing citation.json", flush=True)

    if STAGING_DIR.exists():
        shutil.rmtree(STAGING_DIR)

    updated = _dist_snapshot() != initial_dist_snapshot
    _save_update_flag(updated)
    print(f"Citation update flag set to {str(updated).lower()}", flush=True)
    # build.yml repeats a blocked run on a fresh runner.
    _write_github_output("blocked", str(blocked_at is not None).lower())

    if args.gen_summary:
        _write_summary(
            profile_statuses,
            peer_review_status,
            peer_review_raw is not None,
            openalex_status,
        )


if __name__ == "__main__":
    main()
