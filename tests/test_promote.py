import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import service.promote as promote_module
from service.promote import (
    _is_managed_release,
    current_release_path,
    promote_release,
    validate_staged_release,
)


class PromoteReleaseTest(unittest.TestCase):
    temp_dir: Path = Path()

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="citation-promote-test-"))

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _stage_run(self, run_name: str, citations: int) -> Path:
        staged = self.temp_dir / run_name
        dist = staged / "dist"
        dist.mkdir(parents=True)
        (dist / "citation.json").write_text(
            json.dumps(
                {
                    "google_scholar": {"status": "success", "total_citations": citations},
                    "web_of_science": {"status": "skipped", "peer_reviews": 0},
                }
            ),
            encoding="utf-8",
        )
        (dist / "all.svg").write_text(f"<svg>{citations}</svg>", encoding="utf-8")
        return staged

    def test_promote_deletes_previous_releases_when_state_dir_is_a_symlink(self):
        real_state = self.temp_dir / "real_state"
        real_state.mkdir()
        link_state = self.temp_dir / "link_state"
        os.symlink(real_state, link_state)

        for idx in range(1, 4):
            staged = self._stage_run(f"run-{idx}", idx * 10)
            promote_release(str(link_state), str(staged))

        releases_dir = real_state / "releases"
        remaining = sorted(entry.name for entry in releases_dir.iterdir())
        self.assertEqual(remaining, ["run-3"])
        self.assertEqual(
            current_release_path(str(link_state)),
            os.path.realpath(str(releases_dir / "run-3")),
        )

    def test_promote_does_not_delete_unmanaged_previous_release(self):
        real_state = self.temp_dir / "real_state"
        real_state.mkdir()
        link_state = self.temp_dir / "link_state"
        os.symlink(real_state, link_state)

        external = self.temp_dir / "external_release"
        (external / "dist").mkdir(parents=True)
        os.symlink(external, real_state / "current")

        staged = self._stage_run("run-1", 10)
        promote_release(str(link_state), str(staged))

        self.assertTrue(external.is_dir())

    def test_is_managed_release_rejects_releases_dir_itself(self):
        real_state = self.temp_dir / "real_state"
        (real_state / "releases").mkdir(parents=True)
        link_state = self.temp_dir / "link_state"
        os.symlink(real_state, link_state)

        self.assertFalse(
            _is_managed_release(
                str(link_state / "releases"),
                str(real_state / "releases"),
            )
        )
        self.assertFalse(
            _is_managed_release(
                str(real_state / "releases"),
                str(real_state / "releases"),
            )
        )


    def test_validate_staged_release_accepts_complete_profile_only_release_and_rejects_broken_ones(self):
        # Complete successful secondary profile without root is valid.
        valid_profile_only = self.temp_dir / "profile-only-ok"
        profile_dir = valid_profile_only / "dist" / "id2"
        profile_dir.mkdir(parents=True)
        (profile_dir / "citation.json").write_text(
            json.dumps({"google_scholar": {"status": "success", "total_citations": 20}}),
            encoding="utf-8",
        )
        (profile_dir / "all.svg").write_text("<svg>20</svg>", encoding="utf-8")
        self.assertTrue(validate_staged_release(str(valid_profile_only)))

        # Missing all.svg in profile directory is rejected.
        missing_svg = self.temp_dir / "profile-missing-svg"
        (missing_svg / "dist" / "id2").mkdir(parents=True)
        (missing_svg / "dist" / "id2" / "citation.json").write_text(
            json.dumps({"google_scholar": {"status": "success", "total_citations": 20}}),
            encoding="utf-8",
        )
        self.assertFalse(validate_staged_release(str(missing_svg)))

        # Failed profile status is rejected.
        failed_profile = self.temp_dir / "profile-failed-status"
        (failed_profile / "dist" / "id2").mkdir(parents=True)
        (failed_profile / "dist" / "id2" / "citation.json").write_text(
            json.dumps({"google_scholar": {"status": "failed", "total_citations": 0}}),
            encoding="utf-8",
        )
        (failed_profile / "dist" / "id2" / "all.svg").write_text("<svg>0</svg>", encoding="utf-8")
        self.assertFalse(validate_staged_release(str(failed_profile)))

        # Hidden directory like .staging does not count as a valid profile.
        hidden_dir = self.temp_dir / "hidden-dir"
        (hidden_dir / "dist" / ".staging").mkdir(parents=True)
        (hidden_dir / "dist" / ".staging" / "citation.json").write_text(
            json.dumps({"google_scholar": {"status": "success", "total_citations": 20}}),
            encoding="utf-8",
        )
        (hidden_dir / "dist" / ".staging" / "all.svg").write_text("<svg>20</svg>", encoding="utf-8")
        self.assertFalse(validate_staged_release(str(hidden_dir)))

        # Partial or corrupt root artifacts are rejected even if a valid profile exists.
        partial_root = self.temp_dir / "partial-root"
        (partial_root / "dist" / "id2").mkdir(parents=True)
        (partial_root / "dist" / "id2" / "citation.json").write_text(
            json.dumps({"google_scholar": {"status": "success", "total_citations": 20}}),
            encoding="utf-8",
        )
        (partial_root / "dist" / "id2" / "all.svg").write_text("<svg>20</svg>", encoding="utf-8")
        (partial_root / "dist" / "citation.json").write_text("{not-json", encoding="utf-8")
        self.assertFalse(validate_staged_release(str(partial_root)))

    def test_promote_removes_orphaned_release_when_pointer_switch_fails(self):
        # Case 1: existing current pointer is an ordinary directory.
        state_dir = self.temp_dir / "state-dir-pointer"
        (state_dir / "current").mkdir(parents=True)

        for idx in (1, 2):
            staged = self._stage_run(f"orphan-dir-{idx}", idx * 10)
            with self.assertRaises(RuntimeError):
                promote_release(str(state_dir), str(staged))

        self.assertEqual(list((state_dir / "releases").iterdir()), [])

        # Case 2: symlink creation fails after the release directory is copied.
        state_symlink = self.temp_dir / "state-symlink-fail"
        state_symlink.mkdir()
        staged_symlink = self._stage_run("orphan-symlink", 30)
        with patch(
            "service.promote.os.symlink",
            side_effect=OSError("Operation not supported"),
        ):
            with self.assertRaises(OSError):
                promote_release(str(state_symlink), str(staged_symlink))

        self.assertEqual(list((state_symlink / "releases").iterdir()), [])

        # Case 3: if the release already became current before an error, keep it.
        state_switched = self.temp_dir / "state-switched"
        state_switched.mkdir()
        staged_switched = self._stage_run("switched-keep", 40)
        real_switch = promote_module._atomic_switch_current

        def switch_then_raise(current_pointer: str, release_dir: str) -> None:
            real_switch(current_pointer, release_dir)
            raise OSError("post-switch failure")

        with patch(
            "service.promote._atomic_switch_current",
            side_effect=switch_then_raise,
        ):
            with self.assertRaises(OSError):
                promote_release(str(state_switched), str(staged_switched))

        expected_release = state_switched / "releases" / "switched-keep"
        self.assertTrue(expected_release.is_dir())
        self.assertEqual(
            current_release_path(str(state_switched)),
            os.path.realpath(str(expected_release)),
        )


if __name__ == "__main__":
    unittest.main()
