"""Gate.io profile: environments, credential fields and client order id rules."""

from __future__ import annotations

# Gate.io carries the client order id in the order ``text``: ``t-`` plus at most 28 bytes of
# ``[0-9A-Za-z_.-]``. The hyphenated Nautilus form ``O-YYYYMMDD-HHMMSS-001-<6-char short
# code>-N`` is 30 bytes or more and the venue would only ever echo its first 28 (the count
# is lost, fills come back under an id no intent has); the compact form
# ``OYYYYMMDDHHMMSS001<short code>N`` stays within 28 up to a four-digit count.
CLIENT_ORDER_ID_LIMIT = 28
