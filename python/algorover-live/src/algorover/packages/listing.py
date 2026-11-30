"""The Marketplace's current display text of installed strategies.

A package's ``marketplace.json`` carries the name, summary and description it was published
with, but the Marketplace text of a version can be edited afterwards without republishing the
package. Whatever the Marketplace says about an installed version is recorded here, next to the
strategies directory, and shown in place of the package's own text, so a strategy is called the
same before and after it is installed. Without a record (offline install, or a version the
Marketplace has not been asked about) the package's own text is shown.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping


FIELDS = ("name", "summary", "description")
LOCALES = ("en", "zh-CN", "zh-TW", "ko")
# The Server's limits for the three fields, in characters.
_LIMITS = {"name": 255, "summary": 1000, "description": 10000}
_SLUG = re.compile(r"^[a-z][a-z0-9_-]{0,79}$")
_DIRECTORY = "strategy-listings"


def _file(strategies: Path, slug: str) -> Path:
    return strategies.parent / _DIRECTORY / f"{slug.replace('-', '_')}.json"


def _json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _installed_version(strategies: Path, slug: str) -> str | None:
    marker = _json(strategies / slug.replace("-", "_") / ".marketplace.json")
    version = marker.get("version")
    return version if marker.get("slug") == slug and isinstance(version, str) else None


def _clean(text: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, str]:
    cleaned = {}
    for field in fields:
        value = text.get(field)
        if isinstance(value, str) and (value.strip() or field == "description"):
            cleaned[field] = value.strip()[:_LIMITS[field]]
    return cleaned


def record(strategies: Path, strategy: Any, locale: str, *, fields: tuple[str, ...] = FIELDS) -> None:
    """Remember what one Marketplace answer calls a strategy, when that version is installed here.

    ``strategy`` is an item of a catalog page or a detail answer read in ``locale``. The Server
    reports the language the text is actually in (``content_locale``): text that fell back to
    English is recorded as the English text. A list page carries a shortened description, so its
    caller passes ``fields`` without it. Nothing is raised: the answer is shown to the user either way.
    """
    if not isinstance(strategy, dict):
        return
    slug, version = strategy.get("slug"), strategy.get("version")
    if not isinstance(slug, str) or not _SLUG.fullmatch(slug) or not isinstance(version, str):
        return
    written = strategy.get("content_locale", locale or "en")
    if written not in LOCALES:
        return
    text = _clean(strategy, fields)
    if not text:
        return
    try:
        if _installed_version(strategies, slug) != version:
            return
        path = _file(strategies, slug)
        stored = _json(path)
        texts = stored.get("text") if stored.get("slug") == slug and stored.get("version") == version else None
        texts = dict(texts) if isinstance(texts, dict) else {}
        previous = texts.get(written) if isinstance(texts.get(written), dict) else {}
        merged = {**previous, **text}
        if merged == previous:
            return
        texts[written] = merged
        _write(path, {"slug": slug, "version": version, "text": texts})
    except OSError:
        return


def listed(directory: Path, manifest: Mapping[str, Any]) -> dict[str, Any]:
    """``manifest`` of the package in ``directory`` with the Marketplace's recorded text in place of
    its own; unchanged when nothing is recorded for the installed version."""
    result = dict(manifest)
    slug = _json(directory / ".marketplace.json").get("slug")
    if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
        return result
    strategies = directory.parent
    stored = _json(_file(strategies, slug))
    texts = stored.get("text")
    if stored.get("slug") != slug or not isinstance(texts, dict) or stored.get("version") != _installed_version(strategies, slug):
        return result
    english = texts.get("en")
    if isinstance(english, dict):
        result.update(_clean(english, FIELDS))
    translations = result.get("translations")
    translations = {key: dict(value) if isinstance(value, dict) else value
                    for key, value in translations.items()} if isinstance(translations, dict) else {}
    for locale in LOCALES[1:]:
        text = texts.get(locale)
        if isinstance(text, dict) and _clean(text, FIELDS):
            current = translations.get(locale)
            translations[locale] = {**(current if isinstance(current, dict) else {}), **_clean(text, FIELDS)}
    if translations:
        result["translations"] = translations
    return result


def forget(strategies: Path, slug: str) -> None:
    """Drop the record of a strategy that is no longer installed."""
    try:
        _file(strategies, slug).unlink(missing_ok=True)
    except OSError:
        pass


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
