import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from algorover_core.runtime_operations import OwnerFailure

from algorover.platform.env_file import read_env
from algorover.platform.paths import account_credentials_path, bound_account
from algorover.platform.sealed_values import unseal
from algorover.services.credentials import CredentialsService
from algorover.services.identity import IdentityService
from algorover.inspection import Inspection


class _Adapters:
    """Stands in for the inspection subprocess: a fixed adapter list."""

    def __init__(self, *venues: str) -> None:
        self._adapters = [{"venue": venue, "modes": {mode: [
            {"field": "api_key", "label": "API key", "environment_variable": f"{venue}_{mode.upper()}_API_KEY", "required": True}]
            for mode in ("demo", "live")}} for venue in venues]

    def adapters(self, *, wait=None):
        return self._adapters


class CredentialsServiceTests(unittest.TestCase):
    def test_architect_ax_is_not_listed_and_a_saved_entry_can_only_be_deleted(self) -> None:
        # Not offered (2026-11-14): its adapter is in the wheel, so the adapter scan still reports it.
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), bound_account("a" * 64):
            service = CredentialsService(IdentityService(), _Adapters("ARCHITECT_AX", "BINANCE"))
            path = account_credentials_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("BINANCE_LIVE_API_KEY=k\n", encoding="utf-8")
            self.assertEqual([item["venue"] for item in service.list({})["credentials"]], ["BINANCE"])
            for operation in (service.save, service.test, service.test_unsaved):
                with self.assertRaisesRegex(OwnerFailure, "^credential_venue_unknown$"):
                    operation({"venue": "architect_ax", "mode": "demo", "values": {"api_key": "n"}})
            path.write_text("BINANCE_LIVE_API_KEY=k\nARCHITECT_AX_DEMO_API_KEY=x\n", encoding="utf-8")
            listed = {item["venue"]: item for item in service.list({})["credentials"]}
            self.assertEqual(set(listed), {"ARCHITECT_AX", "BINANCE"})
            self.assertTrue(listed["ARCHITECT_AX"]["delete_only"])
            self.assertEqual(service.delete({"venue": "architect_ax", "mode": "demo"})["deleted_fields"], ["ARCHITECT_AX_DEMO_API_KEY"])
            self.assertEqual([item["venue"] for item in service.list({})["credentials"]], ["BINANCE"])

    def test_saved_values_are_sealed_in_the_file_and_read_back(self) -> None:
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), bound_account("a" * 64):
            service = CredentialsService(IdentityService(), _Adapters("BINANCE", "OKX"))
            path = account_credentials_path()
            # A value an earlier version saved in the clear, next to the account proxy setting.
            path.write_text("OKX_LIVE_API_KEY=old-plain-key\nALGOROVER_PROXY_MODE=direct\n", encoding="utf-8")
            service.save({"venue": "binance", "mode": "live", "values": {"api_key": "new-secret-key"}})
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("new-secret-key", text)
            self.assertNotIn("old-plain-key", text)
            self.assertIn("ALGOROVER_PROXY_MODE=direct", text)
            self.assertEqual(read_env(path), {"OKX_LIVE_API_KEY": "old-plain-key", "ALGOROVER_PROXY_MODE": "direct",
                                              "BINANCE_LIVE_API_KEY": "new-secret-key"})
            key = Path(directory) / "auth" / "credential-key"
            self.assertNotIn(path.parent, key.parents)
            if os.name != "nt":
                self.assertEqual((key.stat().st_mode & 0o777, path.stat().st_mode & 0o777), (0o600, 0o600))
            # Moved under another name, altered, or without the key: the value does not open.
            sealed = next(line for line in text.splitlines() if line.startswith("BINANCE_LIVE_API_KEY=")).split("=", 1)[1]
            self.assertIsNone(unseal("OKX_LIVE_API_KEY", sealed))
            self.assertIsNone(unseal("BINANCE_LIVE_API_KEY", sealed[:-6] + "AAAAAA"))
            key.unlink()
            self.assertEqual(read_env(path), {"ALGOROVER_PROXY_MODE": "direct"})
            listed = {item["venue"]: item for item in service.list({})["credentials"]}
            self.assertFalse(listed["BINANCE"]["modes"]["live"][0]["configured"])

    def test_listing_seals_values_saved_in_the_clear(self) -> None:
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), bound_account("a" * 64):
            service = CredentialsService(IdentityService(), _Adapters("BINANCE"))
            path = account_credentials_path()
            path.write_text("BINANCE_LIVE_API_KEY='plain-key'\n", encoding="utf-8")
            listed = service.list({})["credentials"][0]
            self.assertTrue(listed["modes"]["live"][0]["configured"])
            first = path.read_text(encoding="utf-8")
            self.assertNotIn("plain-key", first)
            self.assertEqual(read_env(path), {"BINANCE_LIVE_API_KEY": "plain-key"})
            service.list({})
            self.assertEqual(path.read_text(encoding="utf-8"), first)  # sealed once, then left alone

