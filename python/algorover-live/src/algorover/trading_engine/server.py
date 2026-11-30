"""The account engine process (docs/architecture/design/04 section 2, 05 section 4).

One process per trading account. It holds the account's instance lock for its whole
life, is the only writer of the account journal, serves the trading protocol on its own
endpoint (the supervisor forwards to it), and runs the Nautilus node on the main thread
(decision D11).

Exit codes: 0 drained or stopped; 3 another engine holds the account; 75 restart
requested (archive and rebind); 1 unexpected failure.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import shutil
import threading
from typing import Any, Callable

from algorover_core.trading import protocol
from algorover_core.trading.accounts import account_directory, read_account_identity, upgrade_hold_path
from algorover_core.trading.endpoints import (
    engine_address, ensure_auth_token, ensure_private_directory, transport_family,
)
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.transport import Session, TransportServer

from algorover.trading_engine.app.engine import Engine, EngineConfig
from algorover.trading_engine.store.journal import Journal, JournalUnavailable, stored_identity
from algorover.trading_engine.venue_specific import engine_venue, engine_venue_of
from algorover_core.trading.locks import FileLock, account_lock_path
from algorover.trading_engine.store import instances as instances_store

LOGGER = logging.getLogger("algorover.trading_engine.server")
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_ACCOUNT_BUSY = 3
EXIT_RESTART = 75
MAX_INSTANCES_PER_ACCOUNT = 1


def archive_if_rebinding(state_root: Path, key: str) -> bool:
    """Archive the journal when a rebind was requested (04 section 2.5); True if archived."""
    directory = account_directory(state_root, key)
    path = directory / "journal.sqlite3"
    if not path.exists():
        return False
    # Check the whole account identity read-only before migrating or moving; for an unknown old journal the
    # owning venue cannot be guessed.
    values = stored_identity(path)
    if values is None:
        return False
    if "rebind_requested" not in values:
        return False
    try:
        identity = read_account_identity(state_root, key)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise JournalUnavailable("cannot verify account identity before rebinding") from error
    expected = {"environment": identity.environment, "account_ref": identity.account_ref,
                "venue": identity.venue.upper(), "mode": identity.mode, "trading_account_key": key}
    if any(values.get(name) != value for name, value in expected.items()):
        raise JournalUnavailable("journal account identity is missing or mismatched; rebinding blocked")
    # A venue without a trusted recovery baseline refuses: archiving must not hide unknown orders.
    engine_venue_of(identity.venue, identity.mode).check_journal_rebinding()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = state_root / "tradingd" / "archive" / f"{stamp}-{key}"
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    for item in directory.glob("journal*.sqlite3*"):
        shutil.move(str(item), str(target / item.name))
    LOGGER.warning("journal archived for rebinding", extra={"event": "trading.engine.rebound", "params": {"archive": str(target)}})
    return True


class EngineHandler:
    """Serves one account's engine on its protocol endpoint."""

    def __init__(self, process: "EngineProcess") -> None:
        self.process = process
        self._changed = threading.Condition()
        process.engine.journal.add_listener(self._on_events)

    def _on_events(self, _events: list[dict[str, Any]]) -> None:
        with self._changed:
            self._changed.notify_all()

    def welcome(self, session: Session) -> dict[str, Any]:
        engine = self.process.engine
        return protocol.welcome(environment=engine.config.environment, runtime_id=engine.config.runtime_id,
                                read_only=session.read_only,
                                capabilities={"max_instances_per_account": MAX_INSTANCES_PER_ACCOUNT},
                                service={"state": engine.phase, "trading_account_key": engine.config.trading_account_key})

    def handle_request(self, session: Session, message: dict[str, Any]) -> dict[str, Any]:
        engine = self.process.engine
        name = message["name"]
        if name == "service.drain":
            self.process.drain_async()
            return {"draining": True}
        if name == "power.resumed":
            engine.power_resumed()
            return {"resync": True}
        if name not in protocol.ACCOUNT_SCOPED:
            raise ProtocolError("unknown_request", name)
        if message["trading_account_key"] != engine.config.trading_account_key:
            raise ProtocolError("arguments_invalid", "this engine serves another trading account")
        if self.process.draining.is_set() and name in protocol.COMMANDS:
            raise ProtocolError("engine_unavailable", "the engine is draining")
        return engine.handle_request(name, message["arguments"], message["idempotency_key"])

    def handle_subscribe(self, session: Session, message: dict[str, Any],
                         send: Callable[[dict[str, Any]], None]) -> None:
        engine = self.process.engine
        key = engine.config.trading_account_key
        journal = engine.journal
        since = int(message["accounts"].get(key, 0))
        oldest = journal.oldest_event_seq()
        last = journal.last_event_seq()
        if since and oldest and since < oldest - 1:
            send(protocol.resync(key, "events_pruned", last))
            since = last
        elif since > last:
            # A cursor past the journal's end belongs to a journal that was replaced
            # (archive and rebind to another exchange account): start over from its end.
            send(protocol.resync(key, "journal_replaced", last))
            since = last
        while not session.closed.is_set() and not self.process.stopped.is_set():
            events = journal.events_since(since, 500)
            for item in events:
                since = item["seq"]
                if item["type"] not in protocol.EVENT_TYPES:
                    LOGGER.error("unknown event type %s not streamed", item["type"])
                    continue
                send(protocol.event(key, item["seq"], item["type"], item["ts"], item["payload"]))
            if not events:
                with self._changed:
                    self._changed.wait(1.0)


