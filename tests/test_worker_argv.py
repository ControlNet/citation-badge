import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from service.config import Settings
from service.server import ServiceRuntime, create_server
from service.storage import ensure_state_layout
from service.worker import build_worker_argv


class WorkerArgvTest(unittest.TestCase):
    def test_worker_argv_passes_fixed_profile_timeout(self):
        argv = build_worker_argv(
            scholar="id1",
            python_executable="python",
            script_path="main.py",
        )

        self.assertEqual(
            argv,
            ["python", "main.py", "--scholar=id1", "--timeout", "180"],
        )

    def test_worker_argv_keeps_dash_prefixed_scholar_id_as_value(self):
        argv = build_worker_argv(
            scholar="-rpiDIoAAAAJ,VxAuxMwAAAAJ",
            python_executable="python",
            script_path="main.py",
        )

        self.assertIn("--scholar=-rpiDIoAAAAJ,VxAuxMwAAAAJ", argv)

    def test_worker_defaults_to_running_python_executable(self):
        argv = build_worker_argv(scholar="id1", script_path="main.py")
        self.assertEqual(argv[0], sys.executable)

        temp_dir = tempfile.mkdtemp(prefix="citation-python-default-")
        self.addCleanup(shutil.rmtree, temp_dir, ignore_errors=True)
        with patch.dict(
            os.environ,
            {
                "APP_HOST": "127.0.0.1",
                "APP_PORT": "0",
                "STATE_DIR": temp_dir,
                "SCHOLAR": "id1",
                "REFRESH_ON_STARTUP": "false",
            },
            clear=True,
        ):
            settings = Settings()

        layout = ensure_state_layout(settings.state_dir, settings=settings)
        runtime = ServiceRuntime(settings=settings, state_layout=layout)
        self.assertEqual(runtime.worker_python_executable, sys.executable)

        server = create_server(settings)
        self.addCleanup(server.server_close)
        self.assertEqual(server.runtime.worker_python_executable, sys.executable)


if __name__ == "__main__":
    unittest.main()
