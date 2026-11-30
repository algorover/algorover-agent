"""Engine process against the simulated venue, for end-to-end tests.

    python sim_engine.py --key <trading_account_key> --venue-state <path> [--fast] [--real-preparer]

Runs the real ``EngineProcess`` (journal, controller, protocol endpoint, node session,
gateway) with two test seams: the node blueprint uses ``SimExecClient`` and the preparer
builds specs for ``sim_strategies`` without an installed strategy package. ``--fast``
shortens the controller's timing constants so recovery paths finish in seconds.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from support.sim_venue import ACCOUNT_ID, INSTRUMENT_ID, SimExecClientConfig, SimExecClientFactory, SimVenueState  # noqa: E402

BASE_RECORD = {
    "strategy": {"name": "sim_entry", "strategy_path": "support.sim_strategies:EntryStrategy",
                 "config_path": "support.sim_strategies:EntryConfig", "parameters": {}},
    "markets": [{"instrument_id": INSTRUMENT_ID, "venue": "BINANCE"}],
    "venues": [{"adapter": "BINANCE", "base_currency": "USDT", "account_type": "MARGIN", "adapter_options": {}}],
}


class SimPreparer:
    """Spec for ``sim_strategies`` from the arguments; the installed digest lives in a file."""

    def __init__(self, digest_path: Path) -> None:
        self.digest_path = digest_path

    def installed_digest(self, strategy_slug: str, strategy_version: str) -> str | None:
        return self.digest_path.read_text().strip() if self.digest_path.exists() else "sha256:sim"

    def prepare_strategy_modules(self, spec: dict) -> None:
        pass

    def access_slug(self, strategy_slug: str) -> str:
        return strategy_slug

    def prepare(self, arguments: dict) -> dict:
        from algorover_core.trading.protocol import ProtocolError

        parameters = dict(arguments.get("parameters") or {})
        if parameters.get("invalid"):
            raise ProtocolError("configuration_invalid", "invalid parameters")
        record = json.loads(json.dumps(BASE_RECORD))
        record["strategy"]["parameters"] = parameters
        for name in ("strategy_path", "config_path"):
            if arguments.get(name):
                record["strategy"][name] = arguments[name]
        # A strategy on several markets of the venue names them; the default is the one market.
        instruments = sorted({str(value) for value in arguments.get("instruments") or [INSTRUMENT_ID]})
        record["markets"] = [{"instrument_id": value, "venue": "BINANCE"} for value in instruments]
        spec = {
            "strategy_slug": "sim-entry", "strategy_version": "1.0.0", "package_digest": self.installed_digest("", ""),
            "mode": arguments["mode"], "venue": "BINANCE", "strategy_class": "EntryStrategy",
            "instruments": instruments, "resume": arguments.get("resume", "auto"),
            "adopt_external_position": bool(arguments.get("adopt", False)), "record": record,
            "summary": {"strategy": "sim-entry"},
        }
        if arguments.get("multi_market"):
            # The package's resolved multi-market declaration, as EnginePreparer freezes it.
            spec["multi_market"] = dict(arguments["multi_market"])
        return spec


def sim_blueprint_factory(venue_state: Path):
    def make(engine):
        from algorover.venues.node_blueprint import NodeBlueprint

        def factory(instances, extra):
            state = SimVenueState(venue_state)

            async def account_reader(client):
                value = state.read()
                if value["reports"] != "ok":
                    raise ConnectionError("sim venue: account read failed")
                return [{"currency": "USDT", "total": value["balance"], "free": value["balance"], "margin_used": None,
                         "unrealized_pnl": None, "balance_kind": "wallet", "account_scope": "account",
                         "account_id": ACCOUNT_ID}]

            return NodeBlueprint(
                venue="BINANCE", data_clients={}, exec_clients={"BINANCE": SimExecClientConfig(state_path=str(venue_state))},
                data_factories={}, exec_factories={"BINANCE": SimExecClientFactory},
                venue_account_id="key:sim-" + state.read()["account_uid"], account_reader=account_reader,
                instruments=tuple(sorted({INSTRUMENT_ID, *extra, *(
                    value for instance in instances for value in instance["spec"]["instruments"])})),
                client_order_id_prefix=state.read().get("client_order_id_prefix"),
            )

        return factory

    return make


def sim_starting_capital(venue_state: Path) -> None:
    """The exchange account total a segment starts with comes from the simulated venue, not
    from the real exchange's HTTP API (no network or keys in tests)."""
    from algorover.trading_engine import starting_capital

    async def read(venue, mode, config, currency):
        return float(SimVenueState(venue_state).read()["balance"])

    starting_capital.read_starting_capital = read


