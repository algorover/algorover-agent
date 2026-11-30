"""``app.activities.list``: the activities shown in the Dashboard sidebar and answered in chat.

Operators configure them in the Admin console and the Server publishes the ones in effect
(``/api/v1/activities``, no account needed). This service only reads and checks that list. It
never raises for a failed read: the answer says ``available`` false with no activities, so the
page shows no activity card, and the chat tool says so, instead of an error.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit
from algorover.marketplace_client import catalog as marketplace_client_catalog
from algorover.marketplace_client import transport as marketplace_client_transport

LOGGER = logging.getLogger("algorover.services.activities")

# The sidebar carousel holds a handful of cards; the Server publishes at most this many.
MAX_ACTIVITIES = 5
TITLE_MAX, DESCRIPTION_MAX, DETAILS_MAX, URL_MAX = 120, 300, 2000, 2048
# English is the base text of an activity; these are the languages it may be translated into.
TRANSLATED_LOCALES = ("ko", "zh-CN", "zh-TW")


class ActivitiesService:
    def list(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = marketplace_client_catalog.activities()
            rows = payload["activities"]
            if not isinstance(rows, list):
                raise ValueError("activities is not a list")
            return {"available": True, "activities": [_activity(row) for row in rows[:MAX_ACTIVITIES]]}
        except marketplace_client_transport.MarketplaceRequestError as error:
            LOGGER.warning("activities are unavailable (HTTP %s, %s)", error.status, error.code,
                           extra={"event": "activities.unavailable", "code": "request_failed"})
        except (RuntimeError, ValueError, TypeError, KeyError) as error:
            # A body that is not the published shape: a half-read card (or a link that is not https) is never shown.
            LOGGER.warning("activities response is invalid: %s", f"{type(error).__name__}: {error}"[:300],
                           extra={"event": "activities.unavailable", "code": "response_invalid"})
        except Exception:  # noqa: BLE001 - this read must answer "unavailable", never fail the page
            LOGGER.exception("activities failed unexpectedly",
                             extra={"event": "activities.unavailable", "code": "unexpected_failure"})
        return {"available": False, "activities": []}


def _activity(row: object) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ValueError("activity is not an object")
    identifier = row["id"]
    if isinstance(identifier, bool) or not isinstance(identifier, int) or identifier < 1:
        raise ValueError("activity id is invalid")
    translations = row.get("translations") or {}
    if not isinstance(translations, dict):
        raise ValueError("activity translations are invalid")
    details = row.get("details")
    return {"id": identifier, "title": _text(row["title"], TITLE_MAX),
            "description": _text(row["description"], DESCRIPTION_MAX),
            # Rules, rewards and how to take part: read in chat, not shown on the sidebar card.
            "details": None if details is None else _text(details, DETAILS_MAX), "url": _link(row["url"]),
            "translations": {locale: text for locale in TRANSLATED_LOCALES
                             if (text := _translation(translations.get(locale)))}}


def _translation(value: object) -> dict[str, str]:
    """The translated fields of one language and the link of its own page; the page picks the fallback
    of a missing field (a Chinese language from the other Chinese one, then English)."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("activity translation is invalid")
    fields = (("title", TITLE_MAX), ("description", DESCRIPTION_MAX), ("details", DETAILS_MAX))
    translated = {field: _text(value[field], limit) for field, limit in fields if value.get(field) is not None}
    if value.get("url") is not None:
        translated["url"] = _link(value["url"])
    return translated


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("activity text is invalid")
    return value


def _link(value: object) -> str:
    """The page opens this address in a new tab, so it must be a plain https link."""
    if not isinstance(value, str) or len(value) > URL_MAX:
        raise ValueError("activity link is invalid")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("activity link is not https")
    return value
