"""Hyperliquid: the verdict on an address and a key, and the public reads behind it."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from algorover.venues.hyperliquid import account as account
from algorover.venues.account_readers import AccountSnapshotError

MAIN = "0xAAAAaaaaAAAAaaaaAAAAaaaaAAAAaaaaAAAAaaaa"
AGENT = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
OTHER = "0xcccccccccccccccccccccccccccccccccccccccc"
# The well-known address of the private key 0x1111...1111.
KEY = "0x" + "1" * 64
KEY_ADDRESS = "0x19e7e376e7c213b7e7e7e46cc70a5dd086daff2a"


def _code(*args) -> str | None:
    problem = account.judge_ownership(*args)
    return problem.code if problem else None


class JudgeTests(unittest.TestCase):
    def test_the_main_wallet_or_its_approved_agent_passes(self) -> None:
        self.assertIsNone(_code(MAIN, ("user", None), MAIN.lower(), None))
        self.assertIsNone(_code(MAIN, ("user", None), AGENT, ("agent", MAIN.lower())))

    def test_an_agent_address_names_its_main_account_masked(self) -> None:
        """The reported ticket: the agent wallet's address was entered as the account."""
        problem = account.judge_ownership(AGENT, ("agent", MAIN), AGENT, None)
        self.assertEqual((problem.code, problem.role, problem.account),
                         (account.ADDRESS_IS_AGENT, "agent", "0xAAAA…aaaa"))

    def test_a_key_without_authority_over_a_funded_address_is_refused(self) -> None:
        """Reads would show this address while orders land on the signer's account."""
        for signer_role in (("user", None), ("missing", None), ("agent", OTHER), ("vault", None)):
            with self.subTest(signer_role=signer_role):
                self.assertEqual(_code(MAIN, ("user", None), AGENT, signer_role), account.KEY_MISMATCH)

    def test_a_key_linked_elsewhere_names_that_account(self) -> None:
        problem = account.judge_ownership(MAIN, ("user", None), AGENT, ("agent", OTHER))
        self.assertEqual(problem.account, "0xcccc…cccc")

    def test_addresses_that_need_a_vault_field_are_unsupported(self) -> None:
        for role in (("vault", None), ("subAccount", MAIN)):
            with self.subTest(role=role):
                self.assertEqual(_code(OTHER, role, AGENT, ("agent", MAIN)), account.TYPE_UNSUPPORTED)

    def test_an_unused_address_is_left_to_the_empty_account_warning(self) -> None:
        self.assertIsNone(_code(MAIN, ("missing", None), MAIN, None))
        self.assertIsNone(_code(MAIN, ("missing", None), AGENT, ("missing", None)))
        self.assertEqual(_code(MAIN, ("missing", None), AGENT, ("agent", OTHER)), account.KEY_MISMATCH)

    def test_a_role_this_code_does_not_know_proves_nothing(self) -> None:
        self.assertIsNone(_code(MAIN, ("someNewRole", None), AGENT, ("user", None)))


class ReadOwnershipTests(unittest.TestCase):
    def read(self, roles: dict[str, dict], signer: str = AGENT, address: str | None = MAIN):
        async def info(_config, body):
            return roles[body["user"]]

        config = SimpleNamespace(account_address=address)
        with patch.object(account, "_info", info), patch.object(account, "signer_address", return_value=signer):
            return asyncio.run(account.read_ownership(config))

    def test_reads_both_roles(self) -> None:
        self.assertIsNone(self.read({MAIN: {"role": "user"}, AGENT: {"role": "agent", "data": {"user": MAIN}}}))
        self.assertEqual(self.read({MAIN: {"role": "user"}, AGENT: {"role": "missing"}}).code, account.KEY_MISMATCH)

    def test_an_agent_address_needs_no_signer_read(self) -> None:
        with patch.object(account, "signer_address", side_effect=AssertionError("not read")):
            async def info(_config, body):
                return {"role": "agent", "data": {"user": MAIN}}

            with patch.object(account, "_info", info):
                problem = asyncio.run(account.read_ownership(SimpleNamespace(account_address=AGENT)))
        self.assertEqual(problem.code, account.ADDRESS_IS_AGENT)

    def test_no_address_means_the_adapter_derives_it_from_the_key(self) -> None:
        self.assertIsNone(self.read({}, address=None))

    def test_a_malformed_answer_is_an_error_not_a_pass(self) -> None:
        for answer in ({}, {"role": 3}, ["user"]):
            with self.subTest(answer=answer), self.assertRaises(AccountSnapshotError):
                self.read({MAIN: answer})


