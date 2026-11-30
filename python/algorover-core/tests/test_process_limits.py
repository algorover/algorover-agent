"""Open-file limit of long-running processes."""

from __future__ import annotations

import subprocess
import sys
import unittest


@unittest.skipIf(sys.platform == "win32", "no RLIMIT_NOFILE on Windows")
class OpenFileLimitTests(unittest.TestCase):
    def test_a_low_soft_limit_is_raised_but_not_above_the_hard_limit(self) -> None:
        # A child with launchd's default soft limit (256) and a hard limit of 1024.
        script = (
            "import resource; resource.setrlimit(resource.RLIMIT_NOFILE, (256, 1024));"
            "from algorover_core.process_limits import raise_open_file_limit;"
            "print(raise_open_file_limit(4096), resource.getrlimit(resource.RLIMIT_NOFILE)[0])"
        )
        output = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(output, ["1024", "1024"])


if __name__ == "__main__":
    unittest.main()
