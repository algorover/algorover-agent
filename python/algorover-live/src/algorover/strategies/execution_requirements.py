"""Order operations an installed strategy package actually calls.

A missing ``required_order_types`` field is not evidence that the strategy submits
nothing. This reads call sites in the package source and does not import the
strategy, so it does not load Nautilus. A comparison such as
``order.order_type == OrderType.STOP_MARKET`` is not a submit. Names are the
same set as ``ORDER_TYPE_NAMES``.

``time_in_forces`` records a ``TimeInForce`` name passed as a keyword (or in
the native positional slot for limit orders) on an
order-factory call. Recording ``GTC`` or ``IOC`` does not close a venue. Only a
name a venue lists in ``UNSUPPORTED_TIME_IN_FORCES`` does, and that table currently
names Hyperliquid ``GTD``. A comparison such as
``order.time_in_force == TimeInForce.GTD`` is not a submit.

``order_combinations`` records what one order-factory call provably asks for:
``LIMIT:GTC:REDUCE_ONLY``, ``REDUCE_ONLY`` (any order with ``reduce_only=True``) and
``MARKET:BUY`` (a market order whose side is ``OrderSide.BUY``). A side or flag held in a
variable, or passed through ``*args`` / ``**kwargs``, is not evidence.
"""

from __future__ import annotations

import ast
from pathlib import Path

from algorover.venues.capabilities import ORDER_TYPE_NAMES, TIME_IN_FORCE_NAMES


# ``order_factory`` methods whose name is the order type. ``bracket`` is separate:
# Nautilus defaults are entry MARKET, take-profit LIMIT, stop STOP_MARKET.
_FACTORY_METHODS = {
    "market": "MARKET",
    "limit": "LIMIT",
    "stop_market": "STOP_MARKET",
    "stop_limit": "STOP_LIMIT",
    "market_to_limit": "MARKET_TO_LIMIT",
    "market_if_touched": "MARKET_IF_TOUCHED",
    "limit_if_touched": "LIMIT_IF_TOUCHED",
    "trailing_stop_market": "TRAILING_STOP_MARKET",
    "trailing_stop_limit": "TRAILING_STOP_LIMIT",
}
_BRACKET_DEFAULTS = {
    "entry_order_type": "MARKET",
    "tp_order_type": "LIMIT",
    "sl_order_type": "STOP_MARKET",
}
_OPERATIONS = {"submit_order_list": "order_list", "modify_order": "modify"}
# Positional slots of Nautilus ``OrderFactory.market`` / ``limit`` that an order combination reads.
# Other factory methods are read from keywords only.
_POSITIONAL_SLOTS = {
    "market": ((1, "order_side"), (4, "reduce_only")),
    "limit": ((1, "order_side"), (4, "time_in_force"), (7, "reduce_only")),
}
_SKIP_PARTS = {"tests", "__pycache__", "configs"}


def execution_requirements(source: str) -> dict[str, list[str]]:
    """Order types, operations, and recorded time-in-force values in one Python source."""
    order_types: set[str] = set()
    operations: set[str] = set()
    time_in_forces: set[str] = set()
    order_combinations: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        name = node.func.attr
        operation = _OPERATIONS.get(name)
        if operation is not None:
            operations.add(operation)
            continue
        if not _is_order_factory(node.func.value):
            continue
        time_in_forces.update(_call_time_in_forces(node))
        # Record only combinations provable within one order construction; positional and keyword
        # arguments use the same binding.
        arguments = _bound_arguments(node, _POSITIONAL_SLOTS.get(name, ()))
        if arguments is not None:
            reduce = arguments.get("reduce_only")
            reduces = isinstance(reduce, ast.Constant) and reduce.value is True
            if reduces:
                order_combinations.add("REDUCE_ONLY")
            if name == "market" and _order_side_name(arguments.get("order_side")) == "BUY":
                order_combinations.add("MARKET:BUY")
            if name == "limit":
                tif = arguments.get("time_in_force")
                named = _time_in_force_name(tif) if tif is not None else None
                if named is not None:
                    time_in_forces.add(named)
                if reduces and (tif is None or named == "GTC"):
                    order_combinations.add("LIMIT:GTC:REDUCE_ONLY")
        if name == "bracket":
            order_types.update(_bracket_types(node))
        elif name in _FACTORY_METHODS:
            order_types.add(_FACTORY_METHODS[name])
    return {
        "order_types": sorted(order_types),
        "operations": sorted(operations),
        "time_in_forces": sorted(time_in_forces),
        **({"order_combinations": sorted(order_combinations)} if order_combinations else {}),
    }


