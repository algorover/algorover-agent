"""Per-venue behaviour of the account engine, one package per venue.

``app``, ``node`` and ``server`` never name a venue: they ask here for the hook object of the account's
venue (``base.py`` lists the hooks and what the engine does without one). A venue that needs something
special adds ``<venue>/engine.py``, ``<venue>/node.py`` or ``<venue>/gateway.py``; the module names its
hook class as ``VENUE`` (every mode) and may name another per mode in ``VENUE_BY_MODE``. Nothing is
registered here.

A venue's module is imported on first use and only for the kind asked: a standby engine loads none, the
engine process does not load a venue's node module, and the modules may import the engine modules they
extend.
"""

from __future__ import annotations

from functools import lru_cache
from importlib import import_module
import re
from typing import Any

from algorover.trading_engine.venue_specific.base import EngineVenue, GatewayVenue, NodeVenue

_PACKAGE = "algorover.trading_engine.venue_specific"
_DEFAULTS = {"engine": EngineVenue, "node": NodeVenue, "gateway": GatewayVenue}
_VENUE_NAME = re.compile(r"[A-Z][A-Z0-9_]*")


def _module(venue: str, kind: str) -> Any:
    """``venue_specific.<venue>.<kind>``, or None when the venue has no such module."""
    name = f"{_PACKAGE}.{venue.lower()}.{kind}"
    try:
        return import_module(name)
    except ModuleNotFoundError as error:
        # Only the venue's package or module itself may be missing; a missing dependency of an existing
        # module is a real failure.
        if error.name and (name == error.name or name.startswith(error.name + ".")) and error.name.startswith(_PACKAGE + "."):
            return None
        raise


@lru_cache(maxsize=None)
def _resolve(kind: str, venue: str, mode: str | None) -> Any:
    module = _module(venue, kind) if _VENUE_NAME.fullmatch(venue) else None
    hooks = getattr(module, "VENUE_BY_MODE", {}).get(mode) or getattr(module, "VENUE", None)
    return (hooks or _DEFAULTS[kind])()


def _key(config: Any) -> tuple[str, str | None]:
    return str(getattr(config, "venue", "") or "").upper(), getattr(config, "mode", None)


def engine_venue(config: Any) -> EngineVenue:
    """The engine hooks of the account ``config`` (an ``EngineConfig``) describes."""
    return _resolve("engine", *_key(config))


def engine_venue_of(venue: str, mode: str | None = None) -> EngineVenue:
    """The engine hooks of ``venue``; without ``mode`` only what holds in every mode of the venue."""
    return _resolve("engine", str(venue or "").upper(), mode)


def node_venue(venue: str, mode: str | None) -> NodeVenue:
    """The node session hooks of ``venue`` in ``mode``."""
    return _resolve("node", str(venue or "").upper(), mode)


def gateway_venue(config: Any) -> GatewayVenue:
    """The intent gateway hooks of the account ``config`` describes."""
    return _resolve("gateway", *_key(config))
