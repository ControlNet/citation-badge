import os
import unittest
from unittest.mock import patch

from service.config import Settings, parse_scholar_ids
from service.state import empty_status
from service.worker import PROFILE_TIMEOUT_SECONDS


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
