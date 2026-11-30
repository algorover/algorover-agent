"""The account center company network proxy switch: storage, Server answer, and where it applies."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from algorover_core.runtime_operations import OwnerFailure

from algorover.identity.errors import AuthError
from algorover.platform.network_proxy import (
    company_proxy_url,
    read_settings,
    settings_path,
    write_settings,
)
from algorover.platform.paths import bound_account
from algorover.services import network_proxy as service_module
from algorover.services.network_proxy import NetworkProxyService, refresh_if_enabled
from algorover.task.__main__ import apply_task_proxy_environment
from algorover.venues.account_environment import load_venue_environment
from algorover.venues.environment import resolve_proxy_url
from support.tls_proxy import ForwardProxy, trusting_context


ACCOUNT = "a" * 64
COMPANY = "http://proxy.algorover.ai:443"
PROXY_VARIABLES = ("ALGOROVER_PROXY_URL", "ALGOROVER_PROXY_MODE", "ALGOROVER_SYSTEM_PROXY_URL", "https_proxy",
                   "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")


class _Identity:
    def require_account(self) -> str:
        return ACCOUNT


class NetworkProxyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = patch.dict(os.environ, {**{name: "" for name in PROXY_VARIABLES}, "ALGOROVER_HOME": temporary.name})
        environment.start()
        self.addCleanup(environment.stop)
        for name in PROXY_VARIABLES:
            os.environ.pop(name, None)
        binding = bound_account(ACCOUNT)
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)
        reachable = patch.object(service_module, "probe_proxy", return_value=service_module.ProxyProbe(True, 1, 12))
        self.probe_proxy = reachable.start()
        self.addCleanup(reachable.stop)

    def server(self, answer: dict | Exception):
        calls: list[str] = []

        def request(path: str, **_: object):
            calls.append(path)
            if isinstance(answer, Exception):
                raise answer
            return answer, {}

        patcher = patch("algorover.identity.facade.authenticated_request", side_effect=request)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls


class SettingsTests(NetworkProxyTestCase):
    def test_off_by_default_and_per_account_file(self) -> None:
        self.assertEqual(read_settings(), {"enabled": False, "allowed": False, "proxy_url": None, "exit_ips": [], "checked_at": None})
        self.assertIsNone(company_proxy_url())
        self.assertEqual(settings_path().parent.name, ACCOUNT)

    def test_applies_only_when_on_and_allowed(self) -> None:
        write_settings({"enabled": True, "allowed": False, "proxy_url": COMPANY})
        self.assertIsNone(company_proxy_url())
        write_settings({"allowed": True})
        self.assertEqual(company_proxy_url(), COMPANY)
        write_settings({"enabled": False})
        self.assertIsNone(company_proxy_url())

    def test_unreadable_or_unusable_values_turn_it_off(self) -> None:
        settings_path().parent.mkdir(parents=True, exist_ok=True)
        settings_path().write_text("{not json", encoding="utf-8")
        self.assertIsNone(company_proxy_url())
        write_settings({"enabled": True, "allowed": True, "proxy_url": "socks5://proxy.algorover.ai:1080"})
        self.assertIsNone(company_proxy_url())

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_file_is_private(self) -> None:
        write_settings({"enabled": True})
        self.assertEqual(settings_path().stat().st_mode & 0o777, 0o600)


class WhereItAppliesTests(NetworkProxyTestCase):
    def test_native_clients_prefer_the_company_proxy(self) -> None:
        os.environ["ALGOROVER_PROXY_URL"] = "http://10.0.0.1:8080"
        self.assertEqual(resolve_proxy_url(), "http://10.0.0.1:8080")
        write_settings({"enabled": True, "allowed": True, "proxy_url": COMPANY})
        self.assertEqual(resolve_proxy_url(), COMPANY)
        os.environ["ALGOROVER_PROXY_MODE"] = "direct"
        self.assertEqual(resolve_proxy_url(), COMPANY)

    def test_engine_environment_exports_it_and_restores_the_process_setting(self) -> None:
        with patch.dict("algorover.venues.account_environment._PROCESS_STANDARD_PROXY",
                        {"HTTPS_PROXY": "http://vpn:7890", "ALL_PROXY": None}):
            write_settings({"enabled": True, "allowed": True, "proxy_url": COMPANY})
            load_venue_environment("GATEIO", "live")
            self.assertEqual((os.environ.get("HTTPS_PROXY"), os.environ.get("ALL_PROXY")), (COMPANY, COMPANY))
            write_settings({"enabled": False})
            load_venue_environment("GATEIO", "live")
            self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://vpn:7890")
            self.assertNotIn("ALL_PROXY", os.environ)

    def test_task_environment_keeps_the_server_direct(self) -> None:
        apply_task_proxy_environment("https://api.algorover.ai")
        self.assertNotIn("HTTPS_PROXY", os.environ)
        write_settings({"enabled": True, "allowed": True, "proxy_url": COMPANY})
        os.environ["NO_PROXY"] = "internal.example"
        apply_task_proxy_environment("https://api.algorover.ai")
        for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            self.assertEqual(os.environ[name], COMPANY)
        self.assertEqual(os.environ["NO_PROXY"], "internal.example,api.algorover.ai,localhost,127.0.0.1")
        self.assertEqual(os.environ["no_proxy"], os.environ["NO_PROXY"])
        from urllib.request import getproxies, proxy_bypass

        self.assertEqual(getproxies()["https"], COMPANY)
        self.assertTrue(proxy_bypass("api.algorover.ai"))
        self.assertFalse(proxy_bypass("api.gateio.ws"))


class TaskFailureTests(NetworkProxyTestCase):
    def test_an_unreachable_venue_says_when_the_download_went_through_the_proxy(self) -> None:
        from algorover.venues.market_data_access import MarketDataAccessError

        from algorover.task.__main__ import _access_failure

        access = MarketDataAccessError("market_data_network_unreachable", "BINANCE", "HttpTimeoutError: timed out")
        self.assertEqual(_access_failure(access).parameters, {"venue": "BINANCE"})
        write_settings({"enabled": True, "allowed": True, "proxy_url": COMPANY})
        failure = _access_failure(access)
        self.assertEqual((failure.code, failure.retry_safe, failure.parameters),
                         ("market_data_network_unreachable", True, {"venue": "BINANCE", "via_company_proxy": True}))


class ServiceTests(NetworkProxyTestCase):
    def test_turning_it_on_asks_the_server_first(self) -> None:
        calls = self.server({"allowed": True, "proxy_url": "http://user:secret@proxy.algorover.ai:443"})
        view = NetworkProxyService(_Identity()).set({"enabled": True})
        self.assertEqual(calls, ["/api/account/network-proxy"])
        self.assertEqual(view["enabled"], True)
        self.assertEqual(view["active"], True)
        self.assertEqual(view["proxy_host"], "proxy.algorover.ai:443")
        self.assertNotIn("secret", str(view))
        self.assertEqual(company_proxy_url(), "http://user:secret@proxy.algorover.ai:443")

    def test_turning_it_on_refuses_a_proxy_that_does_not_answer_and_says_which_hop_failed(self) -> None:
        self.server({"allowed": True, "proxy_url": COMPANY})
        self.probe_proxy.return_value = service_module.ProxyProbe(False, 3, 2027, "tls_handshake", "SSLEOFError")
        with self.assertRaises(OwnerFailure) as caught:
            NetworkProxyService(_Identity()).set({"enabled": True})
        self.assertEqual((caught.exception.code, caught.exception.retry_safe), ("network_proxy_unreachable", True))
        self.assertEqual(caught.exception.parameters,
                         {"attempts": 3, "elapsed_ms": 2027, "stage": "tls_handshake", "error": "SSLEOFError"})
        self.probe_proxy.assert_called_once_with(COMPANY)
        self.assertFalse(read_settings()["enabled"])
        self.assertIsNone(company_proxy_url())

    def test_the_servers_exit_addresses_reach_the_page(self) -> None:
        self.server({"allowed": True, "proxy_url": COMPANY, "exit_ips": ["203.0.113.7", 8, ""]})
        self.assertEqual(NetworkProxyService(_Identity()).get({})["exit_ips"], ["203.0.113.7"])
        self.server({"allowed": False, "proxy_url": None, "exit_ips": ["203.0.113.7"]})
        self.assertEqual(NetworkProxyService(_Identity()).get({})["exit_ips"], [])
        self.server({"allowed": True, "proxy_url": COMPANY})  # a Server from before the field
        self.assertEqual(NetworkProxyService(_Identity()).get({})["exit_ips"], [])

    def test_a_denied_account_cannot_turn_it_on(self) -> None:
        self.server({"allowed": False, "proxy_url": None})
        with self.assertRaises(OwnerFailure) as caught:
            NetworkProxyService(_Identity()).set({"enabled": True})
        self.assertEqual(caught.exception.code, "network_proxy_not_allowed")
        self.assertFalse(read_settings()["enabled"])

    def test_turning_it_off_needs_no_server(self) -> None:
        write_settings({"enabled": True, "allowed": True, "proxy_url": COMPANY})
        calls = self.server({"allowed": True, "proxy_url": COMPANY})
        view = NetworkProxyService(_Identity()).set({"enabled": False})
        self.assertEqual((view["enabled"], view["active"], calls), (False, False, []))
        self.assertIsNone(company_proxy_url())

    def test_a_server_refusal_applies_from_the_next_read(self) -> None:
        write_settings({"enabled": True, "allowed": True, "proxy_url": COMPANY})
        self.server({"allowed": False, "proxy_url": None})
        view = NetworkProxyService(_Identity()).get({})
        self.assertEqual((view["enabled"], view["allowed"], view["active"]), (True, False, False))
        self.assertIsNone(company_proxy_url())

    def test_an_unreachable_server_keeps_the_last_answer(self) -> None:
        write_settings({"enabled": True, "allowed": True, "proxy_url": COMPANY, "checked_at": "2026-10-29T00:00:00+00:00"})
        self.server(AuthError("AUTH_SERVICE_UNAVAILABLE"))
        view = NetworkProxyService(_Identity()).get({})
        self.assertEqual((view["active"], view["checked_at"]), (True, "2026-10-29T00:00:00+00:00"))
        with self.assertRaises(OwnerFailure) as caught:
            NetworkProxyService(_Identity()).set({"enabled": True})
        self.assertEqual(caught.exception.code, "network_proxy_unavailable")

    def test_start_checks_skip_the_server_while_off(self) -> None:
        calls = self.server({"allowed": False, "proxy_url": None})
        refresh_if_enabled()
        NetworkProxyService(_Identity()).get({"only_if_enabled": True})
        self.assertEqual(calls, [])
        write_settings({"enabled": True, "allowed": True, "proxy_url": COMPANY})
        refresh_if_enabled()
        self.assertEqual(calls, ["/api/account/network-proxy"])
        self.assertIsNone(company_proxy_url())

    def test_start_check_uses_a_short_timeout(self) -> None:
        write_settings({"enabled": True, "allowed": True, "proxy_url": COMPANY})
        with patch("algorover.identity.facade.authenticated_request",
                   return_value=({"allowed": True, "proxy_url": COMPANY}, {})) as request:
            refresh_if_enabled()
        self.assertEqual(request.call_args.kwargs["timeout"], service_module.START_CHECK_TIMEOUT_SECONDS)


class ProxyProbeTests(unittest.TestCase):
    """The check speaks the protocol the URL names, so a URL that disagrees with its port fails here,
    and it names the hop that failed."""

    def probe(self, url: str, attempts: int = 1) -> service_module.ProxyProbe:
        with patch("algorover.services.network_proxy.ssl.create_default_context", return_value=trusting_context()):
            return service_module.probe_proxy(url, timeout=3, attempts=attempts, pause=0)

    def reachable(self, url: str) -> bool:
        return self.probe(url).ok

    def listener(self, **options) -> ForwardProxy:
        proxy = ForwardProxy(**options)
        self.addCleanup(proxy.close)
        return proxy

    def test_each_scheme_reaches_a_listener_of_that_protocol(self) -> None:
        secure = self.listener(tls=True)
        probe = self.probe(f"https://localhost:{secure.port}")
        self.assertEqual((probe.ok, probe.attempts, probe.stage), (True, 1, None))
        self.assertEqual(secure.connects, ["fapi.binance.com:443"])
        plain = self.listener(tls=False)
        self.assertTrue(self.reachable(f"http://localhost:{plain.port}"))

    def test_a_scheme_that_disagrees_with_the_port_is_unreachable(self) -> None:
        self.assertEqual(self.probe(f"http://localhost:{self.listener(tls=True).port}").stage, "connect_request")
        self.assertEqual(self.probe(f"https://localhost:{self.listener(tls=False).port}").stage, "tls_handshake")

    def test_a_refused_tunnel_or_a_dead_port_names_its_stage(self) -> None:
        refused = self.probe(f"https://localhost:{self.listener(tls=True, connect_status=407).port}")
        self.assertEqual((refused.ok, refused.stage, refused.status), (False, "connect_refused", 407))
        with socket.create_server(("127.0.0.1", 0)) as unused:
            port = unused.getsockname()[1]
        dead = self.probe(f"http://localhost:{port}")
        self.assertEqual((dead.ok, dead.stage, dead.error), (False, "tcp_connect", "ConnectionRefusedError"))
        self.assertEqual(dead.parameters(), {"attempts": 1, "elapsed_ms": dead.elapsed_ms,
                                             "stage": "tcp_connect", "error": "ConnectionRefusedError"})

    def test_a_proxy_that_closes_the_handshake_once_is_tried_again(self) -> None:
        """QA 2026-11-03: the gateway closed one TLS handshake (SSLEOFError) and the switch stayed off."""
        secure = self.listener(tls=True)
        rejecting = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(rejecting.close)
        closed: list[int] = []

        def close_first_then_forward() -> None:
            connection, _ = rejecting.accept()
            closed.append(1)
            connection.close()  # EOF during the client's handshake
            while True:
                try:
                    connection, _ = rejecting.accept()
                except OSError:
                    return
                upstream = socket.create_connection(("127.0.0.1", secure.port))
                threading.Thread(target=_relay_until_closed, args=(connection, upstream), daemon=True).start()

        threading.Thread(target=close_first_then_forward, daemon=True).start()
        with self.assertLogs("algorover.services.network_proxy", level="WARNING") as logs:
            probe = self.probe(f"https://localhost:{rejecting.getsockname()[1]}", attempts=3)
        self.assertEqual((probe.ok, probe.attempts, len(closed)), (True, 2, 1))
        self.assertEqual([record.params["stage"] for record in logs.records], ["tls_handshake"])
        self.assertEqual(logs.records[0].params["attempt"], 1)
        self.assertNotIn("secret", str(logs.output))
        self.assertEqual(self.probe(f"https://localhost:{rejecting.getsockname()[1]}", attempts=1).ok, True)

    def test_the_last_failure_is_reported_after_every_attempt_failed(self) -> None:
        refused = self.listener(tls=True, connect_status=502)
        with self.assertLogs("algorover.services.network_proxy", level="WARNING") as logs:
            probe = self.probe(f"https://user:secret@localhost:{refused.port}", attempts=2)
        self.assertEqual((probe.ok, probe.attempts, probe.stage, probe.status), (False, 2, "connect_refused", 502))
        self.assertEqual(len(logs.records), 2)
        self.assertNotIn("secret", str(logs.output))

    def test_url_credentials_become_proxy_authorization(self) -> None:
        proxy = self.listener(tls=True)
        self.assertTrue(self.reachable(f"https://user:secret@localhost:{proxy.port}"))
        self.assertEqual(proxy.authorizations, ["user:secret"])


def _relay_until_closed(left: socket.socket, right: socket.socket) -> None:
    import select

    with left, right:
        while True:
            readable = select.select([left, right], [], [], 5)[0]
            if not readable:
                return
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                (right if source is left else left).sendall(data)


class HostStartCheckTests(unittest.TestCase):
    """The Host renews the Server's answer before a strategy start (the engine reads it at node build)."""

    def test_only_starts_renew_the_answer(self) -> None:
        from types import SimpleNamespace

        from algorover_runtime_host.bindings.trading import ProductContext, TradingOperationBinding

        refreshed: list[str] = []
        client = SimpleNamespace(environment="local", request=lambda *_args, **_kwargs: {})
        context = ProductContext(lambda: "a" * 64, lambda arguments: {}, lambda slugs: [],
                                 lambda: refreshed.append("checked"))
        arguments = {"venue": "BINANCE", "mode": "demo", "instance_id": "si_x", "stop_policy": "keep",
                     "idempotency_key": "key-" + "x" * 16}
        TradingOperationBinding("trading.instance.start", client, context).invoke(dict(arguments))
        self.assertEqual(refreshed, ["checked"])
        TradingOperationBinding("trading.instance.stop", client, context).invoke(dict(arguments))
        TradingOperationBinding("trading.orders.list", client, context).invoke({"venue": "BINANCE", "mode": "demo"})
        self.assertEqual(refreshed, ["checked"])

    def test_a_failed_check_does_not_block_the_start(self) -> None:
        from algorover_runtime_host.application.service import BindingFailure
        from algorover_runtime_host.bindings.trading import product_context

        class Failing:
            def invoke(self, arguments):
                assert arguments == {"only_if_enabled": True}
                raise BindingFailure.known_no_effect("account_required", retry_safe=False, recovery=None)

        context = product_context(None, None, None, Failing())
        context.refresh_network_proxy()
        product_context(None, None, None).refresh_network_proxy()


if __name__ == "__main__":
    unittest.main()
