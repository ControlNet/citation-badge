import ast
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import service.config as service_config
from service.config import (
    DEFAULT_PROFILE_OVERHEAD_SECONDS,
    DEFAULT_PROFILE_TIMEOUT_SECONDS,
    DEFAULT_WORKER_TIMEOUT_SECONDS,
    Settings,
    parse_scholar_ids,
)
from service.state import empty_status
from service.worker import PROFILE_TIMEOUT_SECONDS

MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"


def _read_main_int_constant(name: str) -> int:
    tree = ast.parse(MAIN_PATH.read_text(encoding="utf-8"), filename=str(MAIN_PATH))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    value = ast.literal_eval(node.value)
                    assert isinstance(value, int)
                    return value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            value = ast.literal_eval(node.value)
            assert isinstance(value, int)
            return value
    raise AssertionError(f"Constant {name} not found in {MAIN_PATH}")


class SettingsTest(unittest.TestCase):
    def test_parse_scholar_ids_rejects_invalid_ids(self):
        self.assertEqual(
            parse_scholar_ids(" -rpiDIoAAAAJ, _secondID, , -rpiDIoAAAAJ, VxAuxMwAAAAJ "),
            ["-rpiDIoAAAAJ", "_secondID", "VxAuxMwAAAAJ"],
        )

        invalid_inputs = [
            "/data",
            "../escape",
            "id1,a/b",
            ".hidden",
            "id 1",
            "id1,id2:extra",
            "id1\nid2",
        ]
        for raw in invalid_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    parse_scholar_ids(raw)

    def test_settings_refuses_invalid_scholar_id(self):
        for env in (
            {"SCHOLAR": "/data"},
            {"SCHOLAR": "id1,../escape", "WORKER_TIMEOUT_SECONDS": "90"},
        ):
            with self.subTest(env=env):
                with patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(ValueError):
                        Settings()

    def test_peer_review_reads_new_environment_name(self):
        with patch.dict(os.environ, {"PEER_REVIEW": " 12 "}, clear=True):
            settings = Settings()

        self.assertEqual(settings.peer_review, "12")
        self.assertTrue(settings.peer_review_enabled)
        self.assertTrue(settings.model_dump()["peer_review_configured"])

    def test_legacy_wos_overwrite_is_ignored(self):
        with patch.dict(os.environ, {"WOS_OVERWRITE": "12"}, clear=True):
            settings = Settings()

        self.assertEqual(settings.peer_review, "")
        self.assertFalse(settings.peer_review_enabled)
        self.assertFalse(settings.model_dump()["peer_review_configured"])

    def test_peer_review_controls_compatible_status_source(self):
        with patch.dict(os.environ, {"PEER_REVIEW": "12"}, clear=True):
            settings = Settings()
            status = empty_status(settings)

        self.assertEqual(
            set(status["sources"]),
            {"google_scholar", "web_of_science"},
        )
        self.assertTrue(status["sources"]["web_of_science"]["enabled"])

    def test_default_worker_timeout_exceeds_single_profile_timeout(self):
        with patch.dict(os.environ, {"SCHOLAR": "id1"}, clear=True):
            settings = Settings()

        self.assertGreater(settings.worker_timeout_seconds, PROFILE_TIMEOUT_SECONDS)

    def test_default_worker_timeout_scales_with_unique_configured_profiles(self):
        with patch.dict(os.environ, {"SCHOLAR": " id1, id2, , id1, id3 "}, clear=True):
            three_profiles = Settings()
        with patch.dict(os.environ, {"SCHOLAR": "id1,id2"}, clear=True):
            two_profiles = Settings()
        with patch.dict(os.environ, {"SCHOLAR": "id1,id2,id1"}, clear=True):
            two_profiles_dedup = Settings()
        with patch.dict(os.environ, {}, clear=True):
            no_profiles = Settings()

        self.assertGreater(
            three_profiles.worker_timeout_seconds,
            3 * PROFILE_TIMEOUT_SECONDS,
        )
        self.assertGreater(
            two_profiles.worker_timeout_seconds,
            2 * PROFILE_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            two_profiles.worker_timeout_seconds,
            two_profiles_dedup.worker_timeout_seconds,
        )
        self.assertGreater(no_profiles.worker_timeout_seconds, PROFILE_TIMEOUT_SECONDS)

    def test_default_badge_budget_matches_main_source(self):
        main_badge_budget = _read_main_int_constant("BADGE_BUDGET_SECONDS")
        self.assertEqual(
            getattr(service_config, "DEFAULT_BADGE_BUDGET_SECONDS", None),
            main_badge_budget,
        )

    def test_default_worker_timeout_includes_badge_budget_once(self):
        main_badge_budget = _read_main_int_constant("BADGE_BUDGET_SECONDS")
        with patch.dict(os.environ, {"SCHOLAR": "id1"}, clear=True):
            one_profile = Settings()
        with patch.dict(os.environ, {"SCHOLAR": "id1,id2"}, clear=True):
            two_profiles = Settings()

        self.assertGreater(
            one_profile.worker_timeout_seconds,
            PROFILE_TIMEOUT_SECONDS + main_badge_budget,
        )
        self.assertGreater(
            two_profiles.worker_timeout_seconds,
            2 * PROFILE_TIMEOUT_SECONDS + main_badge_budget,
        )
        self.assertEqual(
            two_profiles.worker_timeout_seconds - one_profile.worker_timeout_seconds,
            DEFAULT_PROFILE_TIMEOUT_SECONDS + DEFAULT_PROFILE_OVERHEAD_SECONDS,
        )
        self.assertEqual(
            one_profile.worker_timeout_seconds,
            DEFAULT_WORKER_TIMEOUT_SECONDS,
        )

    def test_worker_timeout_env_override_takes_precedence(self):
        with patch.dict(
            os.environ,
            {"SCHOLAR": "id1,id2,id3", "WORKER_TIMEOUT_SECONDS": "90"},
            clear=True,
        ):
            settings = Settings()

        self.assertEqual(settings.worker_timeout_seconds, 90)


if __name__ == "__main__":
    unittest.main()
