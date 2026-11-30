"""Find the module a venue keeps one kind of code in.

Each venue has its own package under ``algorover.venues`` (``venues/okx/``, ``venues/binance/``, ...)
with the same module names for the same job: ``account`` (account reads), ``credentials`` (the
credential check's venue steps), ``instruments`` (public instrument listing), ``profile`` (environments,
credential fields, client order id rules), ``position_mode`` and ``node_config`` (node blueprint
options). The modules that used to branch on the venue name ask here instead; a new venue adds its
package and nothing else.
"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import ModuleType

_PACKAGE = "algorover.venues"


def venue_module(venue: str, kind: str) -> ModuleType | None:
    """``algorover.venues.<venue>.<kind>``, or None when the venue has no such module."""
    name = f"{_PACKAGE}.{str(venue).lower()}.{kind}"
    try:
        return import_module(name)
    except ModuleNotFoundError as error:
        # Only the venue package or module itself may be missing; a missing dependency of an existing
        # module is a real failure.
        if error.name and (name == error.name or name.startswith(error.name + ".")) and error.name.startswith(_PACKAGE + "."):
            return None
        raise


def venue_hook(venue: str, kind: str, name: str) -> object | None:
    """Attribute ``name`` of the venue's ``kind`` module, or None when the venue does not define it."""
    module = venue_module(venue, kind)
    return getattr(module, name, None) if module is not None else None


def venues_with(kind: str) -> tuple[str, ...]:
    """The venues (upper case, sorted) whose package has a ``kind`` module."""
    return tuple(sorted(path.parent.name.upper() for path in Path(__file__).parent.glob(f"*/{kind}.py")))
