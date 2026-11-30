"""The fixed addresses of the two delivery environments: the one place Python code reads them from.

The same values are written in three files that cannot import this module, and
``python/algorover-core/tests/test_defaults.py`` pins each of them to this table:

* ``packaging/delivery-config.json`` (the build's input);
* ``apps/algorover-bootstrap/bootstrap.mjs`` and ``plugins/algorover-live/resolver.mjs`` (dependency-free Node);
* ``apps/live-dashboard/vite.config.ts`` (the development proxy).

Standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Environment:
    name: str
    marketplace_origin: str
    submissions_origin: str
    live_dashboard_port: int


PRODUCTION = Environment("production", "https://api.algorover.ai", "https://submit.algorover.ai", 9797)
LOCAL = Environment("local", "http://127.0.0.1:18080", "http://127.0.0.1:8790", 19797)
ENVIRONMENTS = {environment.name: environment for environment in (LOCAL, PRODUCTION)}

# A Host started without a Marketplace origin gets an address that cannot resolve, never a real one.
UNSET_MARKETPLACE_ORIGIN = "https://algorover.invalid"


def environment(name: str | None) -> Environment:
    """The environment called ``name``; anything but ``local`` is production."""
    return LOCAL if name == LOCAL.name else PRODUCTION


def environment_of_origin(marketplace_origin: str) -> str:
    """Which environment a Marketplace origin belongs to: its name, or ``unknown``."""
    for item in ENVIRONMENTS.values():
        if item.marketplace_origin == marketplace_origin:
            return item.name
    return "unknown"
