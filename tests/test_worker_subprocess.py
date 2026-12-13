import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from service.worker import WorkerShutdownError, run_worker_subprocess


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_until_dead(pid: int, timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_is_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_is_alive(pid)


class WorkerSubprocessHangTest(unittest.TestCase):
    temp_dir: Path = Path()
    extra_pids_to_cleanup: list[int] = []

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="citation-worker-test-"))
        self.extra_pids_to_cleanup = []

    def tearDown(self):
        for pid in self.extra_pids_to_cleanup:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _write_script(self, name: str, body: str) -> Path:
        script_path = self.temp_dir / name
        script_path.write_text(textwrap.dedent(body), encoding="utf-8")
        return script_path

    def test_timeout_kills_process_group_child_holding_pipes(self):
        child_pid_file = self.temp_dir / "child.pid"
        script = self._write_script(
            "fork_and_hang.py",
            f"""
            import os
            import sys
            import time

            pid = os.fork()
            if pid == 0:
                with open({str(child_pid_file)!r}, "w", encoding="utf-8") as f:
                    f.write(str(os.getpid()))
                print("child-alive", flush=True)
                time.sleep(5)
                os._exit(0)
            print("parent-alive", flush=True)
            time.sleep(5)
            """,
        )

        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            run_worker_subprocess(
                [sys.executable, str(script)],
                working_directory=str(self.temp_dir),
                timeout_seconds=1,
            )
        elapsed = time.monotonic() - started

        self.assertTrue(child_pid_file.exists(), "forked child should have started")
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        self.extra_pids_to_cleanup.append(child_pid)

        self.assertLess(elapsed, 2.5)
        self.assertTrue(
            _wait_until_dead(child_pid),
            f"forked child pid {child_pid} should have been killed on timeout",
        )

    def test_shutdown_kills_process_group_child_holding_pipes(self):
        child_pid_file = self.temp_dir / "shutdown_child.pid"
        script = self._write_script(
            "fork_and_wait.py",
            f"""
            import os
            import time

            pid = os.fork()
            if pid == 0:
                with open({str(child_pid_file)!r}, "w", encoding="utf-8") as f:
                    f.write(str(os.getpid()))
                print("child-started", flush=True)
                time.sleep(5)
                os._exit(0)
            time.sleep(5)
            """,
        )

        stop_event = threading.Event()

        def trigger_stop() -> None:
            deadline = time.monotonic() + 2.0
            while not child_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            stop_event.set()

        stopper = threading.Thread(target=trigger_stop, daemon=True)
        stopper.start()

        started = time.monotonic()
        with self.assertRaises(WorkerShutdownError):
            run_worker_subprocess(
                [sys.executable, str(script)],
                working_directory=str(self.temp_dir),
                timeout_seconds=10,
                stop_event=stop_event,
            )
        elapsed = time.monotonic() - started
        stopper.join(timeout=2)

        self.assertTrue(child_pid_file.exists(), "forked child should have started")
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        self.extra_pids_to_cleanup.append(child_pid)

        self.assertLess(elapsed, 2.5)
        self.assertTrue(
            _wait_until_dead(child_pid),
            f"forked child pid {child_pid} should have been terminated on shutdown",
        )

    def test_shutdown_escalates_to_sigkill_for_process_group_ignoring_sigterm(self):
        child_pid_file = self.temp_dir / "stubborn_child.pid"
        script = self._write_script(
            "fork_ignore_sigterm.py",
            f"""
            import os
            import signal
            import time

            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            pid = os.fork()
            if pid == 0:
                with open({str(child_pid_file)!r}, "w", encoding="utf-8") as f:
                    f.write(str(os.getpid()))
                print("stubborn-child", flush=True)
                time.sleep(5)
                os._exit(0)
            time.sleep(5)
            """,
        )

        stop_event = threading.Event()

        def trigger_stop() -> None:
            deadline = time.monotonic() + 2.0
            while not child_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            stop_event.set()

        stopper = threading.Thread(target=trigger_stop, daemon=True)
        stopper.start()

        started = time.monotonic()
        with patch("service.worker.SHUTDOWN_GRACE_SECONDS", 0.3):
            with self.assertRaises(WorkerShutdownError):
                run_worker_subprocess(
                    [sys.executable, str(script)],
                    working_directory=str(self.temp_dir),
                    timeout_seconds=10,
                    stop_event=stop_event,
                )
        elapsed = time.monotonic() - started
        stopper.join(timeout=2)

        self.assertTrue(child_pid_file.exists(), "forked child should have started")
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        self.extra_pids_to_cleanup.append(child_pid)

        self.assertLess(elapsed, 2.5)
        self.assertTrue(
            _wait_until_dead(child_pid),
            f"stubborn child pid {child_pid} should have been killed via SIGKILL",
        )

    def test_post_kill_wait_is_bounded_when_descendant_escapes_process_group(self):
        grandchild_pid_file = self.temp_dir / "grandchild.pid"
        script = self._write_script(
            "setsid_child.py",
            f"""
            import os
            import time

            pid = os.fork()
            if pid == 0:
                os.setsid()
                with open({str(grandchild_pid_file)!r}, "w", encoding="utf-8") as f:
                    f.write(str(os.getpid()))
                print("escaped-child", flush=True)
                time.sleep(5)
                os._exit(0)
            time.sleep(5)
            """,
        )

        started = time.monotonic()
        with patch("service.worker.POST_KILL_WAIT_SECONDS", 0.3, create=True):
            with self.assertRaises(subprocess.TimeoutExpired):
                run_worker_subprocess(
                    [sys.executable, str(script)],
                    working_directory=str(self.temp_dir),
                    timeout_seconds=1,
                )
        elapsed = time.monotonic() - started

        if grandchild_pid_file.exists():
            grandchild_pid = int(
                grandchild_pid_file.read_text(encoding="utf-8").strip()
            )
            self.extra_pids_to_cleanup.append(grandchild_pid)

        self.assertLess(elapsed, 2.5)


if __name__ == "__main__":
    unittest.main()
