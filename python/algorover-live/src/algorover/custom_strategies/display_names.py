"""How an installed package is named to the user: a Marketplace strategy by its manifest name, a custom revision by its source name, label and revision number."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Mapping
from algorover.custom_strategies import naming
from algorover.custom_strategies.package import manifest_names
from algorover.custom_strategies import store
from algorover.packages import listing


def revision_display_name(account_root: Path, directory_name: str, locale: str = "en") -> str | None:
    """``Netting DCA · ATR scale-in r3`` for a revision directory; ``None`` when it is not one."""
    parsed = naming.parse_revision_directory(directory_name)
    if parsed is None:
        return None
    try:
        record = store.CustomStrategyStore(account_root, owner_id="").load(parsed[0])
    except store.CustomStrategyError:
        return None
    return f"{naming.display_name(record['root']['names'], record['label'], locale)} r{parsed[1]}"


def strategy_display_names(strategies_root: Path, directory_name: str) -> dict[str, str]:
    """How each language names one installed package: a Marketplace strategy by the name the
    Marketplace gives it now (``packages.listing``; its manifest name when none is recorded),
    a custom revision as ``<source name> · <label> rN``. A language the name is not written in is
    left out, and the answer is empty when the package (or the custom strategy) is gone, so a
    reader falls back to the identifier. Read on demand: renaming a label changes the answer."""
    parsed = naming.parse_revision_directory(directory_name)
    if parsed is not None:
        try:
            record = store.CustomStrategyStore(strategies_root.parent, owner_id="").load(parsed[0])
        except store.CustomStrategyError:
            return {}
        return {locale: f"{naming.display_name(record['root']['names'], record['label'], locale)} r{parsed[1]}"
                for locale in naming.SUPPORTED_LOCALES}
    if naming.is_custom_identifier(directory_name) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,79}", directory_name):
        return {}
    try:
        manifest = json.loads((strategies_root / directory_name / "marketplace.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    names = manifest_names(listing.listed(strategies_root / directory_name, manifest), "") if isinstance(manifest, dict) else {}
    return {locale: name for locale, name in names.items() if name}


def strategy_display_name(account_root: Path, slug: str, version: str, manifest: Mapping[str, Any],
                          locale: str = "en") -> str:
    """How a confirmation names an installed strategy: ``Netting DCA 1.2.0`` for a Marketplace
    version, ``Netting DCA · ATR scale-in r3`` for a custom revision."""
    if naming.parse_revision_slug(slug) is not None:
        return revision_display_name(account_root, slug.replace("-", "_"), locale) or slug
    names = manifest_names(listing.listed(account_root / "strategies" / slug.replace("-", "_"), manifest), slug)
    return f"{naming.base_name(names, locale)} {version}"
