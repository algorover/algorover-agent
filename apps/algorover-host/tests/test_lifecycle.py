from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.operation import RuntimeProfile
from algorover_runtime_host.composition import DashboardOpenBinding, FrontEnds
from algorover_runtime_host.lifecycle import HostConnectionAuthority, RuntimeHostLock


class RuntimeHostLockTests(unittest.TestCase):
    def test_dashboard_open_returns_the_link_of_the_product_gateway(self) -> None:
        class Gateway:
            url = "http://127.0.0.1:9797"

            def open_url(self, fragment=""):
                return f"{self.url}/{fragment}"

        front_ends = FrontEnds({"live": Gateway()}, "sha256:" + "0" * 64)
        result = DashboardOpenBinding(front_ends, RuntimeProfile.LIVE).invoke({})
        self.assertEqual(result.output, {"profile": "live", "running": True, "url": "http://127.0.0.1:9797/", "reused": True})
        self.assertEqual(front_ends.status("live")["url"], "http://127.0.0.1:9797")

    def test_second_host_cannot_own_the_same_state_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "runtime-state"
            first = RuntimeHostLock(root).acquire()
            try:
                with self.assertRaises(ContractError) as duplicate:
                    RuntimeHostLock(root).acquire()
                self.assertEqual(duplicate.exception.code, "host_already_running")
            finally:
                first.close()
            replacement = RuntimeHostLock(root).acquire()
            replacement.close()

    def test_host_entry_exits_zero_when_another_host_runs(self) -> None:
        """design/11 section 1.2: a service manager must not restart a Host that is already running."""
        from algorover_runtime_host import host_main

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            argv = ["--runtime-state-root", str(root / "runtime"), "--plugin-state-root", str(root / "plugins"),
                    "--live-state-root", str(root / "live"), "--live-plugin-template", str(root / "template"),
                    "--environment", "production"]
            for code, expected in (("host_already_running", 0), ("state_root_invalid", None)):
                with self.subTest(code=code), \
                        patch.object(host_main.RuntimeHostComposition, "start", side_effect=ContractError(code, "x")), \
                        patch("builtins.print"):
                    if expected is None:
                        with self.assertRaises(ContractError):
                            host_main.main(argv)
                    else:
                        self.assertEqual(host_main.main(argv), expected)

    def test_lock_rejects_symlink_state_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            target = parent / "target"
            target.mkdir()
            link = parent / "link"
            try:
                link.symlink_to(target, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are unavailable")
            with self.assertRaises(ContractError) as invalid:
                RuntimeHostLock(link).acquire()
            self.assertEqual(invalid.exception.code, "state_root_invalid")

    def test_connection_tokens_are_owner_only_and_stable_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "plugins"
            authority = HostConnectionAuthority(root, port=32123)
            first = authority.load_or_create()
            second = HostConnectionAuthority(root, port=32123).load_or_create()
            self.assertEqual(first, second)
            self.assertEqual(len({first.live, first.live_app}), 2)
            self.assertEqual(set(json.loads((root / "connection-authority.json").read_text(encoding="utf-8"))),
                             {"schema", "port", "live", "live_app"})
            if __import__("os").name != "nt":
                self.assertEqual((root / "connection-authority.json").stat().st_mode & 0o077, 0)
            with self.assertRaises(ContractError) as port_changed:
                HostConnectionAuthority(root, port=32124).load_or_create()
            self.assertEqual(port_changed.exception.code, "connection_authority_invalid")

    def test_new_host_instance_rotates_all_connection_audiences(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            authority = HostConnectionAuthority(Path(temporary), port=0)
            first = authority.load_or_create()
            second = authority.load_or_create(renew=True)
            self.assertNotEqual(first.live, second.live)
            self.assertNotEqual(first.live_app, second.live_app)


if __name__ == "__main__":
    unittest.main()
