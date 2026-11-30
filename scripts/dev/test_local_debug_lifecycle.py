"""Execute the real shell lifecycle functions with a fake Node, never a user Host."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SOURCE = Path(__file__).with_name("local_debug.sh").read_text()
FUNCTIONS = SOURCE[SOURCE.index("runtime_control() {"):SOURCE.index("trap cleanup EXIT")]
START_DASHBOARD = SOURCE[SOURCE.index("start_dashboard() {"):SOURCE.index("# Bootstrap update starts the Runtime Host")]


class LocalLifecycleTests(unittest.TestCase):
    def environment(self, root):
        node = root / "node"
        node.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        node.chmod(0o755)
        env = dict(os.environ, PATH=f"{root}{os.pathsep}{os.environ.get('PATH', '')}")
        for key in ("LIVE_BOOTSTRAP", "LIVE_RUNTIME_ROOT", "LIVE_STATE_ROOT", "DEBUG_ROOT"):
            env[key] = str(root / (key.lower() + " with space"))
        env["SERVER_ORIGIN"] = "http://127.0.0.1:18080"
        return env

    def test_runtime_control_binds_the_local_live_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            env = self.environment(Path(temporary))
            result = subprocess.run(["bash", "-c", FUNCTIONS + '\nruntime_control stop'], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            args = result.stdout.splitlines()
            self.assertEqual(args[:2], [env["LIVE_BOOTSTRAP"], "stop"])
            self.assertEqual(args[args.index("--product") + 1], "live")
            self.assertEqual(args[args.index("--environment") + 1], "local")
            self.assertEqual(args[args.index("--runtime-home") + 1], env["LIVE_RUNTIME_ROOT"])
            self.assertEqual(args[args.index("--live-state-root") + 1], env["LIVE_STATE_ROOT"])
            self.assertEqual(args[args.index("--marketplace-origin") + 1], env["SERVER_ORIGIN"])
            self.assertNotIn("--research-state-root", args)

    def test_cleanup_failure_is_reported_and_changes_success_exit_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = self.environment(root)
            (root / "node").write_text('#!/bin/sh\necho "AlgoRover bootstrap: host_stop_failed" >&2\nexit 7\n')
            pointer = Path(env["LIVE_RUNTIME_ROOT"]) / "runtime/current.json"
            pointer.parent.mkdir(parents=True)
            pointer.write_text("{}")
            script = FUNCTIONS + '\nPIDS=(); LOCAL_SERVER_ENV=""; true; cleanup; exit $?'
            result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("host_stop_failed", result.stderr)
            self.assertTrue(pointer.exists())

    def test_dashboard_start_updates_the_runtime_before_opening_the_dashboard(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            node = root / "node"
            node.write_text(
                "#!/bin/sh\n"
                "printf 'start %s\\n' \"$1\" >> \"$EVENT_LOG\"\n"
                "printf '%s\\n' \"$@\" >> \"$ARGUMENT_LOG\"\n"
                "sleep 0.1\n"
                "printf 'done %s\\n' \"$1\" >> \"$EVENT_LOG\"\n"
            )
            node.chmod(0o755)
            event_log = root / "events.log"
            argument_log = root / "arguments.log"
            env = dict(os.environ, PATH=f"{root}{os.pathsep}{os.environ.get('PATH', '')}",
                       EVENT_LOG=str(event_log), ARGUMENT_LOG=str(argument_log))
            harness = f"""
set -euo pipefail
LIVE_BOOTSTRAP=/live-bootstrap
LIVE_RUNTIME_ROOT=/live-runtime
LIVE_CHANNEL_URL=http://live/channel
LIVE_VERSION=live-version
LIVE_RUNTIME_ID=live-runtime-id
LIVE_STATE_ROOT=/live-state
SERVER_ORIGIN=http://127.0.0.1:18080
open_dashboard() {{ printf 'open\\n' >> "$EVENT_LOG"; }}
{START_DASHBOARD}
REUSE_LIVE_DASHBOARD=0
start_dashboard
REUSE_LIVE_DASHBOARD=1
start_dashboard
"""
            result = subprocess.run(["bash", "-c", harness], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            # One update and one dashboard.open; a healthy Dashboard is reused without either.
            self.assertEqual(event_log.read_text().splitlines(), ["start /live-bootstrap", "done /live-bootstrap", "open"])
            args = argument_log.read_text().splitlines()
            self.assertEqual(args[:2], ["/live-bootstrap", "update"])
            self.assertEqual(args[args.index("--product") + 1], "live")
            self.assertEqual(args[args.index("--expected-runtime-id") + 1], "live-runtime-id")
            self.assertEqual(args[args.index("--live-state-root") + 1], "/live-state")
            self.assertNotIn("--research-state-root", args)
            self.assertIn("Reusing healthy Live Dashboard", result.stdout)
