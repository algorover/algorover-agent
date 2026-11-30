"""Identifiers and display labels of custom strategies.

The user sees a display name -- the source strategy's own name plus a short label -- and a
revision number ``rN``. Everything else is internal and fixed when it is created: the custom
strategy id (``k7m2q9``), each revision's slug (``custom-k7m2q9-r3``), version (``0.0.3``)
and directory (``strategies/custom_k7m2q9_r3``). Renaming changes only the label.
"""

from __future__ import annotations

import re
import secrets
import unicodedata
from typing import Any, Iterable, Mapping


SLUG_PREFIX = "custom-"
DIRECTORY_PREFIX = "custom_"
# No 0/1/i/l/o: an id is read out of a local path now and then.
_ID_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
_ID = re.compile(r"[a-z0-9]{6}")
_REVISION_SLUG = re.compile(r"custom-([a-z0-9]{6})-r([1-9][0-9]{0,5})")
_REVISION_DIRECTORY = re.compile(r"custom_([a-z0-9]{6})_r([1-9][0-9]{0,5})")
MAX_REVISION = 999_999

LABEL_MIN_WIDTH = 2
LABEL_MAX_WIDTH = 16
_LABEL_PUNCTUATION = frozenset(" ·-+%./()")
# Labels made only of these words (and numbers) say nothing about the change; they are
# also how fallback labels read, so a user label can never look like one.
_GENERIC_WORDS = frozenset({
    "custom", "copy", "new", "version", "v", "draft", "variant",
    "自定义", "自訂", "自定義", "副本", "复制", "複製", "新", "新版", "版本", "草稿", "커스텀", "사본", "버전",
})
AUTO_LABEL_FORMATS = {"en": "Custom {seq}", "zh-CN": "自定义 {seq}", "zh-TW": "自訂 {seq}", "ko": "커스텀 {seq}"}
SUPPORTED_LOCALES = tuple(AUTO_LABEL_FORMATS)


class LabelError(ValueError):
    """A label breaks the naming rules; ``reason`` names the rule."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# -- ids and revision identifiers ------------------------------------------------------

def new_custom_id(taken: Iterable[str] = ()) -> str:
    used = set(taken)
    while True:
        value = "".join(secrets.choice(_ID_ALPHABET) for _ in range(6))
        if value not in used:
            return value


def valid_custom_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def revision_slug(custom_id: str, revision: int) -> str:
    return f"{SLUG_PREFIX}{custom_id}-r{revision}"


def revision_version(revision: int) -> str:
    return f"0.0.{revision}"


def revision_directory(custom_id: str, revision: int) -> str:
    """The package directory (and ``strategies.<name>`` module) of one revision."""
    return f"{DIRECTORY_PREFIX}{custom_id}_r{revision}"


def parse_revision_slug(slug: object) -> tuple[str, int] | None:
    match = _REVISION_SLUG.fullmatch(slug) if isinstance(slug, str) else None
    return (match.group(1), int(match.group(2))) if match else None


def parse_revision_directory(name: object) -> tuple[str, int] | None:
    match = _REVISION_DIRECTORY.fullmatch(name) if isinstance(name, str) else None
    return (match.group(1), int(match.group(2))) if match else None


def is_custom_identifier(value: object) -> bool:
    """A slug or directory name in the reserved custom namespace (``custom-``/``custom_``)."""
    return isinstance(value, str) and value.startswith((SLUG_PREFIX, DIRECTORY_PREFIX))


# -- labels ----------------------------------------------------------------------------

def display_width(text: str) -> int:
    """CJK and full-width characters count 2, everything else 1."""
    return sum(2 if unicodedata.east_asian_width(character) in {"W", "F"} else 1 for character in text)


def normalize_label(value: object) -> str:
    if not isinstance(value, str):
        raise LabelError("not_text")
    text = " ".join(unicodedata.normalize("NFC", value).split())
    return text


def label_key(text: str) -> str:
    """Comparison key: case, width (full/half) and spacing do not make labels different."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _compact(text: str) -> str:
    return "".join(label_key(text).split())


def _allowed(character: str) -> bool:
    return character in _LABEL_PUNCTUATION or unicodedata.category(character)[0] in {"L", "N", "M"}


def _words(text: str) -> list[str]:
    return [word for word in re.split(r"[\s·\-+%./()]+", label_key(text)) if word]


def validate_label(value: object, base_names: Iterable[str]) -> str:
    """The normalized label, or ``LabelError``. ``base_names`` are the source strategy's names."""
    text = normalize_label(value)
    if not text:
        raise LabelError("empty")
    if not all(_allowed(character) for character in text):
        raise LabelError("characters")
    width = display_width(text)
    if width < LABEL_MIN_WIDTH:
        raise LabelError("too_short")
    if width > LABEL_MAX_WIDTH:
        raise LabelError("too_long")
    words = _words(text)
    if not words or all(word in _GENERIC_WORDS or word.isdigit() for word in words):
        raise LabelError("generic")
    # The display name already starts with the source strategy's name.
    key = _compact(text)
    if any(_compact(name) and _compact(name) in key for name in base_names):
        raise LabelError("repeats_name")
    return text


def unique_label(text: str, taken: Iterable[str]) -> tuple[str, bool]:
    """``text``, or ``text 2``, ``text 3`` ... when another custom strategy of the same source
    already uses it; a suffix that would break the width limit shortens the text first."""
    used = {label_key(item) for item in taken}
    if label_key(text) not in used:
        return text, False
    for number in range(2, 1000):
        suffix = f" {number}"
        base = text
        while base and display_width(base + suffix) > LABEL_MAX_WIDTH:
            base = base[:-1].rstrip()
        candidate = f"{base}{suffix}"
        if base and label_key(candidate) not in used:
            return candidate, True
    raise LabelError("no_unique_label")


def user_label(text: str) -> dict[str, Any]:
    return {"kind": "user", "text": text}


def auto_label(seq: int) -> dict[str, Any]:
    return {"kind": "auto", "seq": seq}


def valid_label_record(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    if value.get("kind") == "user":
        return set(value) == {"kind", "text"} and isinstance(value.get("text"), str) and bool(value["text"])
    seq = value.get("seq")
    return value.get("kind") == "auto" and set(value) == {"kind", "seq"} and type(seq) is int and seq >= 1


def label_text(label: Mapping[str, Any], locale: str = "en") -> str:
    if label.get("kind") == "user":
        return str(label["text"])
    return AUTO_LABEL_FORMATS.get(locale, AUTO_LABEL_FORMATS["en"]).format(seq=label["seq"])


def label_texts(label: Mapping[str, Any]) -> list[str]:
    """Every way the label reads (an automatic label reads differently per language)."""
    if label.get("kind") == "user":
        return [str(label["text"])]
    return [label_text(label, locale) for locale in SUPPORTED_LOCALES]


def next_auto_seq(labels: Iterable[Mapping[str, Any]]) -> int:
    seqs = [int(label["seq"]) for label in labels if label.get("kind") == "auto"]
    return max(seqs, default=0) + 1


def base_name(names: Mapping[str, str], locale: str = "en") -> str:
    """The source strategy's name in ``locale`` (English when not translated)."""
    return names.get(locale) or names.get("en") or next(iter(names.values()), "")


def display_name(names: Mapping[str, str], label: Mapping[str, Any], locale: str = "en") -> str:
    return f"{base_name(names, locale)} · {label_text(label, locale)}"
