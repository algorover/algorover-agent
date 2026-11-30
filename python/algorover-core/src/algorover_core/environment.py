"""Every ``ALGOROVER_*`` environment variable the shipped code reads or sets, and what it means.

A new variable is added here first: ``python/algorover-core/tests/test_environment_registry.py`` fails
when shipped code (Live, the core, the Host, the Node installer, the plugin resolver) names a variable
that is missing from this table, or when a name in this table is no longer used. Build, development
and test-only variables are not listed. Exchange credentials do not use this prefix; they are loaded
from the account's ``.env``.

Standard library only.
"""

from __future__ import annotations

RUNTIME_VARIABLES: dict[str, str] = {
    # Environment and identity
    "ALGOROVER_ENV": "Delivery environment: `local` or `production`.",
    "ALGOROVER_RUNTIME_ID": "The running Runtime's id (digest of its manifest payload).",
    "ALGOROVER_RUNTIME_PROFILE": "The product profile the Host loaded this process for.",
    "ALGOROVER_RUNTIME_ROOT": "Root directory of the activated Runtime release.",
    # State roots
    "ALGOROVER_HOME": "Live state root; default `~/.algorover`.",
    "ALGOROVER_LIVE_STATE_ROOT": "Live state root handed down the launch chain (resolver to installer to Host).",
    "ALGOROVER_PLUGIN_STATE_ROOT": "Plugin state root (connections, peers, stages); never passed to task processes.",
    "ALGOROVER_LOG_DIR": "Log directory; default `<state root>/logs`.",
    # Addresses and ports
    "ALGOROVER_MARKETPLACE_ORIGIN": "Marketplace origin; default is the environment's (`algorover_core.defaults`).",
    "ALGOROVER_SUBMISSIONS_ORIGIN": "Strategy submission service origin; default is the environment's.",
    "ALGOROVER_CHANNEL_URL": "Delivery channel URL override read by the plugin resolver.",
    "ALGOROVER_LIVE_DASHBOARD_PORT": "Loopback port of the Dashboard; default is the environment's.",
    # Proxy
    "ALGOROVER_PROXY_URL": "Proxy for exchange traffic; set in the account's `.env`.",
    "ALGOROVER_PROXY_MODE": "`direct` turns off the automatic use of the system proxy.",
    "ALGOROVER_SYSTEM_PROXY_URL": "The system proxy the Host detected, passed to child processes.",
    # Passed between processes
    "ALGOROVER_ACCOUNT_KEY": "The signed-in account a task or inspection process works for.",
    "ALGOROVER_JOB_ID": "Set in a task process: the job it runs.",
    "ALGOROVER_RUNTIME_OWNER_PROCESS": "`1` in a process the Host started to run product code.",
    "ALGOROVER_BOOTSTRAP_PATH": "Path of the installer the resolver should run instead of the packaged one.",
    "ALGOROVER_SERVICE_MODE": "`detached` runs the Host and trading service without the service manager.",
    "ALGOROVER_RUNTIME_PLACEMENT": "`remote` on the copy that runs on the user's VPS (ADR 0031).",
    "ALGOROVER_LIST_CARD_TOOLS": "`1` in the plugin copy of an assistant that only forwards listed card tools (ADR 0020).",
    # Development
    "ALGOROVER_SKIP_AUTH": "Development only: skip sign-in for repository strategies.",
    "ALGOROVER_LOG_LEVEL": "Log level; default `INFO`.",
}

# Names with the prefix that are not variables: a build-time placeholder and a marker the plugin
# staging scan looks for in staged files.
NOT_VARIABLES = frozenset({"ALGOROVER_PRODUCT_VERSION__", "ALGOROVER_TOKEN"})