class PerpFundsTests(unittest.TestCase):
    def holds(self, state) -> bool:
        with patch.object(account, "_info", AsyncMock(return_value=state)):
            return asyncio.run(account.holds_perp_funds(SimpleNamespace(account_address=MAIN)))

    def test_account_value_or_withdrawable_counts(self) -> None:
        self.assertTrue(self.holds({"marginSummary": {"accountValue": "999.0"}, "withdrawable": "0.0"}))
        self.assertTrue(self.holds({"marginSummary": {"accountValue": "0.0"}, "withdrawable": "5"}))
        self.assertFalse(self.holds({"marginSummary": {"accountValue": "0.0"}, "withdrawable": "0.0"}))

    def test_a_malformed_answer_is_an_error(self) -> None:
        for state in ([], {"withdrawable": "many"}):
            with self.subTest(state=state), self.assertRaises(AccountSnapshotError):
                self.holds(state)


class AbstractionTests(unittest.TestCase):
    def read(self, answer):
        info = AsyncMock(return_value=answer)
        with patch.object(account, "_info", info):
            mode = asyncio.run(account.read_abstraction(SimpleNamespace(account_address=MAIN)))
        self.assertEqual(info.call_args.args[1], {"type": "userAbstraction", "user": MAIN})
        return mode

    def test_the_exchange_s_own_word_is_returned(self) -> None:
        for mode in ("unifiedAccount", "portfolioMargin", "disabled", "default", "dexAbstraction"):
            with self.subTest(mode=mode):
                self.assertEqual(self.read(mode), mode)
        self.assertEqual(account.UNIFIED_MODES, {"unifiedAccount", "portfolioMargin"})

    def test_a_malformed_answer_is_an_error_not_a_mode(self) -> None:
        for answer in ({}, "", None, ["unifiedAccount"]):
            with self.subTest(answer=answer), self.assertRaises(AccountSnapshotError):
                self.read(answer)


class UnifiedFundsTests(unittest.TestCase):
    def free(self, state) -> Decimal:
        info = AsyncMock(return_value=state)
        with patch.object(account, "_info", info):
            free = asyncio.run(account.unified_free_funds(SimpleNamespace(account_address=MAIN), "USDC"))
        self.assertEqual(info.call_args.args[1], {"type": "spotClearinghouseState", "user": MAIN})
        return free

    def test_total_less_hold_of_the_settlement_token_only(self) -> None:
        state = {"balances": [{"coin": "USDC", "token": 0, "hold": "30.5", "total": "100.0", "entryNtl": "0.0"},
                              {"coin": "HYPE", "token": 150, "hold": "0.0", "total": "7", "entryNtl": "1.0"}]}
        self.assertEqual(self.free(state), Decimal("69.5"))
        self.assertEqual(self.free({"balances": [{"coin": "USDC", "hold": "100", "total": "100"}]}), Decimal(0))
        self.assertEqual(self.free({"balances": [{"coin": "HYPE", "hold": "0", "total": "7"}]}), Decimal(0))
        self.assertEqual(self.free({"balances": []}), Decimal(0))

    def test_a_malformed_answer_is_an_error(self) -> None:
        for state in ([], {}, {"balances": {}}, {"balances": [{"coin": "USDC", "total": "many"}]}):
            with self.subTest(state=state), self.assertRaises(AccountSnapshotError):
                self.free(state)


class _Exchange(BaseHTTPRequestHandler):
    """Answers like the exchange's documented ``/info``; records what it was asked."""

    status = 200
    bodies: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).bodies.append({**body, "content_type": self.headers["Content-Type"]})
        answer = b'{"role":"agent","data":{"user":"%s"}}' % MAIN.encode() if type(self).status == 200 else b"{}"
        self.send_response(type(self).status)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *_args) -> None:
        pass


