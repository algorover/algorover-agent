"""The venue adapters the installed NautilusTrader wheel provides: their client configs and factories."""

from __future__ import annotations

from dataclasses import dataclass
import importlib
import importlib.util
import inspect
import logging
import pkgutil
from typing import Any

from algorover.platform.import_paths import enable_windows_extended_import_paths

enable_windows_extended_import_paths()

from nautilus_trader.live.config import LiveDataClientConfig
from nautilus_trader.live.config import LiveExecClientConfig
from nautilus_trader.live.factories import LiveDataClientFactory
from nautilus_trader.live.factories import LiveExecClientFactory
from algorover_backtest_core.discovery import instantiate_config as _core_instantiate_config


LOGGER = logging.getLogger("algorover.discovery")


@dataclass(frozen=True)
class AdapterDescriptor:
    name: str
    data_config_path: str
    data_factory_path: str
    exec_config_path: str | None
    exec_factory_path: str | None


def _class_path(cls: type[Any]) -> str:
    return f"{cls.__module__}:{cls.__qualname__}"


def _single_subclass(module: Any, base: type[Any], label: str, required: bool = True):
    candidates = [
        cls
        for _, cls in inspect.getmembers(module, inspect.isclass)
        if issubclass(cls, base) and cls is not base and cls.__module__.startswith(module.__name__)
    ]
    if not candidates and not required:
        return None
    if len(candidates) != 1:
        raise ValueError(
            f"Adapter {module.__name__!r} exposes {len(candidates)} {label} classes; "
            "supply explicit native class paths",
        )
    return candidates[0]


def resolve_adapter(name: str) -> AdapterDescriptor:
    """Discover native client configs and factories from an installed Nautilus adapter."""
    normalized = name.lower().replace("-", "_")
    config_module = importlib.import_module(f"nautilus_trader.adapters.{normalized}.config")
    factory_module = importlib.import_module(f"nautilus_trader.adapters.{normalized}.factories")

    data_config = _single_subclass(config_module, LiveDataClientConfig, "data config")
    data_factory = _single_subclass(factory_module, LiveDataClientFactory, "data factory")
    exec_config = _single_subclass(config_module, LiveExecClientConfig, "execution config", required=False)
    exec_factory = _single_subclass(factory_module, LiveExecClientFactory, "execution factory", required=False)

    return AdapterDescriptor(
        name=name.upper(),
        data_config_path=_class_path(data_config),
        data_factory_path=_class_path(data_factory),
        exec_config_path=_class_path(exec_config) if exec_config else None,
        exec_factory_path=_class_path(exec_factory) if exec_factory else None,
    )


def discover_execution_adapters() -> list[AdapterDescriptor]:
    """Return executable adapters provided by the installed NautilusTrader wheel."""
    adapters_package = importlib.import_module("nautilus_trader.adapters")
    discovered: list[AdapterDescriptor] = []
    for module in sorted(pkgutil.iter_modules(adapters_package.__path__), key=lambda item: item.name):
        # The wheel ships more adapters than the product supports: one without a package under
        # ``algorover.venues`` is not offered anywhere.
        if module.name.startswith("_") or importlib.util.find_spec(f"algorover.venues.{module.name}") is None:
            continue
        try:
            adapter = resolve_adapter(module.name)
        except (ImportError, ModuleNotFoundError, ValueError, TypeError, AttributeError) as exc:
            LOGGER.debug(
                "native adapter skipped",
                extra={"event": "adapter.discovery.skipped", "params": {"adapter": module.name, "error": type(exc).__name__}},
            )
            continue
        if adapter.exec_config_path is not None and adapter.exec_factory_path is not None:
            discovered.append(adapter)
    return discovered


def instantiate_config(path: str, values: dict[str, Any]) -> Any:
    return _core_instantiate_config(path, values)
