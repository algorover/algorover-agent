"""What a new revision changes against the previous one: parameters, files, markets, and the summary text. Works on package directories; keeps no state."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping
from algorover.custom_strategies.package import file_digests, read_json_object, write_json_atomic


MAX_CHANGE_SUMMARY = 500


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                                     default=str).encode("utf-8")).hexdigest()


def _json_problems(directory: Path) -> list[dict[str, Any]]:
    problems = []
    for relative in ["marketplace.json", *sorted(path.relative_to(directory).as_posix()
                                                 for path in (directory / "configs").glob("*.json"))]:
        path = directory / relative
        if not path.is_file():
            continue
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            problems.append({"kind": "json_invalid", "file": relative, "line": None, "message": "the file is not UTF-8"})
            continue
        except json.JSONDecodeError as error:
            problems.append({"kind": "json_invalid", "file": relative, "line": error.lineno, "message": error.msg})
            continue
        if not isinstance(value, dict):
            problems.append({"kind": "json_invalid", "file": relative, "line": 1, "message": "the file must contain a JSON object"})
    return problems


def _preset_strategy(directory: Path, preset: str) -> dict[str, Any] | None:
    try:
        value = read_json_object(directory / "configs" / f"{preset}.json")
    except (OSError, ValueError):
        return None
    strategy = value.get("strategy", value)
    return dict(strategy) if isinstance(strategy, dict) else None


def _apply_parameters(directory: Path, preset: str, parameters: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Set strategy parameters in ``configs/<preset>.json``; only parameters the preset already
    has can be set this way (new ones come with code changes, written into the file)."""
    path = directory / "configs" / f"{preset}.json"
    if not path.is_file():
        return [{"kind": "preset_invalid", "preset": preset, "message": f"configs/{preset}.json does not exist"}]
    value = read_json_object(path)
    strategy = value.get("strategy")
    if not isinstance(strategy, dict):
        return [{"kind": "preset_invalid", "preset": preset, "message": "the preset has no strategy section"}]
    problems = []
    for name, item in parameters.items():
        if name not in strategy:
            problems.append({"kind": "parameter_unknown", "path": f"strategy.{name}",
                             "message": f"configs/{preset}.json has no strategy parameter {name!r}"})
            continue
        strategy[name] = item
    if not problems:
        write_json_atomic(path, value)
    return problems


def preset_markets_signature(directory: Path) -> str:
    """What the presets trade: each preset's markets per venue option (instrument, bar, venue)."""
    from algorover_backtest_core.preset_schema import preset_venue_options, resolve_preset

    markets: dict[str, Any] = {}
    for path in sorted((directory / "configs").glob("*.json")):
        try:
            preset = read_json_object(path)
            for venue in preset_venue_options(preset) or [None]:
                resolved = resolve_preset(preset, venue).get("backtest", {}).get("markets") or []
                markets[f"{path.stem}/{venue}"] = sorted(
                    [str(item.get(key, "")) for key in ("instrument_id", "bar_type", "venue")]
                    for item in resolved if isinstance(item, dict))
        except (OSError, ValueError, TypeError, AttributeError):
            markets[path.stem] = None
    return _digest(markets)


def _project_markets(manifest: dict[str, Any], directory: Path) -> None:
    """``markets`` describes what the default preset trades, the rule the publisher writes it
    by; a copy that trades another market must not keep describing the source's."""
    from algorover_backtest_core.preset_schema import market_projection

    try:
        manifest["markets"] = market_projection(read_json_object(directory / "configs" / "default.json"))
    except (OSError, ValueError):
        manifest.pop("markets", None)


def _market_requirements_notices(manifest: dict[str, Any], markets_changed: bool) -> list[dict[str, Any]]:
    """Logical market requirements describe the source's market. Once the user changes what
    the presets trade they no longer apply and would override it, so they are dropped."""
    if not markets_changed or not isinstance(manifest.get("market_requirements"), dict):
        return []
    manifest.pop("market_requirements")
    return [{"kind": "market_requirements_removed",
             "message": "the presets now trade other markets than the source strategy; its market requirements were removed"}]


def _parameter_changes(before: Mapping[str, Any] | None, after: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if before is None or after is None:
        return []
    changes = []
    for name in sorted(set(before) | set(after)):
        if before.get(name, None) != after.get(name, None) or (name in before) != (name in after):
            changes.append({"name": name, "from": before.get(name), "to": after.get(name)})
    return changes[:50]


def _changed_files(before: Mapping[str, str], current: Path) -> list[str]:
    after = file_digests(current)
    return sorted(name for name in set(before) | set(after)
                  if before.get(name) != after.get(name) and name != "marketplace.json")[:50]


def _summary_text(changes: Mapping[str, Any], current: int) -> str:
    """An English summary when the caller gave none (the Dashboard renders ``changes``)."""
    parts = [f"{item['name']} {json.dumps(item['from'], ensure_ascii=False)}→{json.dumps(item['to'], ensure_ascii=False)}"
             for item in changes["parameters"][:5]]
    code = [name for name in changes["files"] if name.endswith(".py")]
    if code:
        parts.append("code: " + ", ".join(code[:5]))
    if not parts:
        return "Initial copy of the source strategy" if not current else "Configuration changes"
    return "; ".join(parts)[:MAX_CHANGE_SUMMARY]
