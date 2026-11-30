"""Account-wide outbound proxy resolution and native config injection."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from algorover.venues.adapters import instantiate_config
from algorover.venues.adapters import resolve_adapter
from algorover.venues.environment import apply_open_api_recv_window
from algorover.venues.environment import apply_proxy_url
from algorover.venues.environment import resolve_proxy_url


def proxy_environment(**values: str) -> dict[str, str]:
    """Blank every proxy variable, then apply the ones a test cares about.

    Blanking rather than deleting keeps the patched mapping complete, so a
    variable inherited from the developer's own shell cannot leak into a test.
    """
    environment = {
        name: ""
        for name in (
            "ALGOROVER_PROXY_URL", "ALGOROVER_PROXY_MODE", "ALGOROVER_SYSTEM_PROXY_URL",
            "https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY",
        )
    }
    environment.update(values)
    return environment


class ResolveProxyUrlTests(unittest.TestCase):
    def test_no_proxy_configured_returns_none(self) -> None:
        with patch.dict(os.environ, proxy_environment()):
            self.assertIsNone(resolve_proxy_url())

    def test_algorover_setting_wins_over_the_shell_variables(self) -> None:
        # The account setting is the one a user edits through AlgoRover, so it
        # has to beat whatever the surrounding shell happens to export.
        with patch.dict(os.environ, proxy_environment(
            ALGOROVER_PROXY_URL="http://10.0.0.1:8080",
            https_proxy="http://192.168.1.1:3128",
        )):
            self.assertEqual(resolve_proxy_url(), "http://10.0.0.1:8080")

    def test_falls_back_to_the_standard_proxy_variables(self) -> None:
        for name in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
            with self.subTest(variable=name):
                with patch.dict(os.environ, proxy_environment(**{name: "http://127.0.0.1:8083"})):
                    self.assertEqual(resolve_proxy_url(), "http://127.0.0.1:8083")

    def test_lowercase_https_proxy_is_preferred_over_uppercase(self) -> None:
        with patch.dict(os.environ, proxy_environment(
            https_proxy="http://lower:8080",
            HTTPS_PROXY="http://upper:8080",
        )):
            self.assertEqual(resolve_proxy_url(), "http://lower:8080")

    def test_unusable_algorover_setting_is_reported(self) -> None:
        # Silently ignoring this value would leave websockets connecting
        # directly while REST still tunnelled, which is the split-brain failure
        # the setting exists to prevent.
        for value in ("socks5://127.0.0.1:1080", "127.0.0.1:8083", "not a url"):
            with self.subTest(value=value):
                with patch.dict(os.environ, proxy_environment(ALGOROVER_PROXY_URL=value)):
                    with self.assertRaisesRegex(ValueError, "ALGOROVER_PROXY_URL"):
                        resolve_proxy_url()

    def test_unusable_shell_variable_is_skipped_not_raised(self) -> None:
        # The shell variables are shared with unrelated tooling, so a scheme
        # this transport cannot tunnel means "no proxy here", not an error.
        with patch.dict(os.environ, proxy_environment(
            https_proxy="socks5://127.0.0.1:1080",
            http_proxy="http://127.0.0.1:8083",
        )):
            self.assertEqual(resolve_proxy_url(), "http://127.0.0.1:8083")

    def test_surrounding_whitespace_is_tolerated(self) -> None:
        with patch.dict(os.environ, proxy_environment(ALGOROVER_PROXY_URL="  http://10.0.0.1:8080  ")):
            self.assertEqual(resolve_proxy_url(), "http://10.0.0.1:8080")

    def test_system_proxy_is_last_resort(self) -> None:
        with patch.dict(os.environ, proxy_environment(
            ALGOROVER_SYSTEM_PROXY_URL="http://system:8080",
        )):
            self.assertEqual(resolve_proxy_url(), "http://system:8080")

    def test_explicit_proxy_beats_system_proxy(self) -> None:
        with patch.dict(os.environ, proxy_environment(
            ALGOROVER_PROXY_URL="http://account:8080",
            ALGOROVER_SYSTEM_PROXY_URL="http://system:8080",
        )):
            self.assertEqual(resolve_proxy_url(), "http://account:8080")

    def test_direct_mode_disables_system_fallback(self) -> None:
        with patch.dict(os.environ, proxy_environment(
            ALGOROVER_PROXY_MODE="direct",
            ALGOROVER_SYSTEM_PROXY_URL="http://system:8080",
        )):
            self.assertIsNone(resolve_proxy_url())

    def test_invalid_proxy_mode_is_rejected(self) -> None:
        with patch.dict(os.environ, proxy_environment(ALGOROVER_PROXY_MODE="invalid")):
            with self.assertRaisesRegex(ValueError, "ALGOROVER_PROXY_MODE"):
                resolve_proxy_url()


class ApplyProxyUrlTests(unittest.TestCase):
    def test_adapter_with_proxy_support_receives_the_account_proxy(self) -> None:
        descriptor = resolve_adapter("OKX")
        options: dict[str, object] = {}
        with patch.dict(os.environ, proxy_environment(ALGOROVER_PROXY_URL="http://10.0.0.1:8080")):
            apply_proxy_url(options, descriptor.data_config_path)
        self.assertEqual(options, {"proxy_url": "http://10.0.0.1:8080"})

    def test_preset_proxy_is_not_overridden(self) -> None:
        descriptor = resolve_adapter("OKX")
        options: dict[str, object] = {"proxy_url": "http://preset:9999"}
        with patch.dict(os.environ, proxy_environment(ALGOROVER_PROXY_URL="http://10.0.0.1:8080")):
            apply_proxy_url(options, descriptor.data_config_path)
        self.assertEqual(options, {"proxy_url": "http://preset:9999"})

    def test_adapter_without_proxy_support_is_left_alone(self) -> None:
        # Alpaca exposes no proxy_url field (Gate.io had none until its public socket took one);
        # injecting one would reach the native config as an unexpected keyword argument and fail the run.
        descriptor = resolve_adapter("ALPACA")
        options: dict[str, object] = {}
        with patch.dict(os.environ, proxy_environment(ALGOROVER_PROXY_URL="http://10.0.0.1:8080")):
            apply_proxy_url(options, descriptor.data_config_path)
        self.assertEqual(options, {})
        # The guard has to hold at the point that actually breaks: building the
        # native config from those options.
        instantiate_config(descriptor.data_config_path, options)

    def test_nothing_is_added_when_no_proxy_is_configured(self) -> None:
        descriptor = resolve_adapter("OKX")
        options: dict[str, object] = {}
        with patch.dict(os.environ, proxy_environment()):
            apply_proxy_url(options, descriptor.data_config_path)
        self.assertEqual(options, {})

    def test_injected_value_builds_a_usable_native_config(self) -> None:
        descriptor = resolve_adapter("OKX")
        for config_path in (descriptor.data_config_path, descriptor.exec_config_path):
            with self.subTest(config=config_path):
                options: dict[str, object] = {}
                with patch.dict(os.environ, proxy_environment(https_proxy="http://10.0.0.1:8080")):
                    apply_proxy_url(options, str(config_path))
                config = instantiate_config(str(config_path), options)
                self.assertEqual(config.proxy_url, "http://10.0.0.1:8080")


class OpenApiRecvWindowTests(unittest.TestCase):
    def test_binance_execution_asks_for_thirty_seconds(self) -> None:
        descriptor = resolve_adapter("BINANCE")
        options: dict[str, object] = {}
        apply_open_api_recv_window("BINANCE", options, descriptor.exec_config_path)
        self.assertEqual(options, {"recv_window_ms": 30_000})
        self.assertEqual(instantiate_config(descriptor.exec_config_path, options).recv_window_ms, 30_000)

    def test_binance_market_data_config_is_left_alone(self) -> None:
        descriptor = resolve_adapter("BINANCE")
        options: dict[str, object] = {}
        apply_open_api_recv_window("BINANCE", options, descriptor.data_config_path)
        self.assertEqual(options, {})
        instantiate_config(descriptor.data_config_path, options)

    def test_bybit_receives_thirty_seconds(self) -> None:
        for name in ("BYBIT",):
            with self.subTest(venue=name):
                descriptor = resolve_adapter(name)
                for config_path in (descriptor.data_config_path, descriptor.exec_config_path):
                    options: dict[str, object] = {}
                    apply_open_api_recv_window(name, options, config_path)
                    self.assertEqual(options, {"recv_window_ms": 30_000})
                    self.assertEqual(instantiate_config(config_path, options).recv_window_ms, 30_000)

    def test_explicit_window_is_kept(self) -> None:
        descriptor = resolve_adapter("BYBIT")
        options: dict[str, object] = {"recv_window_ms": 8_000}
        apply_open_api_recv_window("BYBIT", options, descriptor.exec_config_path)
        self.assertEqual(options["recv_window_ms"], 8_000)

    def test_venues_without_the_parameter_are_left_alone(self) -> None:
        for name in ("OKX", "GATEIO", "BITGET"):
            with self.subTest(venue=name):
                descriptor = resolve_adapter(name)
                options: dict[str, object] = {}
                apply_open_api_recv_window(name, options, descriptor.exec_config_path)
                self.assertEqual(options, {})


if __name__ == "__main__":
    unittest.main()
