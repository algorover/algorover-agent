"""Windows local launcher interpreter selection and orphaned-session cleanup."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

import local_debug_windows


class RepositoryPythonTests(unittest.TestCase):
    def test_checkout_venv_wins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            python = root / ".venv" / "Scripts" / "python.exe"
            python.parent.mkdir(parents=True)
            python.write_bytes(b"")
            with patch.object(local_debug_windows, "ROOT", root):
                self.assertEqual(local_debug_windows.repository_python(), python)

    def test_current_interpreter_is_used_when_checkout_venv_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            current = root / "python.exe"
            current.write_bytes(b"")
            with patch.object(local_debug_windows, "ROOT", root), \
                    patch.object(local_debug_windows.sys, "executable", str(current)):
                self.assertEqual(local_debug_windows.repository_python(), current)


class OrphanSessionTests(unittest.TestCase):
    def test_previous_session_selection_keeps_the_current_build(self) -> None:
        root = r"C:\code\AlgoRover\strategy-agent"
        processes = [
            {"pid": 1, "command": r"node C:\code\AlgoRover\strategy-agent\scripts\dev\local_repository_server.mjs repo 8765"},
            {"pid": 2, "command": r"C:\Users\mugi\bin\python3 C:/code/AlgoRover/strategy-agent/packaging/build_delivery.py local"},
            {"pid": 3, "command": r"C:\Users\mugi\bin\python3 C:/code/AlgoRover/strategy-agent/scripts/dev/local_debug_windows.py"},
            {"pid": 4, "command": r"node --env-file=C:\code\AlgoRover\strategy-agent\.local\algorover\local\server-env.windows --import tsx src/server.ts"},
            {"pid": 5, "command": r"C:\Users\mugi\bin\python3 C:/code/AlgoRover/strategy-agent/packaging/build_delivery.py release live"},
            {"pid": 6, "command": r"node C:\other\local_repository_server.mjs"},
            {"pid": 7, "command": r"C:\Users\mugi\bin\python3 C:/code/AlgoRover/strategy-agent/packaging/build_delivery.py local"},
        ]
        self.assertEqual(
            local_debug_windows.previous_session_pids(processes, root, {7}, include_delivery=True),
            [1, 2, 3, 4],
        )
        self.assertEqual(
            local_debug_windows.previous_session_pids(processes, root, {7}, include_delivery=False),
            [1, 3, 4],
        )

    def test_ancestor_disconnect_ignores_an_empty_chain_and_pid_reuse(self) -> None:
        self.assertFalse(local_debug_windows.ancestors_disconnected([], lambda pid: None))
        self.assertFalse(local_debug_windows.ancestors_disconnected([(4, 10)], lambda pid: (4, 10)))
        self.assertTrue(local_debug_windows.ancestors_disconnected([(4, 10)], lambda pid: None))
        self.assertTrue(local_debug_windows.ancestors_disconnected([(4, 10)], lambda pid: (4, 11)))

    @unittest.skipUnless(os.name == "nt", "windows process tree")
    def test_ancestor_pids_include_the_parent(self) -> None:
        ancestors = local_debug_windows.ancestor_pids()
        self.assertIsNotNone(ancestors)
        self.assertIn(os.getppid(), ancestors)

    @unittest.skipUnless(os.name == "nt", "windows process tree")
    def test_child_notices_when_its_parent_exits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            recorded = root / "recorded"
            result = root / "result"
            child = root / "child.py"
            child.write_text(textwrap.dedent("""
                import os, sys, time
                sys.path.insert(0, os.environ["DEV_DIR"])
                import local_debug_windows
                identities = local_debug_windows.ancestor_identities()
                open(os.environ["RECORDED"], "w", encoding="utf-8").write("ok")
                for _ in range(50):
                    if local_debug_windows.ancestors_disconnected(identities, local_debug_windows.process_identity):
                        open(os.environ["RESULT"], "w", encoding="utf-8").write("detached")
                        raise SystemExit(0)
                    time.sleep(0.1)
                open(os.environ["RESULT"], "w", encoding="utf-8").write("attached")
                raise SystemExit(1)
            """), encoding="utf-8")
            wrapper = root / "wrapper.py"
            wrapper.write_text(textwrap.dedent("""
                import os, subprocess, sys, time
                env = os.environ.copy()
                subprocess.Popen([sys.executable, env["CHILD"]], env=env)
                for _ in range(50):
                    if os.path.exists(env["RECORDED"]):
                        raise SystemExit(0)
                    time.sleep(0.1)
                raise SystemExit(1)
            """), encoding="utf-8")
            env = os.environ.copy()
            env.update(DEV_DIR=str(Path(local_debug_windows.__file__).resolve().parent), CHILD=str(child), RECORDED=str(recorded), RESULT=str(result))
            completed = subprocess.run([sys.executable, str(wrapper)], env=env, check=False, timeout=20)
            self.assertEqual(completed.returncode, 0)
            for _ in range(50):
                if result.is_file():
                    break
                time.sleep(0.1)
            self.assertEqual(result.read_text(encoding="utf-8") if result.is_file() else "", "detached")

    @unittest.skipUnless(os.name == "nt", "windows job")
    def test_job_kills_children_when_the_owner_exits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pid_file = root / "pid"
            status = root / "status"
            owner = root / "owner.py"
            owner.write_text(textwrap.dedent("""
                import os, subprocess, sys
                sys.path.insert(0, os.environ["DEV_DIR"])
                import local_debug_windows
                contained = local_debug_windows.contain_process_tree()
                open(os.environ["STATUS"], "w", encoding="utf-8").write("ok" if contained else "fail")
                if not contained:
                    raise SystemExit(0)
                proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                open(os.environ["PID_FILE"], "w", encoding="utf-8").write(str(proc.pid))
            """), encoding="utf-8")
            env = os.environ.copy()
            env.update(DEV_DIR=str(Path(local_debug_windows.__file__).resolve().parent), STATUS=str(status), PID_FILE=str(pid_file))
            subprocess.run([sys.executable, str(owner)], env=env, check=False, timeout=20)
            self.assertEqual(status.read_text(encoding="utf-8"), "ok")
            pid = int(pid_file.read_text(encoding="utf-8"))
            deadline = time.time() + 8
            while time.time() < deadline:
                if local_debug_windows.process_identity(pid) is None:
                    return
                time.sleep(0.2)
            subprocess.run(["taskkill.exe", "/PID", str(pid), "/F"], capture_output=True, check=False)
            self.fail("child survived the owner job")


if __name__ == "__main__":
    unittest.main()
