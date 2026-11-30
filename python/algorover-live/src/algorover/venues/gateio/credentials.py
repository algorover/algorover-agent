"""Gate.io steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations
import re



# Gate.io error labels ("Gate.io API error (HTTP <status>) <LABEL>: <msg>").
CODES = {
    "INVALID_KEY": "authentication_failed", "INVALID_SIGNATURE": "authentication_failed",
    "INVALID_CREDENTIALS": "authentication_failed", "MISSING_REQUIRED_HEADER": "authentication_failed",
    "ACCOUNT_LOCKED": "authentication_failed",
    "IP_FORBIDDEN": "ip_not_allowed",
    "FORBIDDEN": "permission_missing",  # the futures account read: the key has no futures permission
    "READ_ONLY": "permission_missing",
    "REQUEST_EXPIRED": "timestamp_rejected",
    "USER_NOT_FOUND": "account_mode_unsupported",  # "user has no futures account"
    "TOO_MANY_REQUESTS": "venue_rate_limited", "HTTP 429": "venue_rate_limited",
    "SERVER_ERROR": "venue_unavailable", "INTERNAL_SERVER_ERROR": "venue_unavailable",
}

# Codes that name the missing permission themselves.
MISSING_BY_CODE = {"FORBIDDEN": ["futures"], "READ_ONLY": ["trade"]}

# The venue code in the native adapter's error text (Rust ``Display``), which carries no JSON.
CODE_IN_ADAPTER_TEXT = re.compile(r"\bGate\.io API error \(HTTP \d{3}\) ([A-Z_]+):")

# Where the exchange manages its API keys: the page a refused or under-permitted key is fixed on.
# Demo keys live on a separate site.
KEY_PAGES = {"live": "https://www.gate.com/myaccount/api_key_manage", "demo": "https://testnet.gate.com/myaccount/profile/api-key/manage"}
