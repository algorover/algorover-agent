"""Isolated candidate cleanup: bounded re-checks of the same instance, failure evidence kept, stop target unchanged."""

from pathlib import Path
import subprocess
import unittest
import os
import tempfile
from unittest.mock import patch

import accept_candidate


class CandidateCleanupTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Unix socket isolation is POSIX-only")
    def test_candidate_socket_cannot_collide_with_the_users_local_service(self):
        from algorover_core.trading.endpoints import supervisor_address
        with tempfile.TemporaryDirectory() as directory:
            env = accept_candidate.isolated_environment(Path(directory))
            with patch.dict(os.environ, {}, clear=True):
                original = supervisor_address("local")
            with patch.dict(os.environ, env, clear=True):
                isolated = supervisor_address("local")
            self.assertNotEqual(original, isolated)
            self.assertTrue("xdg-" in isolated or Path(isolated).is_relative_to(Path(env["XDG_RUNTIME_DIR"])))
            self.assertEqual(Path(env["XDG_RUNTIME_DIR"]).stat().st_mode & 0o777, 0o700)

    def test_a_slow_exit_is_rechecked_with_the_same_owner_and_evidence(self):
        command = ["stop", "--runtime-home", "/owned/home"]
        report = {}
        results = [subprocess.CompletedProcess([], 1, "", "host_stop_failed"),
                   subprocess.CompletedProcess([], 0, '{"running":false}', "")]
        with patch.object(accept_candidate.subprocess, "run", side_effect=results) as run, patch.object(
                accept_candidate.time, "sleep"):
            outcome = accept_candidate.stop_candidate_command("/node", Path("/owned/bootstrap.mjs"), command, {}, report)
        self.assertEqual(outcome.returncode, 0)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])
        self.assertEqual(report["cleanup_steps"][0]["stderr"], "host_stop_failed")
        self.assertEqual([s["returncode"] for s in report["cleanup_steps"]], [1, 0])

    def test_failed_cleanup_is_bounded_and_keeps_every_result(self):
        report = {}
        with patch.object(accept_candidate.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, "", "still_owned")) as run, patch.object(accept_candidate.time, "sleep"):
            outcome = accept_candidate.stop_candidate_command("/node", Path("/owned/bootstrap.mjs"), ["stop"], {}, report)
        self.assertEqual(outcome.returncode, 1)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(len(report["cleanup_steps"]), 3)


if __name__ == "__main__":
    unittest.main()
