"""Host browser gateway (docs/architecture/design/10 sections 2-3 and 7; D22/D23)."""

from __future__ import annotations

import http.client
import json
import os
import socket
from pathlib import Path
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

from algorover_runtime_host.application import RuntimeApplication
from algorover_runtime_host.application.service import BindingFailure, BindingResult
from algorover_runtime_host.composition import FrontEndConfigBinding, FrontEnds, RuntimePlacement
from algorover_runtime_host.contracts.meta_tools import ToolExecutionCall
from algorover_runtime_host.contracts.operation import EffectCertainty
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.gateway import BrowserGateway
from algorover_runtime_host.gateway import events as gateway_events
from algorover_runtime_host.gateway.browser import MAX_STREAMS
from algorover_runtime_host.gateway.events import TradingEvents

RUNTIME_ID = "sha256:" + "4" * 64
ACCOUNT = "a" * 64


class Binding:
    def __init__(self, output):
        self.output = output
        self.calls = []

    def invoke(self, arguments):
        self.calls.append(arguments)
        return BindingResult.completed(self.output, EffectCertainty.KNOWN_NO_EFFECT, retry_safe=True)


class StartBinding:
    """A trading start: the confirmation shows the frozen prepared intent its owner returns."""

    def __init__(self):
        self.prepared = {"prepared_ref": "pi_abcdefghijklmnopqrst", "mode": "demo", "venue": "BINANCE",
                         "expires_at": "2026-10-07T00:10:00Z", "risk_digest": "sha256:" + "c" * 64, "consumed_by": None,
                         "summary": {"strategy": "trend-alpha", "version": "1.2.3", "preset": "default"}, "plan": None}
        self.expired = False
        self.calls = []

    def confirmation_details(self, arguments):
        if self.expired:
            raise BindingFailure.known_no_effect("prepared_intent_expired", retry_safe=False, recovery=None)
        return {"kind": "trading_prepared_intent", "prepared": self.prepared}

    def invoke(self, arguments):
        self.calls.append(arguments)
        raise BindingFailure.known_no_effect("instance_state_conflict", retry_safe=False, recovery=None,
                                             parameters={"actual": "stopping"})


class GatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.static = Path(temporary.name) / "ui_assets"
        (self.static / "app" / "assets").mkdir(parents=True)
        (self.static / "app" / "index.html").write_text("<!doctype html><title>AlgoRover</title>")
        (self.static / "app" / "assets" / "index-abcdef12.js").write_text("console.log(1)")
        self.status_binding = Binding({"runtime_id": RUNTIME_ID, "profile": "live", "capabilities": {}})
        self.logout_binding = Binding({"logged_out": True})
        self.start_binding = StartBinding()
        application = RuntimeApplication(profile_bindings={
            (RuntimeProfile.LIVE, "runtime.status"): self.status_binding,
            (RuntimeProfile.LIVE, "identity.logout"): self.logout_binding,
            (RuntimeProfile.LIVE, "trading.instance.start"): self.start_binding,
        })
        self.application = application
        self.gateway = BrowserGateway(RuntimeProfile.LIVE, application, port=0, static_root=self.static,
                                      account_ref=lambda: ACCOUNT)
        self.gateway.start()
        self.addCleanup(self.gateway.stop)
        self.port = int(self.gateway.url.rsplit(":", 1)[1])
        self.origin = f"http://127.0.0.1:{self.port}"

    def request(self, method: str, path: str, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        payload = None if body is None else json.dumps(body).encode()
        default = {"Host": f"127.0.0.1:{self.port}", "Origin": self.origin}
        if payload is not None:
            default["Content-Type"] = "application/json"
        merged = {name: value for name, value in {**default, **(headers or {})}.items() if value is not None}  # None: no such header
        connection.request(method, path, body=payload, headers=merged)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def token(self) -> str:
        """The page token, as the page reads it when it opens."""
        response, data = self.request("POST", "/app/api/session", {"open": True})
        self.assertEqual(response.status, 200, data)
        self.assertIsNone(response.getheader("Set-Cookie"))
        return json.loads(data)["csrf"]

    def test_static_front_end_is_served_with_a_strict_policy(self) -> None:
        response, data = self.request("GET", "/")
        self.assertEqual((response.status, data), (200, b"<!doctype html><title>AlgoRover</title>"))
        self.assertIn("default-src 'self'", response.getheader("Content-Security-Policy"))
        response, _ = self.request("GET", "/assets/app/assets/index-abcdef12.js")
        self.assertEqual(response.status, 200)
        self.assertIn("immutable", response.getheader("Cache-Control"))
        for path in ("/assets/../../secret", "/assets/missing.js", "/other"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0].status, 404)
        self.assertEqual(self.request("GET", "/", headers={"Host": "evil.example"})[0].status, 403)
        response, data = self.request("GET", "/app/api/health")
        self.assertEqual((response.status, json.loads(data)), (200, {"ok": True}))

    def test_an_event_stream_ends_as_soon_as_the_browser_leaves(self) -> None:
        class BlockingEvents:
            started, ended = Event(), Event()

            def stream(self, account, cursor, emit, still_signed_in, closed):
                self.started.set()
                closed.wait(10)
                self.ended.set()

        events = BlockingEvents()
        self.gateway.events = events
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request("GET", f"/app/api/events?csrf={self.token()}", headers={"Host": f"127.0.0.1:{self.port}",
                                                                                   "Origin": self.origin})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertTrue(events.started.wait(5))
        response.close()
        connection.close()  # the page went away
        self.assertTrue(events.ended.wait(3))
        deadline = time.monotonic() + 3
        while self.gateway._streams._value < MAX_STREAMS and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.gateway._streams._value, MAX_STREAMS)

    def test_any_page_of_this_origin_gets_the_token_and_every_api_call_needs_it(self) -> None:
        """No browser sign-in (ADR 0015): a typed or bookmarked address works in any browser, but
        other web sites can neither send this origin nor read the token."""
        response, data = self.request("POST", "/app/api/session", {})
        self.assertEqual((response.status, json.loads(data)), (200, {"csrf": self.gateway.csrf, "profile": "live"}))
        self.assertIsNone(response.getheader("Set-Cookie"))
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        for headers in ({"Origin": "http://evil.example"}, {"Origin": "null"},
                        {"Origin": f"http://127.0.0.1:{self.port + 1}"}, {"Host": "evil.example"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("POST", "/app/api/session", {}, headers=headers)[0].status, 403)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request("POST", "/app/api/session", body=b"{}", headers={"Host": f"127.0.0.1:{self.port}",
                                                                             "Content-Type": "application/json"})
        self.assertEqual(connection.getresponse().status, 403)  # a write without any Origin
        connection.close()
        for body in ({"launch": "x"}, {"open": "yes"}):
            with self.subTest(body=body):
                self.assertEqual(self.request("POST", "/app/api/session", body)[0].status, 400)
        token = self.token()
        for headers in ({}, {"X-AlgoRover-CSRF": "wrong"}):
            with self.subTest(headers=headers):
                response, data = self.request("POST", "/app/api/operations/runtime.status.get", {}, headers=headers)
                self.assertEqual((response.status, json.loads(data)["error"]["code"]), (401, "session_required"))
        self.assertEqual(self.request("POST", "/app/api/operations/runtime.status.get", {},
                                      headers={"X-AlgoRover-CSRF": token, "Origin": "http://evil.example"})[0].status, 403)
        response, data = self.request("POST", "/app/api/operations/runtime.status.get", {}, headers={"X-AlgoRover-CSRF": token})
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data)["output"]["runtime_id"], RUNTIME_ID)
        response, data = self.request("POST", "/app/api/operations/no.such.operation", {}, headers={"X-AlgoRover-CSRF": token})
        self.assertEqual((response.status, json.loads(data)["error"]["code"]), (400, "operation_unavailable"))

    def test_on_a_vps_the_page_may_be_opened_on_another_loopback_port_but_not_by_another_site(self) -> None:
        """ADR 0031: the SSH tunnel may end on another port of the user's computer than this one."""
        other = self.port + 1 if self.port < 65535 else self.port - 1
        opened = {"Host": f"127.0.0.1:{other}", "Origin": f"http://127.0.0.1:{other}"}
        # On the user's own computer the browser opens this very port: nothing else is accepted.
        self.assertEqual(self.request("GET", "/app/api/health", headers={**opened, "Origin": None})[0].status, 403)
        self.assertEqual(self.request("POST", "/app/api/session", {}, headers=opened)[0].status, 403)
        placement = ["local"]
        gateway = BrowserGateway(RuntimeProfile.LIVE, self.application, port=0, static_root=self.static,
                                 account_ref=lambda: ACCOUNT, tunnelled=lambda: placement[0] == "remote")
        gateway.start()
        self.addCleanup(gateway.stop)
        self.port = int(gateway.url.rsplit(":", 1)[1])
        self.origin = f"http://127.0.0.1:{self.port}"
        # The placement is asked for each request: it may be recorded after this Host started.
        self.assertEqual(self.request("POST", "/app/api/session", {}, headers=opened)[0].status, 403)
        placement[0] = "remote"
        self.assertEqual(self.request("POST", "/app/api/session", {})[0].status, 200)  # the same port still works
        response, data = self.request("GET", "/app/api/health", headers={**opened, "Origin": None})
        self.assertEqual((response.status, json.loads(data)), (200, {"ok": True}))
        self.assertEqual(self.request("GET", "/", headers={**opened, "Origin": None})[0].status, 200)
        response, data = self.request("POST", "/app/api/session", {}, headers=opened)
        self.assertEqual(response.status, 200, data)
        token = json.loads(data)["csrf"]
        response, data = self.request("POST", "/app/api/operations/runtime.status.get", {}, headers={**opened, "X-AlgoRover-CSRF": token})
        self.assertEqual((response.status, json.loads(data)["output"]["runtime_id"]), (200, RUNTIME_ID))
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request("GET", f"/app/api/events?csrf={token}&cursor=", headers={**opened, "Origin": "http://evil.example"})
        self.assertEqual(connection.getresponse().status, 401)
        connection.close()
        refused = (
            {"Host": "evil.example"}, {"Host": f"evil.example:{other}"}, {"Host": f"localhost:{other}"},
            {"Host": f"127.0.0.1.evil.example:{other}"}, {"Host": "127.0.0.1"}, {"Host": "127.0.0.1:0"},
            {"Host": f"127.0.0.1:{other}", "Origin": "http://evil.example"},
            {"Host": f"127.0.0.1:{other}", "Origin": f"http://evil.example:{other}"},
            # A page of another loopback port, or of the Host's own port, is another origin than the one opened.
            {"Host": f"127.0.0.1:{other}", "Origin": f"http://127.0.0.1:{self.port}"},
            {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{other}"},
            {"Host": f"127.0.0.1:{other}", "Origin": f"https://127.0.0.1:{other}"},
            {"Host": f"127.0.0.1:{other}", "Origin": "null"}, {"Host": f"127.0.0.1:{other}", "Origin": None},
        )
        for headers in refused:
            with self.subTest(headers=headers):
                self.assertEqual(self.request("POST", "/app/api/session", {}, headers=headers)[0].status, 403)
        for host in ("evil.example", f"evil.example:{other}", f"localhost:{other}", "127.0.0.1"):
            with self.subTest(host=host):
                response, data = self.request("GET", "/", headers={"Host": host, "Origin": None})
                self.assertEqual((response.status, json.loads(data)["error"]["code"]), (403, "invalid_host"))

    def test_the_event_stream_needs_the_token_so_other_sites_cannot_hold_its_slots(self) -> None:
        """A frame of another site requests the stream without an Origin header: only the token stops it."""
        class Events:
            def stream(self, account, cursor, emit, still_signed_in, closed):
                emit("heartbeat", None)

        self.gateway.events = Events()
        for path in ("/app/api/events", "/app/api/events?csrf=wrong"):
            with self.subTest(path=path):
                response, data = self.request("GET", path, headers={"Origin": None})
                self.assertEqual((response.status, json.loads(data)["error"]["code"]), (401, "session_required"))
        response, _data = self.request("GET", f"/app/api/events?csrf={self.token()}", headers={"Origin": "http://evil.example"})
        self.assertEqual(response.status, 401)
        response, data = self.request("GET", f"/app/api/events?csrf={self.token()}&cursor=", headers={"Origin": None})
        self.assertEqual((response.status, data), (200, b": heartbeat\n\n"))

    def test_an_opening_page_gets_the_page_the_assistant_asked_for_once(self) -> None:
        """A strategy link that reached the browser without its page part still opens the strategy."""
        page = "/_target/v1/strategy/trend-alpha/1.2.3/" + "a" * 64
        self.assertEqual(self.gateway.open_url("#" + page), f"{self.origin}/#{page}")
        self.assertEqual(self.gateway.open_url(), f"{self.origin}/")  # the assistant reopening without a target keeps it
        response, data = self.request("POST", "/app/api/session", {"open": True})
        self.assertEqual((response.status, json.loads(data)["next"]), (200, page))
        # Once: the next opening page (and a token refresh after a refused request) gets nothing.
        _response, data = self.request("POST", "/app/api/session", {"open": True})
        self.assertIsNone(json.loads(data)["next"])
        self.gateway.open_url("#" + page)
        _response, data = self.request("POST", "/app/api/session", {})
        self.assertNotIn("next", json.loads(data))
        self.assertEqual(self.gateway.take_requested_page(), page)

    def test_a_restarted_host_has_a_new_token(self) -> None:
        """The page takes up the new token after its first refused request (``session.ts``)."""
        old = self.token()
        port = self.port
        self.gateway.stop()
        restarted = BrowserGateway(RuntimeProfile.LIVE, self.application, port=port, static_root=self.static,
                                   account_ref=lambda: ACCOUNT)
        restarted.start()
        self.addCleanup(restarted.stop)
        self.assertEqual(self.request("POST", "/app/api/operations/runtime.status.get", {},
                                      headers={"X-AlgoRover-CSRF": old})[0].status, 401)
        response, _data = self.request("POST", "/app/api/operations/runtime.status.get", {},
                                       headers={"X-AlgoRover-CSRF": self.token()})
        self.assertEqual(response.status, 200)

    def test_rejected_arguments_are_logged_with_the_field_under_a_diagnostic_reference(self) -> None:
        csrf = self.token()
        with self.assertLogs("algorover_runtime_host.gateway", "WARNING") as logs:
            response, data = self.request("POST", "/app/api/operations/runtime.status.get", {"unexpected": "secret-value"},
                                          headers={"X-AlgoRover-CSRF": csrf})
        error = json.loads(data)["error"]
        self.assertEqual((response.status, error["code"]), (400, "schema_validation"))
        self.assertRegex(error["diagnostic_id"], r"^diag_[0-9a-f]{32}$")
        record = logs.records[0]
        self.assertEqual((record.operation_id, record.diagnostic_id), ("runtime.status.get", error["diagnostic_id"]))
        self.assertIn("unexpected", record.getMessage())
        self.assertNotIn("secret-value", record.getMessage())

    def test_attended_operation_needs_the_confirmation_of_the_same_record(self) -> None:
        headers = {"X-AlgoRover-CSRF": self.token()}
        _, data = self.request("POST", "/app/api/operations/identity.logout", {"local_only": True}, headers=headers)
        pending = json.loads(data)
        self.assertEqual(pending["status"], "confirmation_required")
        self.assertEqual(self.logout_binding.calls, [])
        confirmation = pending["confirmation"]
        response, _ = self.request("POST", f"/app/api/confirmations/{confirmation['result_ref']}",
                                   {"revision": confirmation["revision"], "binding_id": "binding_wrong"}, headers=headers)
        self.assertEqual(response.status, 409)
        response, data = self.request("POST", f"/app/api/confirmations/{confirmation['result_ref']}",
                                      {"revision": confirmation["revision"], "binding_id": confirmation["binding_id"]},
                                      headers=headers)
        self.assertEqual(response.status, 200, data)
        self.assertEqual((json.loads(data)["status"], json.loads(data)["output"]), ("completed", {"logged_out": True}))
        self.assertEqual(self.logout_binding.calls, [{"local_only": True}])

    def test_a_start_confirmation_carries_the_prepared_intent_and_failures_their_parameters(self) -> None:
        headers = {"X-AlgoRover-CSRF": self.token()}
        start = {"venue": "BINANCE", "mode": "demo", "prepared_ref": "pi_abcdefghijklmnopqrst",
                 "idempotency_key": "start-" + "x" * 16}
        _, data = self.request("POST", "/app/api/operations/trading.instance.start", start, headers=headers)
        pending = json.loads(data)
        self.assertEqual(pending["status"], "confirmation_required")
        confirmation = pending["confirmation"]
        # No local backtest of the strategy: the start shows no evidence beside the intent (ADR 0022).
        self.assertEqual(confirmation["details"], {"kind": "trading_prepared_intent", "prepared": self.start_binding.prepared, "evidence": None})
        self.assertIn("Start the prepared deployment pi_abcdefghijklmnopqrst on BINANCE Demo.", confirmation["snapshot"]["summary"])
        self.assertNotIn("details", confirmation["snapshot"])
        _, data = self.request("POST", f"/app/api/confirmations/{confirmation['result_ref']}",
                               {"revision": confirmation["revision"], "binding_id": confirmation["binding_id"]}, headers=headers)
        failure = json.loads(data)["failure"]
        self.assertEqual((failure["code"], failure["parameters"]), ("instance_state_conflict", {"actual": "stopping"}))

    def test_an_expired_prepared_intent_is_never_offered_for_confirmation(self) -> None:
        csrf = self.token()
        self.start_binding.expired = True
        start = {"venue": "BINANCE", "mode": "demo", "prepared_ref": "pi_abcdefghijklmnopqrst",
                 "idempotency_key": "start-" + "x" * 16}
        response, data = self.request("POST", "/app/api/operations/trading.instance.start", start,
                                      headers={"X-AlgoRover-CSRF": csrf})
        outcome = json.loads(data)
        self.assertEqual((response.status, outcome["status"], outcome["failure"]["code"]),
                         (200, "failed", "prepared_intent_expired"))
        self.assertEqual(self.application._results._records, {})
        self.assertEqual(self.start_binding.calls, [])

    def test_deep_windows_static_path_uses_the_extended_length_prefix(self) -> None:
        from algorover_runtime_host.gateway import browser

        deep = Path("C:/") / ("nested/" * 45) / "asset.js"
        with patch.object(browser.os, "name", "nt"):
            self.assertTrue(str(browser._filesystem(deep)).startswith("\\\\?\\"))
        self.assertEqual(browser._filesystem(Path("/short/asset.js")), Path("/short/asset.js"))

    def test_dashboard_open_through_the_application_returns_a_valid_link(self) -> None:
        from algorover_runtime_host.composition import DashboardOpenBinding
        from algorover_runtime_host.contracts.operation import first_operation_registry

        front_ends = FrontEnds({"live": self.gateway}, RUNTIME_ID)
        application = RuntimeApplication(profile_bindings={
            (RuntimeProfile.LIVE, "dashboard.open"): DashboardOpenBinding(front_ends, RuntimeProfile.LIVE)})
        descriptor = next(item for item in first_operation_registry().payload.operations if item.id == "dashboard.open")
        target = {"kind": "strategy", "slug": "trend-alpha", "version": "1.2.3", "content_sha256": "a" * 64}
        for arguments, fragment in (({}, ""), ({"target": target}, "#/_target/v1/strategy/trend-alpha/1.2.3/" + "a" * 64)):
            with self.subTest(arguments=arguments):
                call = ToolExecutionCall("call_dashboard_open", "dashboard.open", descriptor.schema_revision, "direct", arguments)
                outcome = application.execute_tools(RuntimeProfile.LIVE, (call,))["outcomes"][0]
                self.assertEqual(outcome["status"], "completed", outcome)  # the output schema accepts the URL
                self.assertEqual(outcome["output"]["url"], f"{self.origin}/{fragment}")

    def test_open_url_carries_the_page_to_open(self) -> None:
        front_ends = FrontEnds({"live": self.gateway}, RUNTIME_ID)
        target = {"kind": "strategy", "slug": "trend-alpha", "version": "1.2.3", "content_sha256": "a" * 64}
        url = front_ends.open("live", target)["url"]
        self.assertEqual(url, f"{self.origin}/#/_target/v1/strategy/trend-alpha/1.2.3/" + "a" * 64)
        self.assertTrue(front_ends.status("live")["ready"])


class PlacementTests(unittest.TestCase):
    """Remote mode: the page says whether it comes from this computer or the user's VPS."""

    def test_without_a_recorded_placement_only_a_pinned_remote_is_remote(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            services = Path(temporary) / "services.json"
            for content in (None, "", "{", "[]", json.dumps({"schema": "other", "placement": "remote"}),
                            json.dumps({"schema": "algorover-services-v1", "mode": "systemd"}),
                            json.dumps({"schema": "algorover-services-v1", "placement": "vps"}),
                            json.dumps({"schema": "algorover-services-v1", "placement": "remote", "pad": "x" * 70_000})):
                with self.subTest(content=content and content[:60]):
                    services.unlink(missing_ok=True)
                    if content is not None:
                        services.write_text(content)
                    self.assertEqual(RuntimePlacement(services, {"ALGOROVER_RUNTIME_PLACEMENT": "remote"})(), "remote")
                    for environ in ({}, {"ALGOROVER_RUNTIME_PLACEMENT": "local"}, {"ALGOROVER_RUNTIME_PLACEMENT": "Remote"},
                                    {"ALGOROVER_RUNTIME_PLACEMENT": ""}):
                        self.assertEqual(RuntimePlacement(services, environ)(), "local", environ)

    def test_detached_services_are_reported_as_not_starting_by_themselves(self) -> None:
        """No service manager runs the services (``mode`` is ``detached``): the page and the
        status say so, and stop saying it once a service manager runs them again."""
        def record(mode: str | None) -> None:
            replacement = services.with_suffix(".tmp")
            replacement.write_text(json.dumps({"schema": "algorover-services-v1", "mode": mode, "placement": "local"}))
            replacement.replace(services)

        class Gateway:
            url = "http://127.0.0.1:9797"

        with tempfile.TemporaryDirectory() as temporary:
            services = Path(temporary) / "services.json"
            placement = RuntimePlacement(services, {})
            self.assertTrue(placement.autostart(), "nothing recorded yet")
            binding = FrontEndConfigBinding(Binding({"product": "algorover"}), placement, placement.autostart)
            front_ends = FrontEnds({"live": Gateway()}, RUNTIME_ID, placement, placement.autostart)
            for mode, expected in (("detached", False), ("systemd", True), ("detached", False), (None, True)):
                with self.subTest(mode=mode):
                    record(mode)
                    self.assertEqual(binding.invoke({}).output.get("autostart", True), expected)
                    self.assertEqual(front_ends.status("live").get("autostart", True), expected)
            record("launchd")
            self.assertEqual(binding.invoke({}).output, {"product": "algorover", "placement": "local"},
                             "the field is only given when the services do not start by themselves")

    def test_the_recorded_placement_wins_and_a_running_host_follows_it(self) -> None:
        """A Host that was already running when the plugin first reached it over SSH was started
        without the placement; bootstrap records it and the page shows it without a restart."""
        def record(placement: str) -> None:
            # Bootstrap replaces the file atomically (services.mjs atomicWrite).
            replacement = services.with_suffix(".tmp")
            replacement.write_text(json.dumps({"schema": "algorover-services-v1", "mode": "systemd", "placement": placement}))
            replacement.replace(services)

        with tempfile.TemporaryDirectory() as temporary:
            services = Path(temporary) / "services.json"
            started_here = RuntimePlacement(services, {})
            started_on_vps = RuntimePlacement(services, {"ALGOROVER_RUNTIME_PLACEMENT": "remote"})
            self.assertEqual((started_here(), started_on_vps()), ("local", "remote"))
            binding = FrontEndConfigBinding(Binding({"product": "algorover"}), started_here)
            self.assertEqual(binding.invoke({}).output["placement"], "local")
            for placement in ("remote", "local", "remote"):
                with self.subTest(placement=placement):
                    record(placement)
                    self.assertEqual((started_here(), started_on_vps()), (placement, placement))
                    self.assertEqual(binding.invoke({}).output["placement"], placement)
            services.unlink()
            self.assertEqual((started_here(), started_on_vps()), ("local", "remote"))

    def test_front_end_configuration_and_status_carry_the_placement(self) -> None:
        owner = Binding({"product": "algorover", "version": "1.0.0"})
        result = FrontEndConfigBinding(owner, lambda: "remote").invoke({})
        self.assertEqual(result.output, {"product": "algorover", "version": "1.0.0", "placement": "remote",
                                         "placement_host": socket.gethostname().split(".", 1)[0][:63]})
        self.assertEqual(FrontEndConfigBinding(owner, lambda: "local").invoke({}).output, {"product": "algorover", "version": "1.0.0", "placement": "local"})
        self.assertEqual((result.effect, result.retry_safe), (EffectCertainty.KNOWN_NO_EFFECT, True))
        self.assertEqual(owner.output, {"product": "algorover", "version": "1.0.0"}, "the owner's output is not changed")

        class Gateway:
            url = "http://127.0.0.1:9797"

        self.assertEqual(FrontEnds({"live": Gateway()}, RUNTIME_ID, lambda: "remote").status("live")["placement"], "remote")
        self.assertEqual(FrontEnds({"live": Gateway()}, RUNTIME_ID).status("live")["placement"], "local")

    def test_a_failed_owner_is_not_wrapped(self) -> None:
        class Failing:
            def invoke(self, arguments):
                raise BindingFailure.known_no_effect("owner_temporarily_unavailable", retry_safe=True, recovery=None)

        with self.assertRaises(BindingFailure):
            FrontEndConfigBinding(Failing(), lambda: "remote").invoke({})


class FakeTradingClient:
    """Stands in for the trading service subscription."""

    messages: list[dict] = []
    connections = 0
    fail = False

    def __init__(self, *args, **kwargs) -> None:
        FakeTradingClient.connections += 1

    def subscribe(self, accounts, on_message, stop) -> None:
        if FakeTradingClient.fail:
            raise OSError("refused")
        self.accounts = accounts
        for message in FakeTradingClient.messages:
            on_message(message)
        stop.wait()

    def close(self) -> None:
        pass


class TradingEventTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        from algorover_core.trading.accounts import AccountIdentity, write_account_identity

        self.mine = AccountIdentity("production", ACCOUNT, "BINANCE", "demo")
        self.theirs = AccountIdentity("production", "b" * 64, "BINANCE", "demo")
        for identity in (self.mine, self.theirs):
            write_account_identity(self.root, identity)
        FakeTradingClient.messages, FakeTradingClient.connections, FakeTradingClient.fail = [], 0, False
        for name, value in (("TradingClient", FakeTradingClient), ("read_auth_token", lambda root: b"token")):
            patcher = patch.object(gateway_events, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_stream(self, cursor, *, seconds=0.5, **options):
        emitted: list[tuple[str, dict | None]] = []
        closed = Event()
        events = TradingEvents(self.root, "production", RUNTIME_ID, **options)
        thread = Thread(target=events.stream, args=(ACCOUNT, cursor, lambda kind, value: emitted.append((kind, value)) or True,
                                                    lambda: True, closed))
        thread.start()
        time.sleep(seconds)
        closed.set()
        thread.join(5)
        return emitted

    def test_only_the_users_accounts_and_engines_are_relayed(self) -> None:
        self.assertEqual(TradingEvents(self.root, "production", RUNTIME_ID).owned(ACCOUNT, {self.mine.key: 3, self.theirs.key: 1}),
                         {self.mine.key: 3})
        FakeTradingClient.messages = [
            {"type": "event", "trading_account_key": self.mine.key, "seq": 4, "event_type": "instance.changed"},
            {"type": "event", "trading_account_key": self.theirs.key, "seq": 9, "event_type": "instance.changed"},
            {"type": "service_event", "event_type": "service.state_changed",
             "payload": {"engines": [{"account_ref": ACCOUNT}, {"account_ref": "b" * 64}]}},
        ]
        emitted = self.run_stream({self.mine.key: 3, self.theirs.key: 1})
        kinds = [kind for kind, _ in emitted]
        self.assertEqual(kinds[:2], ["trading.event", "trading.service"])
        self.assertEqual(emitted[0][1]["seq"], 4)
        self.assertEqual(emitted[1][1]["payload"]["engines"], [{"account_ref": ACCOUNT}])

    def test_a_closed_stream_ends_without_waiting_for_the_heartbeat(self) -> None:
        closed = Event()
        events = TradingEvents(self.root, "production", RUNTIME_ID)  # 15 s heartbeat
        thread = Thread(target=events.stream, args=(ACCOUNT, {self.mine.key: 0}, lambda kind, value: True, lambda: True, closed))
        thread.start()
        time.sleep(0.2)
        closed.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        emitted = self.run_stream({}, seconds=1.0, heartbeat=0.3)
        self.assertGreaterEqual([kind for kind, _ in emitted].count("heartbeat"), 2)

    def test_unavailable_service_is_reported_and_retried(self) -> None:
        FakeTradingClient.fail = True
        emitted = self.run_stream({}, seconds=0.35, retry=0.1)
        self.assertIn("trading.service_unavailable", [kind for kind, _ in emitted])
        self.assertGreaterEqual(FakeTradingClient.connections, 2)

    def test_a_slow_client_gets_resync_and_is_disconnected(self) -> None:
        FakeTradingClient.messages = [{"type": "event", "trading_account_key": self.mine.key, "seq": n,
                                       "event_type": "x"} for n in range(1, gateway_events.QUEUE_LIMIT + 50)]
        emitted: list[str] = []
        closed = Event()
        events = TradingEvents(self.root, "production", RUNTIME_ID)
        started = Event()

        def slow(kind, value):
            started.set()
            time.sleep(0.2)  # the relay fills the queue meanwhile
            emitted.append(kind)
            return True

        thread = Thread(target=events.stream, args=(ACCOUNT, {self.mine.key: 0}, slow, lambda: True, closed))
        thread.start()
        thread.join(10)
        closed.set()
        self.assertFalse(thread.is_alive())
        self.assertEqual(emitted[-1], "trading.resync")


if __name__ == "__main__":
    unittest.main()
