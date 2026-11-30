from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from algorover.platform.file_lock import FileLock
from algorover.platform.process import CREATE_NO_WINDOW, no_window_flags


class FileLockTests(unittest.TestCase):
    def test_threads_serialize_instead_of_colliding(self) -> None:
        """Windows raised EDEADLK here; both platforms must simply queue up."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auth.lock"
            overlaps = []
            inside = 0
            guard = threading.Lock()

            def critical_section() -> None:
                nonlocal inside
                with FileLock(str(path)):
                    with guard:
                        inside += 1
                        overlaps.append(inside)
                    time.sleep(0.01)
                    with guard:
                        inside -= 1

            with ThreadPoolExecutor(max_workers=8) as pool:
                for future in [pool.submit(critical_section) for _ in range(24)]:
                    future.result()

            self.assertEqual(len(overlaps), 24)
            self.assertEqual(max(overlaps), 1)

    def test_same_thread_can_reacquire_without_deadlocking(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auth.lock"
            with FileLock(str(path)):
                with FileLock(str(path)):
                    pass
            # The OS lock is released once the outermost holder exits, so an
            # unrelated acquisition still succeeds.
            with FileLock(str(path)):
                pass

    def test_lock_is_released_after_a_failure_inside_the_block(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auth.lock"
            with self.assertRaises(RuntimeError):
                with FileLock(str(path)):
                    raise RuntimeError("boom")
            with FileLock(str(path)) as lock:
                self.assertIsNotNone(lock.handle)

    def test_distinct_paths_do_not_block_each_other(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = FileLock(str(Path(directory) / "a.lock"))
            second = FileLock(str(Path(directory) / "b.lock"))
            with first, second:
                pass


class NoWindowFlagTests(unittest.TestCase):
    def test_posix_gets_no_creation_flags(self) -> None:
        with patch("algorover.platform.process.os.name", "posix"):
            self.assertEqual(no_window_flags(), 0)
            self.assertEqual(no_window_flags(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0x200), 0)

    def test_windows_suppresses_the_console_and_keeps_extra_flags(self) -> None:
        with patch("algorover.platform.process.os.name", "nt"):
            self.assertEqual(no_window_flags(), CREATE_NO_WINDOW)
            self.assertEqual(no_window_flags(0x200), CREATE_NO_WINDOW | 0x200)


if __name__ == "__main__":
    unittest.main()
