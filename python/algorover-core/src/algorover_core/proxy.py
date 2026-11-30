"""The operating system's proxy for processes that reach exchanges and the Marketplace.

Host and the trading service follow the proxy configured in the operating system (for
example a proxy app set as the system proxy) when no explicit proxy variable is set.
The Host applies it to itself and its task subprocesses; the trading service applies
it to itself and the engines it starts, which reach the exchanges.
"""

from __future__ import annotations

import os
import re
import sys
from urllib.parse import urlsplit
from urllib.request import getproxies

EXPLICIT_PROXIES = ("ALGOROVER_PROXY_URL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                    "http_proxy", "https_proxy", "all_proxy")
SYSTEM_PROXY_VARIABLE = "ALGOROVER_SYSTEM_PROXY_URL"


_SKIPPED_OVERRIDE = {"<local>", "<-loopback>"}
_MAC_IP_EXCEPTION = re.compile(r"(\d+(?:\.\d+)*)(?:/(\d+))?$")


def system_http_proxy() -> str | None:
    """A system-discovered HTTP(S) proxy, if the platform exposes one.

    macOS and Windows read the system setting directly. ``urllib.request.getproxies``
    stops at the first proxy environment variable, including a bypass-only ``NO_PROXY``,
    and would then skip the operating system.
    """
    try:
        if sys.platform == "darwin":
            from urllib.request import getproxies_macosx_sysconf  # type: ignore[attr-defined]

            proxies = getproxies_macosx_sysconf()
        elif sys.platform == "win32":
            from urllib.request import getproxies_registry  # type: ignore[attr-defined]

            proxies = getproxies_registry()
        else:
            proxies = getproxies()
    except (ImportError, OSError, RuntimeError, ValueError):
        return None
    for scheme in ("https", "http"):
        value = proxies.get(scheme, "").strip()
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return value
    return None


def system_proxy_bypass() -> list[str]:
    """Bypass tokens from the operating system, in ``NO_PROXY`` form.

    Windows reads ``ProxyOverride``. macOS reads the SystemConfiguration exception
    list. ``<local>``, ``<-loopback>`` and macOS ``exclude_simple`` have no ``NO_PROXY``
    equivalent and are dropped; ``127.0.0.1`` is added separately so the Dashboard
    stays direct. A trailing IPv4 wildcard such as ``192.168.*`` becomes a CIDR.
    """
    try:
        if sys.platform == "win32":
            return bypass_tokens(_windows_proxy_override())
        if sys.platform == "darwin":
            return mac_bypass_tokens(_macos_proxy_settings())
    except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
        return []
    return []


def mac_bypass_tokens(settings: dict[str, object]) -> list[str]:
    """Convert macOS proxy exceptions into ``NO_PROXY`` tokens.

    Entries look like ``*.local``, ``169.254/16`` and ``10.1``. ``exclude_simple`` is
    not representable here.
    """
    exceptions = settings.get("exceptions") or ()
    if isinstance(exceptions, str):
        exceptions = (exceptions,)
    parts = [_mac_exception_token(str(value).strip()) for value in exceptions if str(value).strip()]
    return bypass_tokens(";".join(parts))


def _mac_exception_token(value: str) -> str:
    match = _MAC_IP_EXCEPTION.fullmatch(value)
    if match is None:
        return value
    labels = match.group(1).split(".")
    if len(labels) > 4 or any(not label.isdigit() or not 0 <= int(label) <= 255 for label in labels):
        return value
    prefix = 8 * len(labels) if match.group(2) is None else int(match.group(2))
    if not 0 <= prefix <= 32:
        return value
    octets = [str(int(label)) for label in labels]
    octets.extend(["0"] * (4 - len(octets)))
    if prefix == 32:
        return ".".join(octets)
    return f"{'.'.join(octets)}/{prefix}"


def _macos_proxy_settings() -> dict[str, object]:
    import _scproxy  # type: ignore[import-not-found]

    settings = _scproxy._get_proxy_settings()
    return settings if isinstance(settings, dict) else {}


def bypass_tokens(override: str) -> list[str]:
    """Convert a Windows ``ProxyOverride`` list into ``NO_PROXY`` tokens."""
    tokens: list[str] = []
    seen: set[str] = set()
    for part in override.replace(",", ";").split(";"):
        token = _no_proxy_token(part.strip())
        key = token.lower()
        if not token or key in seen:
            continue
        seen.add(key)
        tokens.append(token)
    return tokens


def _no_proxy_token(token: str) -> str:
    if token.lower() in _SKIPPED_OVERRIDE:
        return ""
    if token.startswith("*.") and "*" not in token[2:] and "?" not in token:
        return token[1:]
    cidr = _ipv4_wildcard_cidr(token)
    return cidr or token


def _ipv4_wildcard_cidr(token: str) -> str | None:
    if token.count("*") != 1 or not token.endswith(".*"):
        return None
    labels = token[:-2].split(".")
    if not 1 <= len(labels) <= 3 or any(not label.isdigit() or not 0 <= int(label) <= 255 for label in labels):
        return None
    octets = [str(int(label)) for label in labels]
    octets.extend(["0"] * (4 - len(octets)))
    return f"{'.'.join(octets)}/{len(labels) * 8}"


def _windows_proxy_override() -> str:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
        value, _ = winreg.QueryValueEx(key, "ProxyOverride")
    return str(value)


def _merged_bypass(extra: list[str]) -> str:
    """Existing ``NO_PROXY`` plus the system exceptions, with ``127.0.0.1`` kept."""
    tokens: list[str] = []
    seen: set[str] = set()

    def add(token: str) -> None:
        item = token.strip()
        key = item.lower()
        if not item or key in seen:
            return
        seen.add(key)
        tokens.append(item)

    for name in ("NO_PROXY", "no_proxy"):
        for part in os.environ.get(name, "").split(","):
            add(part)
    if "127.0.0.1" not in seen:
        tokens.insert(0, "127.0.0.1")
        seen.add("127.0.0.1")
    for token in extra:
        add(token)
    return ",".join(tokens)


def system_proxy_environment(*, auto: bool) -> dict[str, str]:
    """Environment entries for the operating-system proxy, or empty when it does not apply.

    It applies when ``auto`` is set, unless ``ALGOROVER_PROXY_MODE`` is ``direct`` or
    an explicit proxy variable is set (those always win). The explicit-proxy case keeps
    the launcher's ``NO_PROXY``: that list only fills in ``127.0.0.1`` when a proxy
    variable was set without a loopback bypass. Install probes pass ``auto=False``.

    When the system proxy applies, its exception list is merged into ``NO_PROXY`` and
    ``no_proxy``. ``127.0.0.1`` stays in the result so the Dashboard is not sent through it.
    """
    if not auto or os.environ.get("ALGOROVER_PROXY_MODE", "").strip().lower() == "direct":
        return {}
    if any(os.environ.get(name, "").strip() for name in EXPLICIT_PROXIES):
        return {}
    proxy = system_http_proxy()
    if not proxy:
        return {}
    bypass = _merged_bypass(system_proxy_bypass())
    return {SYSTEM_PROXY_VARIABLE: proxy, "NO_PROXY": bypass, "no_proxy": bypass}