def _close_engine_resources(identity: Any, engine: Any, server: Any, stopped: threading.Event, journal: Journal) -> None:
    """Close the listening resources; when the recovery thread has not safely detached from the journal, keep the journal open and propagate the exception."""
    try:
        if engine_venue_of(identity.venue, identity.mode).closes_engine_with_resources:
            engine.close()
    finally:
        stopped.set()
        server.close()
    journal.close()


class EngineProcess:
    def __init__(self, *, state_root: Path, key: str, runtime_id: str,
                 blueprint_factory: Callable[[Engine], Callable[..., Any]] | None = None,
                 preparer: Any = None, node_timeouts: dict[str, float] | None = None,
                 first_node_delay: float = 0.0) -> None:
        self.state_root = state_root
        self._first_node_delay = first_node_delay
        self.identity = read_account_identity(state_root, key)
        self.key = key
        self.runtime_id = runtime_id
        self.directory = account_directory(state_root, key)
        self.lock = FileLock(account_lock_path(self.directory))
        self._blueprint_factory = blueprint_factory
        self._preparer = preparer
        self._node_timeouts = node_timeouts
        self.draining = threading.Event()
        self.stopped = threading.Event()
        self.exit_code = EXIT_OK
        self.engine: Engine | None = None
        self.runner: Any = None
        self.server: TransportServer | None = None

    def run(self) -> int:
        if not self.lock.acquire():
            return EXIT_ACCOUNT_BUSY
        try:
            return self._run()
        finally:
            self.lock.release()

    def _run(self) -> int:
        from algorover.trading_engine.prepare import EnginePreparer
        from algorover.trading_engine.node.runner import NodeRunner

        archive_if_rebinding(self.state_root, self.key)
        identity = self.identity
        journal = Journal(self.directory / "journal.sqlite3")
        preparer = self._preparer or EnginePreparer(venue=identity.venue, mode=identity.mode)
        self.runner = NodeRunner(lambda instances, extra: blueprint(instances, extra), timeouts=self._node_timeouts,
                                 init_logging=lambda: init_nautilus_logging(self.directory / "logs"),
                                 log_directory=self.directory / "logs")
        self.engine = Engine(
            EngineConfig(identity.environment, self.key, identity.account_ref, identity.venue.upper(), identity.mode,
                         self.runtime_id, MAX_INSTANCES_PER_ACCOUNT, self._first_node_delay),
            journal, preparer, self._new_node_session)
        blueprint = (self._blueprint_factory or default_blueprint_factory)(self.engine)
        self.engine.restart_requested = self.restart_async
        hold = upgrade_hold_path(self.state_root)
        self.engine.held = hold.exists
        self.runner.on_signal(self.drain_async)
        self.engine.start()
        address = engine_address(identity.environment, self.key, self.state_root)
        if transport_family() == "AF_UNIX":
            ensure_private_directory(Path(address).parent)
        self.server = TransportServer(address, transport_family(), ensure_auth_token(self.state_root),
                                      EngineHandler(self), environment=identity.environment)
        self.server.start()
        LOGGER.info("trading engine started", extra={"event": "trading.engine.started",
                                                      "params": {"venue": identity.venue, "mode": identity.mode}})
        try:
            self.runner.run_forever()
        finally:
            _close_engine_resources(identity, self.engine, self.server, self.stopped, journal)
        return self.exit_code

    def _new_node_session(self, engine: Engine) -> Any:
        """A node session; a Runtime that cannot load Nautilus cannot trade, so the process
        exits as failed and the supervisor reports it (crash loop) instead of retrying here."""
        try:
            return self.runner.new_session(engine)
        except ImportError:
            LOGGER.exception("the trading runtime cannot load Nautilus",
                             extra={"event": "trading.engine.nautilus_unavailable"})
            self.exit_code = EXIT_FAILED
            self.drain_async()
            raise

    def drain_async(self) -> None:
        """Drain on a helper thread: the node loop (main thread) must keep running meanwhile."""
        engine = self.engine
        if not engine_venue(engine.config).begin_drain(engine, self.draining):
            return
        threading.Thread(target=self._drain, name="algorover-engine-drain", daemon=True).start()

    def restart_async(self) -> None:
        self.exit_code = EXIT_RESTART
        self.drain_async()

    def _drain(self) -> None:
        try:
            self.engine.close(drain=True)
        except Exception:  # noqa: BLE001 - the process exits either way
            LOGGER.exception("engine drain failed")
            self.exit_code = EXIT_FAILED
        finally:
            self.runner.shutdown()


