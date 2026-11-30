"""The account's exchange settings as process environment (decision D18).

One trading account's credentials file holds its API keys (``<VENUE>_<MODE>_<FIELD>``) and
may hold its outbound proxy (``ALGOROVER_PROXY_URL``, ``ALGOROVER_PROXY_MODE``). The trading
engine and the credential check load them the same way, so a check that passes means the
engine connects with the same keys through the same proxy. Imports nothing heavy: a
standby engine must not load NautilusTrader (decision D51).
"""

from __future__ import annotations

import os

from algorover.platform.env_file import read_env
from algorover.platform.network_proxy import company_proxy_url
from algorover.platform.paths import account_credentials_path

PROXY_SETTINGS = ("ALGOROVER_PROXY_URL", "ALGOROVER_PROXY_MODE")
# The process's own proxy settings (from the service environment), restored when the
# account file stops naming one.
_PROCESS_PROXY = {name: os.environ.get(name) for name in PROXY_SETTINGS}
# Clients without a proxy option (Bitget and Gate.io websockets and HTTP)
# only read the standard variables; the account proxy is exported there too, unless the
# service environment sets them itself (the company proxy is exported regardless). Only
# the engine (one account per process) and the credential check subprocess load an
# account environment; neither calls the AlgoRover Server.
STANDARD_PROXY_VARIABLES = ("HTTPS_PROXY", "ALL_PROXY")
_PROCESS_STANDARD_PROXY = {name: os.environ.get(name) for name in STANDARD_PROXY_VARIABLES}


def load_venue_environment(venue: str, mode: str) -> None:
    """Load ``venue``/``mode`` credentials and the account proxy from the credentials file.

    The file is authoritative: values are replaced and removed entries are unset (the user
    may rotate keys while the engine runs; the next prepare or node build sees the change).
    """
    prefix = f"{venue.upper()}_{mode.upper()}_"
    values = read_env(account_credentials_path())
    for key in [key for key in os.environ if key.startswith(prefix) and key not in values]:
        del os.environ[key]
    for key, value in values.items():
        if key.startswith(prefix):
            os.environ[key] = value
    for name in PROXY_SETTINGS:
        value = values.get(name) or _PROCESS_PROXY[name]
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)
    # The company proxy (account center switch) wins, like in ``resolve_proxy_url``.
    company = company_proxy_url()
    proxy = company or os.environ.get("ALGOROVER_PROXY_URL", "").strip()
    direct = not company and os.environ.get("ALGOROVER_PROXY_MODE", "").strip().lower() == "direct"
    for name in STANDARD_PROXY_VARIABLES:
        if company:
            os.environ[name] = company
        elif _PROCESS_STANDARD_PROXY[name]:
            os.environ[name] = str(_PROCESS_STANDARD_PROXY[name])  # the service environment's own setting
        elif proxy and not direct:
            os.environ[name] = proxy
        else:
            os.environ.pop(name, None)
