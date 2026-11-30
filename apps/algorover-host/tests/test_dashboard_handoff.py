from __future__ import annotations

import unittest

from algorover_core.contracts.errors import ContractError
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.composition import DashboardOpenBinding, FrontEnds
from algorover_runtime_host.presentation.handoff import parse_dashboard_handoff_target


TARGET = {
    "kind": "strategy",
    "slug": "trend-alpha",
    "version": "1.2.3",
    "content_sha256": "a" * 64,
}


class DashboardTargetTests(unittest.TestCase):
    def test_target_is_closed_and_identity_exact(self) -> None:
        invalid = (
            {**TARGET, "extra": True},
            {**TARGET, "kind": "run"},
            {**TARGET, "slug": "Not A Slug"},
            {**TARGET, "version": "1.2"},
            {**TARGET, "content_sha256": "short"},
        )
        for target in invalid:
            with self.subTest(target=target), self.assertRaises(ContractError):
                parse_dashboard_handoff_target(target)
        self.assertEqual(parse_dashboard_handoff_target(TARGET), TARGET)

    def test_dashboard_open_embeds_the_exact_public_target_in_the_fragment(self) -> None:
        class Gateway:
            url = "http://127.0.0.1:9797"
            fragments: list[str] = []

            def open_url(self, fragment: str = "") -> str:
                self.fragments.append(fragment)
                return f"{self.url}/{fragment}"

        gateway = Gateway()
        binding = DashboardOpenBinding(FrontEnds({"live": gateway}, "sha256:" + "0" * 64), RuntimeProfile.LIVE)
        with self.assertRaises(ContractError):
            binding.invoke({"target": {**TARGET, "version": "latest"}})
        self.assertEqual(gateway.fragments, [])
        plain = binding.invoke({})
        self.assertEqual(plain.output, {"profile": "live", "running": True,
                                        "url": "http://127.0.0.1:9797/", "reused": True})
        opened = binding.invoke({"target": TARGET})
        self.assertEqual(opened.status, "completed")
        self.assertEqual(opened.output["url"],
                         "http://127.0.0.1:9797/#/_target/v1/strategy/trend-alpha/1.2.3/" + "a" * 64)


    def test_redeem_target_opens_the_redeem_dialog(self) -> None:
        redeem = {"kind": "redeem", "code": "EP-7K3M-9QX2-H8WD-4TRC"}
        self.assertEqual(parse_dashboard_handoff_target(redeem), redeem)
        for target in ({**redeem, "slug": "trend-alpha"}, {**redeem, "code": "EP 7K3M"}, {**redeem, "code": "../x" * 6},
                       {"kind": "redeem"}):
            with self.subTest(target=target), self.assertRaises(ContractError):
                parse_dashboard_handoff_target(target)

        class Gateway:
            url = "http://127.0.0.1:9797"

            def open_url(self, fragment: str = "") -> str:
                return f"{self.url}/{fragment}"

        front_ends = FrontEnds({"live": Gateway()}, "sha256:" + "0" * 64)
        opened = DashboardOpenBinding(front_ends, RuntimeProfile.LIVE).invoke({"target": redeem})
        self.assertEqual(opened.output["url"], "http://127.0.0.1:9797/#/_target/v1/redeem/EP-7K3M-9QX2-H8WD-4TRC")

    def test_custom_strategy_target_opens_the_custom_strategy_page(self) -> None:
        current = {"kind": "custom_strategy", "custom_id": "k7m2q9"}
        revision = {**current, "revision": 3}
        self.assertEqual(parse_dashboard_handoff_target(current), current)
        self.assertEqual(parse_dashboard_handoff_target(revision), revision)
        for target in ({**current, "custom_id": "K7M2Q9"}, {**current, "custom_id": "../x"}, {**current, "revision": 0},
                       {**current, "revision": "3"}, {**current, "revision": True}, {**current, "slug": "x"}):
            with self.subTest(target=target), self.assertRaises(ContractError):
                parse_dashboard_handoff_target(target)

        class Gateway:
            url = "http://127.0.0.1:9797"

            def open_url(self, fragment: str = "") -> str:
                return f"{self.url}/{fragment}"

        front_ends = FrontEnds({"live": Gateway()}, "sha256:" + "0" * 64)
        live = DashboardOpenBinding(front_ends, RuntimeProfile.LIVE)
        self.assertEqual(live.invoke({"target": current}).output["url"], "http://127.0.0.1:9797/#/_target/v1/custom/k7m2q9")
        self.assertEqual(live.invoke({"target": revision}).output["url"], "http://127.0.0.1:9797/#/_target/v1/custom/k7m2q9/r3")

    def test_trading_account_target_opens_the_monitor_at_that_account(self) -> None:
        account = {"kind": "trading_account", "venue": "GATEIO", "mode": "live"}
        instance = {**account, "instance_id": "si_abc123"}
        self.assertEqual(parse_dashboard_handoff_target(account), account)
        self.assertEqual(parse_dashboard_handoff_target(instance), instance)
        for target in ({**account, "venue": "gateio"}, {**account, "venue": "../x"}, {**account, "venue": "G"},
                       {**account, "mode": "paper"}, {**account, "mode": 1}, {**instance, "instance_id": "si_../x"},
                       {**instance, "instance_id": "job_1"}, {**instance, "instance_id": None}, {**account, "page": "live"},
                       {"kind": "trading_account", "venue": "GATEIO"}, {"kind": "trading_account", "mode": "live"}):
            with self.subTest(target=target), self.assertRaises(ContractError):
                parse_dashboard_handoff_target(target)

        class Gateway:
            url = "http://127.0.0.1:9797"

            def open_url(self, fragment: str = "") -> str:
                return f"{self.url}/{fragment}"

        front_ends = FrontEnds({"live": Gateway()}, "sha256:" + "0" * 64)
        live = DashboardOpenBinding(front_ends, RuntimeProfile.LIVE)
        self.assertEqual(live.invoke({"target": account}).output["url"], "http://127.0.0.1:9797/#/_target/v1/trading-account/GATEIO/live")
        self.assertEqual(live.invoke({"target": instance}).output["url"],
                         "http://127.0.0.1:9797/#/_target/v1/trading-account/GATEIO/live/si_abc123")


if __name__ == "__main__":
    unittest.main()
