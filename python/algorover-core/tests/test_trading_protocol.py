from __future__ import annotations

from multiprocessing.connection import AuthenticationError, Client
import errno
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

from algorover_core.trading import protocol, transport
from algorover_core.trading.accounts import (
    AccountIdentity, account_directory, key_fingerprint, service_directory, trading_account_key, write_account_identity,
)
from algorover_core.trading import endpoints
from algorover_core.trading.endpoints import (
    engine_address, ensure_auth_token, ensure_private_directory, read_auth_token, socket_directory,
    supervisor_address, token_path, transport_family,
)
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.states import ENGINE_STATES, action, state_object
from algorover_core.trading.transport import Session, TradingClient, TransportServer

ACCOUNT = "a" * 64
KEY = trading_account_key("production", ACCOUNT, "BINANCE", "demo")


class AccountKeyTests(unittest.TestCase):
    def test_key_separates_environment_venue_and_mode(self) -> None:
        keys = {
            trading_account_key(environment, ACCOUNT, venue, mode)
            for environment in ("production", "local") for venue in ("BINANCE", "OKX") for mode in ("demo", "live")
        }
        self.assertEqual(len(keys), 8)
        self.assertEqual(KEY, trading_account_key("production", ACCOUNT, "BINANCE", "demo"))
        self.assertRegex(KEY, r"^ta_[0-9a-f]{32}$")

    def test_invalid_inputs_are_rejected(self) -> None:
        for arguments in (("prod", ACCOUNT, "BINANCE", "demo"), ("local", "A" * 64, "BINANCE", "demo"),
                          ("local", ACCOUNT, "binance", "demo"), ("local", ACCOUNT, "BINANCE", "paper")):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                trading_account_key(*arguments)

    def test_key_fingerprint_does_not_reveal_the_key(self) -> None:
        fingerprint = key_fingerprint("secret-api-key")
        self.assertTrue(fingerprint.startswith("key:"))
        self.assertNotIn("secret", fingerprint)


