import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from service.promote import _is_managed_release, current_release_path, promote_release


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


if __name__ == "__main__":
    unittest.main()
