"""Longbridge adapter discovery and AlgoRover credential policy tests."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from algorover_core.runtime_operations import OwnerFailure

from algorover.inspect.__main__ import describe_adapters
from algorover.platform.paths import bound_account
from algorover.services.credentials import CredentialsService
from algorover.venues.adapters import instantiate_config
from algorover.venues.adapters import resolve_adapter
from algorover.venues.environment import adapter_environment
from algorover.venues.environment import credential_options
from algorover.venues.environment import credential_requirements
from algorover.venues.node_blueprint import build_blueprint


ACCOUNT = "c" * 64


class _Identity:
    def require_account(self) -> str:
        return ACCOUNT


class _Inspection:
    """Adapter descriptors computed in this process, as the inspection subprocess would."""

    def adapters(self, *, wait: float | None = None) -> list[dict]:
        return describe_adapters()["adapters"]


def save_credentials(payload: dict) -> dict:
    with bound_account(ACCOUNT):
        return CredentialsService(_Identity(), _Inspection()).save(payload)


class LongbridgeConfigTests(unittest.TestCase):
    def test_adapter_is_discovered_with_data_and_execution_factories(self) -> None:
        descriptor = resolve_adapter("LONGBRIDGE")

        self.assertIn("LongbridgeDataClientConfig", descriptor.data_config_path)
        self.assertIn("LongbridgeLiveDataClientFactory", descriptor.data_factory_path)
        self.assertIn("LongbridgeExecClientConfig", descriptor.exec_config_path or "")
        self.assertIn(
            "LongbridgeLiveExecClientFactory", descriptor.exec_factory_path or ""
        )

    def test_demo_mode_instantiates_official_paper_environment(self) -> None:
        descriptor = resolve_adapter("LONGBRIDGE")
        config = instantiate_config(
            descriptor.exec_config_path or "",
            {"environment": adapter_environment(descriptor.name, "demo")},
        )

        self.assertEqual(config.environment.value, "DEMO")
        self.assertTrue(config.resolved_environment().is_demo)

    def test_demo_and_live_require_three_separate_credentials(self) -> None:
        descriptor = resolve_adapter("LONGBRIDGE")

        for mode in ("demo", "live"):
            requirements = credential_requirements(descriptor, mode)
            self.assertEqual(
                {item["environment_variable"] for item in requirements},
                {
                    f"LONGBRIDGE_{mode.upper()}_APP_KEY",
                    f"LONGBRIDGE_{mode.upper()}_APP_SECRET",
                    f"LONGBRIDGE_{mode.upper()}_ACCESS_TOKEN",
                },
            )
            self.assertTrue(all(item["required"] for item in requirements))

    def test_demo_credentials_are_passed_to_both_native_configs(self) -> None:
        descriptor = resolve_adapter("LONGBRIDGE")
        values = {
            "LONGBRIDGE_DEMO_APP_KEY": "demo-key",
            "LONGBRIDGE_DEMO_APP_SECRET": "demo-secret",
            "LONGBRIDGE_DEMO_ACCESS_TOKEN": "demo-token",
        }
        previous = {name: os.environ.get(name) for name in values}
        os.environ.update(values)
        try:
            expected = {
                "app_key": "demo-key",
                "app_secret": "demo-secret",
                "access_token": "demo-token",
            }
            self.assertEqual(
                credential_options(descriptor, "demo", descriptor.data_config_path),
                expected,
            )
            self.assertEqual(
                credential_options(
                    descriptor, "demo", descriptor.exec_config_path or ""
                ),
                expected,
            )
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_app_key_identifies_the_account_in_both_modes(self) -> None:
        for mode in ("demo", "live"):
            prefix = f"LONGBRIDGE_{mode.upper()}"
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                "ALGOROVER_HOME": directory,
                f"{prefix}_APP_KEY": "account-app-key",
                f"{prefix}_APP_SECRET": "secret-1",
                f"{prefix}_ACCESS_TOKEN": "token-1",
            }):
                record = {"account_type": "CASH"}
                first = build_blueprint(venue="LONGBRIDGE", mode=mode, venue_record=record, markets=[])
                self.assertNotIn("account-app-key", first.venue_account_id)
                # The access token expires and is replaced; the account behind it stays the same.
                os.environ[f"{prefix}_ACCESS_TOKEN"] = "token-2"
                os.environ[f"{prefix}_APP_SECRET"] = "secret-2"
                renewed = build_blueprint(venue="LONGBRIDGE", mode=mode, venue_record=record, markets=[])
                self.assertEqual(first.venue_account_id, renewed.venue_account_id)
                os.environ[f"{prefix}_APP_KEY"] = "other-app-key"
                other = build_blueprint(venue="LONGBRIDGE", mode=mode, venue_record=record, markets=[])
                self.assertNotEqual(first.venue_account_id, other.venue_account_id)

    def test_dashboard_saves_demo_access_token_only_to_local_env(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                os.environ,
                {"ALGOROVER_HOME": directory},
                clear=False,
            ),
        ):
            os.environ.pop("ALGOROVER_ACCOUNT_KEY", None)
            result = save_credentials(
                {
                    "venue": "LONGBRIDGE",
                    "mode": "demo",
                    "values": {
                        "app_key": "test-key",
                        "app_secret": "test-secret",
                        "access_token": "test-token",
                    },
                },
            )

            path = Path(directory) / "accounts" / ACCOUNT / ".env"
            contents = path.read_text(encoding="utf-8")
            self.assertEqual(
                result["saved_fields"], ["access_token", "app_key", "app_secret"]
            )
            from algorover.platform.env_file import read_env
            for value in ("test-key", "test-secret", "test-token"):
                self.assertNotIn(value, contents)
            self.assertEqual(read_env(path), {"LONGBRIDGE_DEMO_APP_KEY": "test-key", "LONGBRIDGE_DEMO_APP_SECRET": "test-secret",
                                              "LONGBRIDGE_DEMO_ACCESS_TOKEN": "test-token"})
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_dashboard_rejects_a_symlink_credential_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside, patch.dict(
            os.environ,
            {"ALGOROVER_HOME": directory},
            clear=False,
        ):
            os.environ.pop("ALGOROVER_ACCOUNT_KEY", None)
            target = Path(outside) / "credentials.env"
            target.write_text("UNCHANGED=1\n", encoding="utf-8")
            link = Path(directory) / "accounts" / ACCOUNT / ".env"
            link.parent.mkdir(parents=True)
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are unavailable")
            with self.assertRaises(OwnerFailure) as refused:
                save_credentials({
                    "venue": "LONGBRIDGE",
                    "mode": "demo",
                    "values": {"app_key": "test-key"},
                })
            self.assertEqual(refused.exception.code, "credential_store_error")
            self.assertEqual(target.read_text(encoding="utf-8"), "UNCHANGED=1\n")
