"""Post-install probe: the installed Runtime can load every declared product in-process
and run the native engine."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from algorover_core.contracts.runtime_manifest import RuntimeManifestEnvelope
from algorover_core.defaults import UNSET_MARKETPLACE_ORIGIN
from algorover_runtime_host.products import configure_process, load_products


@dataclass(frozen=True)
class RuntimeProbe:
    probe_state_root: Path

    def __call__(self, runtime_root: Path, manifest: RuntimeManifestEnvelope) -> None:
        self.probe_state_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        roots = {}
        for profile in manifest.payload.profiles:
            roots[profile] = self.probe_state_root / profile.value
            roots[profile].mkdir(mode=0o700, exist_ok=True)
        # Same loading path as the Host, without network or background inspection.
        configure_process(state_roots=roots, environment="production", marketplace_origin=UNSET_MARKETPLACE_ORIGIN,
                          auto_system_proxy=False)
        load_products(manifest.payload.profiles, state_roots=roots, runtime_root=runtime_root,
                      runtime_id=manifest.runtime_id, prewarm=False,
                      capabilities={name: item.available for name, item in manifest.payload.capabilities.items()})
        _run_native_backtest_probe()


def _run_native_backtest_probe() -> None:
    """Run two synthetic bars through the installed native engine without network or state."""

    from nautilus_trader.backtest.engine import BacktestEngine
    from nautilus_trader.config import BacktestEngineConfig, LoggingConfig
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money, Price, Quantity
    from nautilus_trader.test_kit.providers import TestInstrumentProvider
    from nautilus_trader.trading.strategy import Strategy

    venue = Venue("SIM")
    instrument = TestInstrumentProvider.default_fx_ccy("USD/JPY", venue)
    engine = BacktestEngine(
        config=BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True))
    )
    try:
        engine.add_venue(
            venue=venue,
            oms_type=OmsType.HEDGING,
            account_type=AccountType.MARGIN,
            base_currency=USD,
            starting_balances=[Money(1_000_000, USD)],
        )
        engine.add_instrument(instrument)
        bar_type = BarType.from_str(f"{instrument.id}-1-MINUTE-BID-EXTERNAL")
        engine.add_data(
            [
                Bar(
                    bar_type,
                    Price.from_str("100.000"),
                    Price.from_str("100.100"),
                    Price.from_str("99.900"),
                    Price.from_str("100.000"),
                    Quantity.from_int(1),
                    timestamp,
                    timestamp,
                )
                for timestamp in (60_000_000_000, 120_000_000_000)
            ]
        )
        engine.add_strategy(Strategy())
        engine.run()
        if engine.iteration != 2:
            raise RuntimeError("native Runtime backtest probe did not process both bars")
    finally:
        engine.dispose()
