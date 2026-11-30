"""The operating system's proxy for the Host and the trading service."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from algorover_core import proxy

CLEAN = {name: "" for name in (*proxy.EXPLICIT_PROXIES, "ALGOROVER_PROXY_MODE", "NO_PROXY")}
APPLIED = {"ALGOROVER_SYSTEM_PROXY_URL": "http://127.0.0.1:7890", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}


class SystemProxyTests(unittest.TestCase):
    def test_follows_the_system_proxy_unless_something_explicit_wins(self) -> None:
        with patch.dict(os.environ, CLEAN), patch.object(proxy, "system_http_proxy", return_value="http://127.0.0.1:7890"), \
                patch.object(proxy, "system_proxy_bypass", return_value=[]):
            self.assertEqual(proxy.system_proxy_environment(auto=True), APPLIED)
            self.assertEqual(proxy.system_proxy_environment(auto=False), {})
            with patch.dict(os.environ, {"ALGOROVER_PROXY_MODE": "direct"}):
                self.assertEqual(proxy.system_proxy_environment(auto=True), {})
            with patch.dict(os.environ, {"HTTPS_PROXY": "http://explicit:8080"}):
                self.assertEqual(proxy.system_proxy_environment(auto=True), {})

    def test_no_system_proxy_sets_nothing(self) -> None:
        with patch.dict(os.environ, CLEAN), patch.object(proxy, "system_http_proxy", return_value=None):
            self.assertEqual(proxy.system_proxy_environment(auto=True), {})

    def test_system_exceptions_merge_with_the_existing_bypass(self) -> None:
        """Registry exceptions join NO_PROXY; 127.0.0.1 stays so the Dashboard is direct."""
        with patch.dict(os.environ, {**CLEAN, "NO_PROXY": "corp,extra.example", "no_proxy": "corp,extra.example"}), \
                patch.object(proxy, "system_http_proxy", return_value="http://127.0.0.1:7890"), \
                patch.object(proxy, "system_proxy_bypass", return_value=["localhost", "192.168.0.0/16", "corp"]):
            applied = proxy.system_proxy_environment(auto=True)
        self.assertEqual(applied["ALGOROVER_SYSTEM_PROXY_URL"], "http://127.0.0.1:7890")
        self.assertEqual(applied["NO_PROXY"], "127.0.0.1,corp,extra.example,localhost,192.168.0.0/16")
        self.assertEqual(applied["no_proxy"], applied["NO_PROXY"])

    def test_windows_override_becomes_no_proxy_tokens(self) -> None:
        self.assertEqual(
            proxy.bypass_tokens("localhost;127.*;10.*;192.168.*;*.example.com;<local>;<-loopback>;localhost"),
            ["localhost", "127.0.0.0/8", "10.0.0.0/8", "192.168.0.0/16", ".example.com"],
        )

    def test_macos_exceptions_become_no_proxy_tokens(self) -> None:
        self.assertEqual(
            proxy.mac_bypass_tokens({
                "exclude_simple": True,
                "exceptions": ("*.local", "169.254/16", "10.1", "127.0.0.1", "*.bar.com", "foo.bar", ""),
            }),
            [".local", "169.254.0.0/16", "10.1.0.0/16", "127.0.0.1", ".bar.com", "foo.bar"],
        )

    def test_macos_bypass_reads_system_configuration(self) -> None:
        settings = {"exclude_simple": True, "exceptions": ("*.local", "169.254/16")}
        with patch.object(proxy.sys, "platform", "darwin"), \
                patch.object(proxy, "_macos_proxy_settings", return_value=settings):
            self.assertEqual(proxy.system_proxy_bypass(), [".local", "169.254.0.0/16"])

    def test_linux_has_no_desktop_bypass_list(self) -> None:
        with patch.object(proxy.sys, "platform", "linux"):
            self.assertEqual(proxy.system_proxy_bypass(), [])

    def test_windows_registry_proxy_is_read_directly(self) -> None:
        """A bypass-only NO_PROXY must not hide the Windows system proxy."""
        registry = {"https": "http://127.0.0.1:7890", "http": "http://127.0.0.1:7890"}
        with patch.dict(os.environ, {**CLEAN, "NO_PROXY": "127.0.0.1"}), \
                patch.object(proxy.sys, "platform", "win32"), \
                patch("urllib.request.getproxies_registry", return_value=registry, create=True):
            self.assertEqual(proxy.system_http_proxy(), "http://127.0.0.1:7890")


if __name__ == "__main__":
    unittest.main()
