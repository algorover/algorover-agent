"""What the in-chat card kinds share (ADR 0022): how they reach owners and how they bound what they keep.

A kind projects owner answers into a small, checked record: every text is cut to a limit, every
number is finite, lists are short. A card renders only that record, and the record must stay far
below the presentation store's 64 KiB.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import re
from typing import Callable

from algorover_core.contracts.errors import ContractError, ViewParameterError
from algorover_core.contracts.runtime_manifest import RuntimeProfile

Outcome = dict[str, object]


@dataclass(frozen=True)
class ViewOwners:
    """The application paths a card kind uses; the same ones the Dashboard and the model use.

    ``run`` runs one non-attended operation for the Host (any operation of the profile, also the
    Dashboard's own reads) and answers an outcome. ``request_confirmation`` registers an attended
    operation the user then confirms in the card: ``{"result_ref": ...}`` or ``{"outcome": failed}``.
    ``confirm`` submits that confirmation after the user's click and answers the operation's
    outcome. ``confirmation`` reads one confirmation's state and details, or None.
    """

    run: Callable[[RuntimeProfile, str, dict[str, object]], Outcome]
    request_confirmation: Callable[[RuntimeProfile, str, dict[str, object]], dict[str, object]]
    confirm: Callable[[RuntimeProfile, str], Outcome]
    confirmation: Callable[[RuntimeProfile, str], dict[str, object] | None]


_CODE = re.compile(r"[a-z0-9_]{1,64}")
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]{1,64})?")


def output_of(outcome: Outcome) -> dict[str, object] | None:
    """The output of a completed outcome, or None."""
    output = outcome.get("output") if isinstance(outcome, dict) and outcome.get("status") == "completed" else None
    return output if isinstance(output, dict) else None


def failure_code(outcome: Outcome, fallback: str = "owner_unavailable") -> str:
    failure = outcome.get("failure") if isinstance(outcome, dict) else None
    code = failure.get("code") if isinstance(failure, dict) else None
    return code if isinstance(code, str) and _CODE.fullmatch(code) else fallback


def is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def number(value: object) -> float | int | None:
    return value if is_number(value) else None


def text(value: object, limit: int = 128) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


NAME_LOCALES = ("en", "zh-CN", "zh-TW", "ko")


def display_names(value: object) -> dict[str, str]:
    """An owner's name of a strategy per language, as a card keeps it. The Host does not know the
    reader's language, so it keeps every one and the card picks; empty when the owner has none."""
    names = mapping(value)
    return {locale: names[locale][:200] for locale in NAME_LOCALES if isinstance(names.get(locale), str) and names[locale]}


def code(value: object) -> str | None:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def items(value: object, limit: int) -> list[dict[str, object]]:
    return [item for item in value if isinstance(item, dict)][:limit] if isinstance(value, list) else []


def version_run(runs: object, installed: object, slug: str, version: str | None) -> dict[str, object] | None:
    """The newest saved run of ``slug@version`` as installed now, or None (EP-AI-003).

    An upgrade keeps the older version's runs in the strategy's directory, so the directory alone
    does not say which version ran: the run's package digest must equal the installed one. A run
    recorded without a digest, or of another version, is no evidence for this one.
    """
    item = next((entry for entry in items(mapping(installed).get("strategies"), 100) if entry.get("slug") == slug), None)
    digest = mapping(item).get("package_digest")
    if item is None or (version is not None and item.get("version") != version) or not isinstance(digest, str) or not digest:
        return None
    directory = strategy_directory(slug)
    return next((run for run in items(mapping(runs).get("runs"), 100)
                 if run.get("strategy") == directory and run.get("package_digest") == digest), None)


def numbers(source: dict[str, object], keys: tuple[str, ...]) -> dict[str, object]:
    return {key: source[key] for key in keys if is_number(source.get(key))}


def strategy_directory(slug: str) -> str:
    """The installed directory of a strategy (custom revisions too: ``custom-<id>-r<N>``)."""
    return slug.replace("-", "_")


def require_params(params: dict[str, object], required: set[str], optional: set[str] = frozenset()) -> None:
    missing, unexpected = sorted(required - set(params)), sorted(set(params) - required - optional)
    if missing or unexpected:
        raise ViewParameterError("params", "view parameters are invalid", allowed=sorted(required | optional),
                                 unknown=unexpected, missing=missing)


def require_slug(value: object, field: str = "strategy_slug") -> str:
    if not isinstance(value, str) or len(value) > 80 or _SLUG.fullmatch(value) is None:
        raise ViewParameterError(field, "strategy slug is invalid (lower-case words joined by hyphens)", unknown=[value])
    return value


def require_version(value: object, field: str = "strategy_version") -> str:
    if not isinstance(value, str) or len(value) > 64 or _VERSION.fullmatch(value) is None:
        raise ViewParameterError(field, "strategy version is invalid (major.minor.patch)", unknown=[value])
    return value


def require_choice(value: object, allowed: tuple[str, ...], field: str) -> str:
    if value not in allowed:
        raise ViewParameterError(field, f"{field} is not one of the accepted values", allowed=allowed, unknown=[value])
    return str(value)


def require_pattern(value: object, pattern: re.Pattern[str], name: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ViewParameterError(name, f"{name} is invalid", unknown=[value])
    return value


def due(state: dict[str, object], now: float, seconds: float) -> bool:
    """Whether owners may be asked again: a card polling a running job must not flood them."""
    last = state.get("refreshed_at")
    return not is_number(last) or now - float(last) >= seconds


def idempotency_key(action_id: str | None, purpose: str) -> str:
    """One owner write per user action: a retried action repeats the same key."""
    if action_id is None:
        raise ContractError("view_action_invalid", "an owner change needs a user action")
    return f"view-{purpose}-{action_id}"[:128]


def iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def downsample(points: list[tuple[str, float]], limit: int) -> list[list[object]]:
    """At most ``limit`` points of a series for a small chart: both ends, the extremes, the rest evenly."""
    if len(points) <= limit:
        return [[time, value] for time, value in points]
    last = len(points) - 1
    values = [value for _, value in points]
    keep = {0, last, values.index(min(values)), values.index(max(values))}
    slots = limit - len(keep)
    keep.update(round(index * last / (slots + 1)) for index in range(1, slots + 1))
    return [[points[index][0], points[index][1]] for index in sorted(keep)]


def signed_round(value: float, digits: int = 6) -> float:
    """Enough precision for a chart, without the noise of a float's last digits."""
    if value == 0:
        return 0.0
    return round(value, max(0, digits - int(math.floor(math.log10(abs(value)))) - 1))