def default_blueprint_factory(engine: Engine) -> Callable[[list[dict[str, Any]], tuple[str, ...]], Any]:
    """Real adapters from the instance records (``venues.node_blueprint.build_blueprint``)."""
    from algorover.venues.node_blueprint import build_blueprint, instrument_leverage
    from algorover.venues.account_environment import load_venue_environment

    config = engine.config

    def factory(instances: list[dict[str, Any]], extra: tuple[str, ...]) -> Any:
        load_venue_environment(config.venue, config.mode)
        records = [row["spec"]["record"] for row in instances]
        checked_instances = instances
        if not records:
            latest = instances_store.latest_spec(engine.journal)
            if latest is None:
                raise ProtocolError("configuration_invalid", "no instance has configured this trading account yet")
            venue_record = latest["spec"]["record"]["venues"][0]
        else:
            venue_record = records[0]["venues"][0]
        # Each market keeps its own instance's leverage (instruments of several instances share a node).
        markets = [{**market, "leverage": instrument_leverage(record["venues"][0], str(market["instrument_id"]))}
                   for record in records for market in record.get("markets", [])]
        options: dict[str, Any] = {}
        venue = engine_venue(config)
        if venue.verifies_instance_accounts:
            # The first node's reconciliation has no admitted instance yet; check every instance waiting to
            # run, not only the most recent one.
            pending = instances_store.wanted_specs(engine.journal)
            specs = [row["spec"] for row in checked_instances] + [row["spec"] for row in pending]
            if not specs and not records:
                specs = [latest["spec"]]
            options.update(venue.blueprint_options(specs))
            if venue.builds_first_node_from_pending_instances and not records:
                # The first node has no declared strategy yet, but must still be assembled with the
                # instruments and leverage of the confirmed instances.
                records = [spec["record"] for spec in specs]
                venue_record = records[0]["venues"][0]
                markets = [{**market, "leverage": instrument_leverage(record["venues"][0], str(market["instrument_id"]))}
                           for record in records for market in record.get("markets", [])]
        return build_blueprint(venue=config.venue, mode=config.mode, venue_record=venue_record, markets=markets,
                               extra_instruments=tuple(extra), **options)

    return factory


def init_process_logging(directory: Path) -> None:
    """Python logging of the engine process, at start."""
    from algorover.platform.logging import configure_logging

    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    configure_logging(directory=directory)


def init_nautilus_logging(directory: Path) -> Any:
    """The single Nautilus logging guard of this process (D11), when the first node is built (D51)."""
    from nautilus_trader.common.component import init_logging, log_level_from_str
    from nautilus_trader.core.uuid import UUID4
    from nautilus_trader.model.identifiers import TraderId

    return init_logging(
        trader_id=TraderId("TRADER-001"), machine_id="algorover", instance_id=UUID4(),
        level_stdout=log_level_from_str("WARNING"), level_file=log_level_from_str("INFO"),
        directory=str(directory), file_name="nautilus", max_file_size=20 * 1024 * 1024, max_backup_count=5,
    )


def bind_account(account_ref: str) -> None:
    """Make account-scoped paths (strategies, credentials) resolve to this account."""
    from algorover.platform.paths import ACCOUNT_KEY_ENV, bind_account_key

    os.environ[ACCOUNT_KEY_ENV] = account_ref
    bind_account_key(account_ref)