class PerpValuationTests(unittest.TestCase):
    """The account card's equity: the exchange's own account value of a standard account."""

    STATE = {"marginSummary": {"accountValue": "13109.482328", "totalMarginUsed": "4.967826",
                               "totalNtlPos": "100.02765", "totalRawUsd": "13009.454678"},
             "withdrawable": "13104.514502",
             "assetPositions": [{"position": {"coin": "ETH", "unrealizedPnl": "-0.0134"}},
                                {"position": {"coin": "BTC", "unrealizedPnl": "1.5"}}]}

    def setUp(self) -> None:
        account._abstraction_cache.clear()

    def read(self, mode: str, state: object):
        info = AsyncMock(side_effect=lambda config, body: mode if body["type"] == "userAbstraction" else state)
        with patch.object(account, "_info", info):
            value = asyncio.run(account.read_perp_valuation(SimpleNamespace(environment=None, proxy_url=None), MAIN))
        return value, [call.args[1] for call in info.await_args_list]

    def test_a_standard_account_reads_the_account_value_and_the_summed_unrealized_pnl(self) -> None:
        value, bodies = self.read("disabled", self.STATE)
        self.assertEqual(value, ("13109.482328", "1.4866"))
        self.assertEqual(bodies, [{"type": "userAbstraction", "user": MAIN}, {"type": "clearinghouseState", "user": MAIN}])

    def test_the_mode_is_asked_once_per_account_not_at_every_read(self) -> None:
        self.read("default", self.STATE)
        _, bodies = self.read("default", self.STATE)
        self.assertEqual(bodies, [{"type": "clearinghouseState", "user": MAIN}])

    def test_a_unified_account_has_no_perpetual_valuation(self) -> None:
        for mode in sorted(account.UNIFIED_MODES):
            with self.subTest(mode=mode):
                account._abstraction_cache.clear()
                value, bodies = self.read(mode, self.STATE)
                self.assertIsNone(value)
                self.assertEqual(bodies, [{"type": "userAbstraction", "user": MAIN}])

    def test_a_perpetual_account_that_holds_nothing_says_nothing_about_funds_in_spot(self) -> None:
        empty = {"marginSummary": {"accountValue": "0.0", "totalMarginUsed": "0.0", "totalRawUsd": "0.0"},
                 "withdrawable": "0.0", "assetPositions": []}
        self.assertIsNone(self.read("disabled", empty)[0])

    def test_a_malformed_state_is_an_error_not_a_zero(self) -> None:
        for state in ([], {"marginSummary": {}}, {"marginSummary": {"accountValue": "x"}},
                      {**self.STATE, "assetPositions": [{"position": {}}]}):
            with self.subTest(state=state):
                account._abstraction_cache.clear()
                with self.assertRaises(AccountSnapshotError):
                    self.read("disabled", state)


class NativeClientTests(unittest.TestCase):
    """The real native HTTP client and the real key derivation, with no exchange involved."""

    def setUp(self) -> None:
        _Exchange.status, _Exchange.bodies = 200, []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Exchange)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        urls = {name: f"http://127.0.0.1:{server.server_port}/info" for name in ("testnet", "mainnet")}
        patcher = patch.dict(account._INFO_URLS, urls)
        patcher.start()
        self.addCleanup(patcher.stop)

    def config(self):
        from nautilus_trader.core import nautilus_pyo3 as native

        return SimpleNamespace(account_address=AGENT, private_key=KEY, proxy_url=None,
                               environment=native.HyperliquidEnvironment.TESTNET)

    def test_a_role_read_over_the_native_client(self) -> None:
        problem = asyncio.run(account.read_ownership(self.config()))
        self.assertEqual((problem.code, problem.account), (account.ADDRESS_IS_AGENT, "0xAAAA…aaaa"))
        self.assertEqual(_Exchange.bodies, [{"type": "userRole", "user": AGENT, "content_type": "application/json"}])

    def test_an_error_status_keeps_its_code_for_the_check(self) -> None:
        from algorover.venues.credential_check import classify

        _Exchange.status = 429
        with self.assertRaises(AccountSnapshotError) as refused:
            asyncio.run(account.read_ownership(self.config()))
        self.assertEqual(refused.exception.venue_code, "HTTP 429")
        self.assertEqual(classify("HYPERLIQUID", refused.exception).code, "venue_rate_limited")

    def test_the_signer_is_derived_locally_from_the_key(self) -> None:
        self.assertEqual(account.signer_address(self.config()).lower(), KEY_ADDRESS)
        self.assertEqual(_Exchange.bodies, [])

    def test_the_network_follows_the_environment(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        with patch.dict(account._INFO_URLS, {"mainnet": "http://127.0.0.1:9/never"}):
            problem = asyncio.run(account.read_ownership(self.config()))
        self.assertIsNotNone(problem)
        config = self.config()
        config.environment = native.HyperliquidEnvironment.MAINNET
        with patch.dict(account._INFO_URLS, {"testnet": "http://127.0.0.1:9/never"}):
            self.assertIsNotNone(asyncio.run(account.read_ownership(config)))


if __name__ == "__main__":
    unittest.main()