def package_execution_requirements(root: Path) -> dict[str, list[str]] | None:
    """Requirements of every Python file under ``root``, excluding tests and configs.

    ``None`` when the directory has no readable Python. An empty result means the
    source was read and does not call these operations.
    """
    if not root.is_dir():
        return None
    files = [
        path for path in sorted(root.rglob("*.py"))
        if not any(part in _SKIP_PARTS for part in path.relative_to(root).parts)
        and not path.name.startswith("test_")
    ]
    if not files:
        return None
    order_types: set[str] = set()
    operations: set[str] = set()
    time_in_forces: set[str] = set()
    order_combinations: set[str] = set()
    parsed = False
    for path in files:
        try:
            found = execution_requirements(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, SyntaxError):
            continue
        parsed = True
        order_types.update(found["order_types"])
        operations.update(found["operations"])
        time_in_forces.update(found["time_in_forces"])
        order_combinations.update(found.get("order_combinations", []))
    if not parsed:
        return None
    return {
        "order_types": sorted(order_types),
        "operations": sorted(operations),
        "time_in_forces": sorted(time_in_forces),
        **({"order_combinations": sorted(order_combinations)} if order_combinations else {}),
    }


def _bound_arguments(call: ast.Call, slots: tuple[tuple[int, str], ...]) -> dict[str, ast.expr] | None:
    """Bind positional arguments by the native signature; return None when they cannot be located
    statically, since the default GTC or side must not be assumed."""
    # *args shifts positions, and **kwargs may supply the time in force, side or reduce_only; no
    # combination is inferred from dynamic unpacking.
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(
        keyword.arg is None for keyword in call.keywords
    ):
        return None
    arguments = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg is not None}
    for index, name in slots:
        if len(call.args) > index:
            if name in arguments:
                return None  # a duplicated argument is invalid in itself and gives no evidence for the capability check
            arguments[name] = call.args[index]
    return arguments


def _is_order_factory(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "order_factory"
    return isinstance(node, ast.Attribute) and node.attr == "order_factory"


def _bracket_types(call: ast.Call) -> set[str]:
    chosen = dict(_BRACKET_DEFAULTS)
    for keyword in call.keywords:
        if keyword.arg not in chosen:
            continue
        named = _order_type_name(keyword.value)
        if named is not None:
            chosen[keyword.arg] = named
    return set(chosen.values())


def _call_time_in_forces(call: ast.Call) -> set[str]:
    found: set[str] = set()
    for keyword in call.keywords:
        if keyword.arg != "time_in_force":
            continue
        named = _time_in_force_name(keyword.value)
        if named is not None:
            found.add(named)
    return found


def _time_in_force_name(node: ast.expr) -> str | None:
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "TimeInForce"
        and node.attr in TIME_IN_FORCE_NAMES
    ):
        return node.attr
    return None


def _order_side_name(node: ast.expr | None) -> str | None:
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "OrderSide"
        and node.attr in {"BUY", "SELL"}
    ):
        return node.attr
    return None


def _order_type_name(node: ast.expr) -> str | None:
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "OrderType"
        and node.attr in ORDER_TYPE_NAMES
    ):
        return node.attr
    return None