def fast_timing() -> None:
    from algorover.venues import capabilities as capability_module
    from algorover.trading_engine.app import engine as engine_module
    from datetime import timedelta

    engine_module.RECONCILE_INTERVAL_SECONDS = 1.0
    engine_module.SUBMIT_TIMEOUT = timedelta(seconds=2)
    engine_module.IDLE_NODE_SECONDS = 3.0
    engine_module.NODE_RESTART_BACKOFF = (0.5, 1.0, 1.0)
    engine_module.NODE_STABLE_SECONDS = 5.0
    # A venue position that disagrees right after one of our fills is first taken for the venue's
    # position report lagging the fill; the tests change the venue's position seconds after the entry.
    from algorover.trading_engine.rules import reconcile as reconcile_rules
    reconcile_rules.claim.__kwdefaults__["confirm_seconds"] = 2  # the default is bound when claim is defined
    original = capability_module.capabilities
    engine_module.capabilities = lambda venue: replace(original(venue), visibility_delay_seconds=1)


def real_preparer(identity):
    """The real ``EnginePreparer`` without its three reads of the exchange itself (the credential check,
    the account's position mode and the listing of tradable instruments): the account trades on the
    simulated venue, which nets positions and lists its own instruments."""
    from datetime import datetime, timezone

    from algorover.inspect.__main__ import write_atomic
    from algorover.trading_engine.prepare import EnginePreparer
    from algorover.venues import listing_cache
    from algorover.venues.position_mode import PositionModeReading
    from support.sim_venue import INSTRUMENT_ID, SECOND_INSTRUMENT_ID

    def listing(venue: str, mode: str, path: Path) -> None:
        write_atomic(path, listing_cache.listing_record(venue, mode, [INSTRUMENT_ID, SECOND_INSTRUMENT_ID],
                                                        datetime.now(timezone.utc)))

    return EnginePreparer(venue=identity.venue, mode=identity.mode, listing_refresh=listing,
                          credential_checker=lambda _venue, _mode: None,
                          position_mode_reader=lambda _venue, _mode, _record: PositionModeReading("one_way", "account"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--key", required=True)
    parser.add_argument("--venue-state", required=True)
    parser.add_argument("--fast", action="store_true")
    # The installed strategy package and the account's credentials (end-to-end tests)
    # instead of the built-in simulated strategy spec.
    parser.add_argument("--real-preparer", action="store_true")
    args = parser.parse_args()
    from algorover.platform.paths import state_root
    from algorover_core.trading.accounts import account_directory, read_account_identity
    from algorover.trading_engine.server import EngineProcess, bind_account, init_process_logging

    if args.fast:
        fast_timing()
    sim_starting_capital(Path(args.venue_state))
    root = state_root()
    identity = read_account_identity(root, args.key)
    bind_account(identity.account_ref)
    init_process_logging(account_directory(root, args.key) / "logs")
    process = EngineProcess(
        state_root=root, key=args.key, runtime_id="sha256:" + "0" * 64,
        blueprint_factory=sim_blueprint_factory(Path(args.venue_state)),
        preparer=real_preparer(identity) if args.real_preparer else SimPreparer(root / "sim-installed-digest"),
        node_timeouts={"connection": 3.0, "reconciliation": 5.0, "portfolio": 5.0, "disconnection": 2.0, "post_stop": 0.2,
                       "open_check": 1.0, "check_startup_delay": 1.0},
    )
    return process.run()


if __name__ == "__main__":
    sys.exit(main())