@unittest.skipIf(os.name == "nt", "POSIX permission bits")
class AccountDirectoryTests(unittest.TestCase):
    """The journal refuses to back up below a directory others can write (06 section 6)."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "state"
        self.root.mkdir(mode=0o700)
        self.addCleanup(os.umask, os.umask(0o002))  # Ubuntu's default for an ordinary user
        self.identity = AccountIdentity("production", ACCOUNT, "BINANCE", "demo")

    @staticmethod
    def mode(path: Path) -> int:
        return path.stat().st_mode & 0o7777

    def test_new_account_directories_are_private_under_a_group_writable_umask(self) -> None:
        directory = write_account_identity(self.root, self.identity)
        self.assertEqual(directory, account_directory(self.root, KEY))
        for path in (service_directory(self.root), directory.parent, directory):
            self.assertEqual(self.mode(path), 0o700, path)

    def test_directories_an_earlier_version_left_group_writable_lose_write_access_only(self) -> None:
        directory = account_directory(self.root, KEY)
        directory.mkdir(parents=True, mode=0o700)  # as earlier versions did: the parents follow the umask
        self.assertEqual(self.mode(directory.parent), 0o775)
        service_directory(self.root).chmod(0o777)
        write_account_identity(self.root, self.identity)
        self.assertEqual(self.mode(service_directory(self.root)), 0o755)
        self.assertEqual(self.mode(directory.parent), 0o755)
        self.assertEqual(self.mode(directory), 0o700)

    def test_the_state_root_and_directories_that_already_pass_are_left_alone(self) -> None:
        self.root.chmod(0o775)
        accounts = service_directory(self.root) / "accounts"
        accounts.mkdir(parents=True)
        service_directory(self.root).chmod(0o750)
        accounts.chmod(0o1777)  # sticky: the journal accepts it
        write_account_identity(self.root, self.identity)
        self.assertEqual(self.mode(self.root), 0o775)
        self.assertEqual(self.mode(service_directory(self.root)), 0o750)
        self.assertEqual(self.mode(accounts), 0o1777)

    def test_a_linked_accounts_directory_is_not_changed(self) -> None:
        elsewhere = Path(self.temporary.name) / "elsewhere"
        elsewhere.mkdir(mode=0o775)
        elsewhere.chmod(0o775)
        service_directory(self.root).mkdir(mode=0o700)
        (service_directory(self.root) / "accounts").symlink_to(elsewhere, target_is_directory=True)
        directory = write_account_identity(self.root, self.identity)
        self.assertTrue((directory / "account.json").is_file())
        self.assertEqual(self.mode(elsewhere), 0o775)


class MessageTests(unittest.TestCase):
    def test_account_commands_need_account_key_and_idempotency_key(self) -> None:
        with self.assertRaises(ProtocolError) as missing_account:
            protocol.request("r1", "instance.start", arguments={}, idempotency_key="k" * 16)
        self.assertEqual(missing_account.exception.code, "arguments_invalid")
        with self.assertRaises(ProtocolError) as missing_key:
            protocol.request("r1", "instance.start", trading_account_key=KEY)
        self.assertEqual(missing_key.exception.code, "idempotency_key_required")
        protocol.request("r1", "instance.start", trading_account_key=KEY, idempotency_key="k" * 16)

    def test_queries_reject_idempotency_keys_and_service_requests_reject_accounts(self) -> None:
        with self.assertRaises(ProtocolError):
            protocol.request("r1", "state.snapshot", trading_account_key=KEY, idempotency_key="k" * 16)
        with self.assertRaises(ProtocolError):
            protocol.request("r1", "service.status", trading_account_key=KEY)
        protocol.request("r1", "service.status")
        protocol.request("r1", "engine.restart", trading_account_key=KEY, idempotency_key="k" * 16)

    def test_unknown_request_and_malformed_messages(self) -> None:
        with self.assertRaises(ProtocolError) as unknown:
            protocol.validate({"type": "request", "id": "r1", "name": "instance.teleport", "trading_account_key": None,
                               "arguments": {}, "idempotency_key": None})
        self.assertEqual(unknown.exception.code, "unknown_request")
        for data in (b"not json", b"[1,2]", b'{"a": NaN}', b"\xff"):
            with self.subTest(data=data), self.assertRaises(ProtocolError):
                protocol.decode(data)
        with self.assertRaises(ProtocolError):
            protocol.validate({"type": "subscribe", "id": "s", "accounts": {KEY: -1}})

    def test_error_catalog_carries_retry_safety(self) -> None:
        self.assertTrue(ProtocolError("trading_service_unavailable").retry_safe)
        self.assertFalse(ProtocolError("instance_state_conflict").retry_safe)
        with self.assertRaises(ValueError):
            ProtocolError("made_up_code")

    def test_state_objects_only_accept_their_vocabulary(self) -> None:
        value = state_object("ready", ENGINE_STATES, actions=[action("restart_engine", "trading.engine.restart")])
        self.assertEqual(value["state"], "ready")
        self.assertEqual(value["actions"][0]["requires_confirmation"], False)
        with self.assertRaises(ValueError):
            state_object("running", ENGINE_STATES)


class EndpointTests(unittest.TestCase):
    def test_socket_paths_fit_the_macos_limit_and_carry_environment(self) -> None:
        for environment in ("production", "local"):
            directory = socket_directory(environment)
            self.assertEqual(directory.name, environment)
            self.assertLess(len(str(directory / "engine-000000000000.sock")), 104)
        with self.assertRaises(ValueError):
            socket_directory("staging")

    def test_long_explicit_runtime_roots_keep_separate_socket_namespaces(self) -> None:
        # Only compute simulated directories; no real Local socket is created or listened on.
        paths = []
        for root in ("/first/" + "a" * 140, "/second/" + "b" * 140):
            with patch.dict(os.environ, {"XDG_RUNTIME_DIR": root}), \
                    patch.object(Path, "is_dir", return_value=True), \
                    patch.object(endpoints, "_user_hash", return_value="test-user"):
                directory = socket_directory("local")
                self.assertEqual(socket_directory("local"), directory)
                self.assertLess(len(str(directory / "engine-000000000000.sock")), 104)
                self.assertEqual(directory.name, "local")
                self.assertNotEqual(directory, Path("/tmp/algorover-test-user/local"))
                paths.append(directory)
        self.assertNotEqual(*paths)

    def test_long_explicit_runtime_root_keeps_user_isolation(self) -> None:
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/runtime/" + "a" * 140}), \
                patch.object(Path, "is_dir", return_value=True):
            with patch.object(endpoints, "_user_hash", return_value="first-user"):
                first = socket_directory("production")
            with patch.object(endpoints, "_user_hash", return_value="second-user"):
                second = socket_directory("production")
        self.assertNotEqual(first, second)
        self.assertIn("first-user", first.parent.name)
        self.assertIn("second-user", second.parent.name)

    def test_short_explicit_runtime_root_keeps_existing_path(self) -> None:
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": "short-run"}), \
                patch.object(Path, "is_dir", return_value=True):
            self.assertEqual(socket_directory("local"), Path("short-run/algorover/local"))

    def test_default_runtime_root_keeps_existing_short_and_long_paths(self) -> None:
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}), \
                patch.object(endpoints, "_user_hash", return_value="test-user"):
            with patch.object(endpoints.tempfile, "gettempdir", return_value="/short-tmp"):
                self.assertEqual(socket_directory("local"), Path("/short-tmp/algorover-test-user/local"))
            with patch.object(endpoints.tempfile, "gettempdir", return_value="/long-tmp/" + "a" * 140):
                self.assertEqual(socket_directory("local"), Path("/tmp/algorover-test-user/local"))

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_private_directory_and_token_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = ensure_private_directory(root / "sockets" / "local")
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            token = ensure_auth_token(root)
            self.assertEqual(token, ensure_auth_token(root))
            self.assertEqual(token_path(root).stat().st_mode & 0o777, 0o600)
            token_path(root).write_text("short")
            with self.assertRaises(PermissionError):
                read_auth_token(root)

    def test_only_linux_eperm_selects_tcp(self) -> None:
        select_transport_family = getattr(endpoints, "select_transport_family", None)
        self.assertIsNotNone(select_transport_family)

        def denied() -> None:
            raise PermissionError(errno.EPERM, "Operation not permitted")

        def refused() -> None:
            raise PermissionError(errno.EACCES, "Permission denied")

        self.assertEqual(select_transport_family("linux", denied), "AF_INET")
        self.assertEqual(select_transport_family("linux", lambda: None), "AF_UNIX")
        self.assertEqual(select_transport_family("darwin", denied), "AF_UNIX")
        self.assertEqual(select_transport_family("win32", denied), "AF_PIPE")
        with self.assertRaises(PermissionError) as access:
            select_transport_family("linux", refused)
        self.assertEqual(access.exception.errno, errno.EACCES)

    def test_tcp_addresses_are_port_files_under_the_state_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, \
                patch("algorover_core.trading.endpoints.transport_family", return_value="AF_INET"):
            root = Path(temporary)
            self.assertEqual(supervisor_address("local", root), str(root / "tradingd" / "tcp-port"))
            self.assertEqual(engine_address("local", KEY, root),
                             str(root / "tradingd" / "accounts" / KEY / "tcp-port"))
            with self.assertRaises(ValueError):
                supervisor_address("local")

    @unittest.skipUnless(sys.platform == "linux", "the live probe is the Linux fallback")
    def test_this_linux_keeps_unix_sockets_when_the_probe_succeeds(self) -> None:
        self.assertEqual(transport_family(), "AF_UNIX")

    def test_package_does_not_import_nautilus(self) -> None:
        code = ("import sys, algorover_core.trading.transport, algorover_core.trading.endpoints, "
                "algorover_core.trading.accounts; "
                "assert 'nautilus_trader' not in sys.modules")
        completed = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)


class EchoHandler:
    def __init__(self) -> None:
        self.events_sent = Event()
        self.subscription_ended = Event()

    def welcome(self, session: Session) -> dict:
        return protocol.welcome(environment=session.environment, runtime_id="sha256:" + "1" * 64,
                                read_only=session.read_only, capabilities={"max_instances_per_account": 1},
                                service={"state": "running"})

    def handle_request(self, session: Session, message: dict) -> dict:
        if message["name"] == "instance.halt":
            raise ProtocolError("instance_not_found", "no such instance", {"instance_id": "si_x"})
        if message["name"] == "instance.release_halt":
            time.sleep(1.0)
        if message["name"] == "instance.delete":
            raise RuntimeError("bug")
        return {"name": message["name"], "arguments": message["arguments"], "client": session.client}

    def handle_subscribe(self, session: Session, message: dict, send) -> None:
        for key, since in message["accounts"].items():
            for seq in range(since + 1, since + 4):
                send(protocol.event(key, seq, "instance.state_changed", "2026-09-28T00:00:00Z", {"seq": seq}))
        self.events_sent.set()
        if session.closed.wait(5):
            self.subscription_ended.set()


class PrepareRefusalLogTests(unittest.TestCase):
    def test_prepare_refusal_keeps_strategy_venue_mode_and_capability(self) -> None:
        """EP-500: the refusal names what was being prepared, so diagnostics can find the strategy."""
        from algorover_core.trading.transport import _log_prepare_refusal

        error = ProtocolError("venue_capability_insufficient", "venue UPBIT has no live instrument provider",
                              {"venue": "UPBIT", "mode": "live", "capability": "live_instrument_lookup"})
        with self.assertLogs("algorover.trading.transport", level="ERROR") as captured:
            _log_prepare_refusal("r6", error, {"strategy_slug": "powerx-momentum-reversal",
                                               "strategy_version": "2.3.0"})
        self.assertIn("request_id=r6 strategy=powerx-momentum-reversal@2.3.0", captured.output[0])
        self.assertEqual(captured.records[0].params, {
            "code": "venue_capability_insufficient", "detail": "venue UPBIT has no live instrument provider",
            "strategy": "powerx-momentum-reversal@2.3.0", "venue": "UPBIT", "mode": "live",
            "capability": "live_instrument_lookup",
        })
        with self.assertLogs("algorover.trading.transport", level="ERROR") as captured:
            _log_prepare_refusal("r7", error, {"strategy_slug": "bad name\nstrategy=x"})
        self.assertNotIn("strategy=", captured.output[0])


@unittest.skipIf(os.name == "nt", "the POSIX transport is exercised here; Windows pipes need a Windows host")
class TransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        self.address = str(Path(self.temporary.name) / "t.sock")
        self.authkey = b"k" * 64
        self.handler = EchoHandler()
        self.server = TransportServer(self.address, "AF_UNIX", self.authkey, self.handler, environment="local")
        self.server.start()
        self.addCleanup(self.server.close)

    def client(self, *, authkey: bytes | None = None, environment: str = "local") -> TradingClient:
        client = TradingClient(self.address, "AF_UNIX", authkey or self.authkey, environment=environment,
                               client_name="host-live", runtime_id="sha256:" + "2" * 64)
        self.addCleanup(client.close)
        return client

    def test_prepare_refusal_is_logged_for_diagnostics(self) -> None:
        from algorover_core.trading.transport import _log_prepare_refusal

        with self.assertLogs("algorover.trading.transport", level="ERROR") as captured:
            _log_prepare_refusal(
                "r12",
                ProtocolError("instrument_not_listed", "OKX does not list SOL-USDT-SWAP.OKX"),
            )
        self.assertIn(
            "trading.instance.prepare_failed code=instrument_not_listed request_id=r12",
            captured.output[0],
        )
        self.assertNotIn("strategy=", captured.output[0])

    def test_connections_opened_at_once_are_queued_not_refused(self) -> None:
        # Listener's default queue of 1 refuses simultaneous connections on macOS (a client reading
        # several trading accounts at once opens one connection per account).
        with patch.object(transport, "Listener", wraps=transport.Listener) as listener:
            server = TransportServer(str(Path(self.temporary.name) / "q.sock"), "AF_UNIX", self.authkey, self.handler,
                                     environment="local")
            server.start()
            self.addCleanup(server.close)
        self.assertEqual(listener.call_args.kwargs["backlog"], transport.LISTEN_BACKLOG)
        self.assertGreaterEqual(transport.LISTEN_BACKLOG, 16)
        answers: list[str] = []
        clients = [self.client() for _ in range(12)]
        readers = [Thread(target=lambda client=client: answers.append(client.request("service.status")["name"]))
                   for client in clients]
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join(10)
        self.assertEqual(answers, ["service.status"] * 12)

    def test_request_response_and_error_mapping(self) -> None:
        client = self.client()
        self.assertEqual(client.request("service.status")["client"], "host-live")
        self.assertFalse(client.welcome["read_only"])
        with self.assertRaises(ProtocolError) as failure:
            client.request("instance.halt", trading_account_key=KEY, idempotency_key="k" * 16)
        self.assertEqual(failure.exception.code, "instance_not_found")
        self.assertEqual(failure.exception.parameters, {"instance_id": "si_x"})
        with self.assertRaises(ProtocolError) as internal:
            client.request("instance.delete", trading_account_key=KEY, idempotency_key="k" * 16)
        self.assertEqual(internal.exception.code, "internal_error")
        # The connection survives handler errors.
        self.assertEqual(client.request("settings.get")["name"], "settings.get")

    def test_socket_is_private(self) -> None:
        self.assertEqual(os.stat(self.address).st_mode & 0o777, 0o600)

    def test_wrong_token_and_wrong_environment_are_refused(self) -> None:
        with self.assertRaises(ProtocolError) as unauthenticated:
            self.client(authkey=b"x" * 64).request("service.status")
        self.assertEqual(unauthenticated.exception.code, "trading_service_unavailable")
        with self.assertRaises(ProtocolError) as environment:
            self.client(environment="production").request("service.status")
        self.assertEqual(environment.exception.code, "environment_mismatch")

    def test_other_major_version_is_read_only(self) -> None:
        client = self.client()
        client._hello = {**client._hello, "major": protocol.PROTOCOL_MAJOR + 1}
        self.assertEqual(client.request("service.status")["name"], "service.status")
        self.assertTrue(client.welcome["read_only"])
        client.request("service.drain", idempotency_key="k" * 16)
        with self.assertRaises(ProtocolError) as blocked:
            client.request("instance.start", trading_account_key=KEY, idempotency_key="k" * 16)
        self.assertEqual(blocked.exception.code, "read_only_connection")

    def test_timeout_drops_the_connection_and_the_next_request_reconnects(self) -> None:
        client = self.client()
        with self.assertRaises(ProtocolError) as timeout:
            client.request("instance.release_halt", trading_account_key=KEY, idempotency_key="k" * 16, timeout=0.2)
        self.assertEqual(timeout.exception.code, "trading_service_unavailable")
        # The service received the request and did not answer: its outcome is unknown.
        self.assertEqual(timeout.exception.parameters, {"delivery": "sent"})
        self.assertEqual(client._idle, [])
        self.assertEqual(client.request("service.status")["name"], "service.status")

    def test_an_idle_connection_closed_by_the_service_is_replaced_before_sending(self) -> None:
        client = self.client()
        self.assertEqual(client.request("service.status")["name"], "service.status")
        self.assertEqual(len(client._idle), 1)
        # The service restarts: the pooled connection is dead, the request goes out on a new one.
        self.server.close()
        deadline = time.monotonic() + 2
        while self.server._connections and time.monotonic() < deadline:
            time.sleep(0.05)  # as when the service process exits: its sockets are gone
        self.server = TransportServer(self.address, "AF_UNIX", self.authkey, self.handler, environment="local")
        self.server.start()
        self.addCleanup(self.server.close)
        self.assertEqual(client.request("settings.get")["name"], "settings.get")

    def test_a_failed_send_on_a_pooled_connection_is_retried_once_on_a_new_one(self) -> None:
        client = self.client()

        class Stale:
            closed = False

            def poll(self, timeout: float = 0.0) -> bool:
                return False

            def send_bytes(self, data: bytes) -> None:
                raise BrokenPipeError

            def close(self) -> None:
                self.closed = True

        stale = Stale()
        client._idle.append(stale)
        self.assertEqual(client.request("service.status")["name"], "service.status")
        self.assertTrue(stale.closed)
        self.assertNotIn(stale, client._idle)

    def test_a_silent_connection_does_not_hold_up_other_clients(self) -> None:
        silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(silent.close)
        silent.connect(self.address)  # connects and never answers the challenge
        started = time.monotonic()
        self.assertEqual(self.client().request("service.status")["name"], "service.status")
        self.assertLess(time.monotonic() - started, 1.0)

    def test_a_client_stalled_inside_a_frame_is_disconnected_at_the_deadline(self) -> None:
        with patch.object(transport, "HELLO_TIMEOUT_SECONDS", 0.5):
            stalled = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(stalled.close)
            stalled.connect(self.address)
            stalled.settimeout(5)
            self.assertTrue(stalled.recv(1024))  # the challenge
            stalled.sendall(b"\x00\x00")         # half of a frame header, then nothing
            started = time.monotonic()
            self.assertEqual(stalled.recv(1024), b"")  # the service closed it
            self.assertLess(time.monotonic() - started, 3.0)
            self.assertEqual(self.client().request("service.status")["name"], "service.status")
        deadline = time.monotonic() + 2
        while len(self.server._connections) > 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertLessEqual(len(self.server._connections), 1)  # only the pooled client connection

    def test_a_wrong_key_is_rejected_and_logged_without_affecting_others(self) -> None:
        with self.assertLogs("algorover.trading.transport", "WARNING") as logs:
            with self.assertRaises(AuthenticationError):
                Client(self.address, family="AF_UNIX", authkey=b"x" * 64)
            deadline = time.monotonic() + 2
            while not logs.records and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertIn("unauthenticated", logs.output[0])
        with self.assertRaises(ProtocolError) as refused:
            self.client(authkey=b"x" * 64).request("service.status")
        self.assertEqual(refused.exception.parameters, {"delivery": "not_sent"})
        self.assertEqual(self.client().request("service.status")["name"], "service.status")

    def test_close_wakes_the_accept_loop(self) -> None:
        self.server.close()
        self.assertFalse(self.server._accept_thread.is_alive())

    def test_a_slow_request_does_not_hold_up_the_others(self) -> None:
        client = self.client()
        slow = Thread(target=client.request, args=("instance.release_halt",),
                      kwargs={"trading_account_key": KEY, "idempotency_key": "k" * 16}, daemon=True)
        slow.start()
        time.sleep(0.1)
        started = time.monotonic()
        self.assertEqual(client.request("service.status")["name"], "service.status")
        self.assertLess(time.monotonic() - started, 0.5)
        slow.join(5)
        self.assertLessEqual(len(client._idle), 2)  # connections are reused, not opened per request

    def test_waiting_for_a_free_connection_is_bounded_and_sends_nothing(self) -> None:
        client = TradingClient(self.address, "AF_UNIX", self.authkey, environment="local",
                               client_name="host-live", runtime_id="sha256:" + "2" * 64, pool_size=1)
        self.addCleanup(client.close)
        slow = Thread(target=client.request, args=("instance.release_halt",),
                      kwargs={"trading_account_key": KEY, "idempotency_key": "k" * 16}, daemon=True)
        slow.start()
        time.sleep(0.1)
        with self.assertRaises(ProtocolError) as busy:
            client.request("service.status", timeout=0.2)
        self.assertEqual(busy.exception.code, "trading_service_busy")
        self.assertTrue(busy.exception.retry_safe)
        self.assertEqual(busy.exception.parameters, {"delivery": "not_sent"})
        slow.join(5)
        self.assertEqual(client.request("service.status")["name"], "service.status")

    def test_subscription_streams_events_after_the_cursor(self) -> None:
        client = self.client()
        received: list[dict] = []
        stop = Event()
        thread = Thread(target=client.subscribe, args=({KEY: 5}, received.append, stop), daemon=True)
        thread.start()
        self.assertTrue(self.handler.events_sent.wait(5))
        deadline = time.monotonic() + 5
        while len(received) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        stop.set()
        thread.join(5)
        self.assertEqual([message["seq"] for message in received], [6, 7, 8])

    def test_a_subscription_ends_as_soon_as_the_subscriber_goes_away(self) -> None:
        client = self.client()
        stop = Event()
        thread = Thread(target=client.subscribe, args=({KEY: 0}, lambda message: None, stop), daemon=True)
        thread.start()
        self.assertTrue(self.handler.events_sent.wait(5))
        stop.set()
        thread.join(5)
        self.assertTrue(self.handler.subscription_ended.wait(1.5))
        deadline = time.monotonic() + 2
        while self.server._connections and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.server._connections, set())

    def test_unavailable_service(self) -> None:
        self.server.close()
        with self.assertRaises(ProtocolError) as failure:
            self.client().request("service.status")
        self.assertEqual(failure.exception.code, "trading_service_unavailable")
        self.assertTrue(failure.exception.retry_safe)
        self.assertEqual(failure.exception.parameters, {"delivery": "not_sent"})

    def test_stale_socket_file_is_replaced_but_regular_files_are_not(self) -> None:
        self.server.close()
        restarted = TransportServer(self.address, "AF_UNIX", self.authkey, self.handler, environment="local")
        Path(self.address).unlink(missing_ok=True)
        Path(self.address).write_text("not a socket")
        with self.assertRaises(PermissionError):
            restarted.start()


@unittest.skipIf(os.name == "nt", "loopback TCP fallback is the POSIX path")
class TcpTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.address = str(Path(self.temporary.name) / "tradingd" / "tcp-port")
        self.authkey = b"k" * 64
        self.handler = EchoHandler()
        self.server = TransportServer(self.address, "AF_INET", self.authkey, self.handler, environment="local")
        self.server.start()
        self.addCleanup(self.server.close)

    def client(self) -> TradingClient:
        client = TradingClient(self.address, "AF_INET", self.authkey, environment="local",
                               client_name="host-live", runtime_id="sha256:" + "2" * 64)
        self.addCleanup(client.close)
        return client

    def test_loopback_request_publishes_a_private_port(self) -> None:
        path = Path(self.address)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        port = int(path.read_text(encoding="ascii").strip())
        bound = self.server._listener.address
        self.assertEqual(bound, ("127.0.0.1", port))
        self.assertEqual(self.client().request("service.status")["name"], "service.status")

    def test_a_restarted_server_is_reached_at_its_new_port(self) -> None:
        client = self.client()
        self.assertEqual(client.request("service.status")["name"], "service.status")
        self.server.close()
        deadline = time.monotonic() + 2
        while self.server._connections and time.monotonic() < deadline:
            time.sleep(0.05)
        self.server = TransportServer(self.address, "AF_INET", self.authkey, self.handler, environment="local")
        self.server.start()
        self.addCleanup(self.server.close)
        self.assertEqual(client.request("settings.get")["name"], "settings.get")

    def test_close_removes_the_port_file(self) -> None:
        self.server.close()
        self.assertFalse(Path(self.address).exists())

    def test_a_symlink_port_file_is_refused(self) -> None:
        self.server.close()
        path = Path(self.address)
        path.unlink(missing_ok=True)
        path.symlink_to(path.with_name("elsewhere"))
        restarted = TransportServer(self.address, "AF_INET", self.authkey, self.handler, environment="local")
        with self.assertRaises(PermissionError):
            restarted.start()

    def test_a_missing_or_malformed_port_file_sends_nothing(self) -> None:
        missing = TradingClient(str(Path(self.temporary.name) / "absent"), "AF_INET", self.authkey,
                                environment="local", client_name="host-live", runtime_id="sha256:" + "2" * 64)
        self.addCleanup(missing.close)
        with self.assertRaises(ProtocolError) as absent:
            missing.request("service.status")
        self.assertEqual(absent.exception.parameters, {"delivery": "not_sent"})
        Path(self.address).write_text("not-a-port", encoding="ascii")
        with self.assertRaises(ProtocolError) as malformed:
            self.client().request("service.status")
        self.assertEqual(malformed.exception.parameters, {"delivery": "not_sent"})


if __name__ == "__main__":
    unittest.main()
