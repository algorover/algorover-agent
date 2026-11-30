from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from algorover.identity import facade as auth
from algorover.identity import token_files as identity_token_files


class WindowsSidTests(unittest.TestCase):
    def setUp(self) -> None:
        identity_token_files._windows_sid.cache_clear()

    def tearDown(self) -> None:
        identity_token_files._windows_sid.cache_clear()

    def test_oem_username_still_yields_sid(self) -> None:
        """GBK byte 0xd5 is a lead byte in a Chinese account name."""
        payload = b'"desktop\\' + "张".encode("gbk") + b'","S-1-5-21-3196379906-2855396498-3525148474-1001"\r\n'
        self.assertIn(b"\xd5", payload)
        completed = subprocess.CompletedProcess(args=["whoami"], returncode=0, stdout=payload, stderr=b"")
        with patch("algorover.identity.token_files.subprocess.run", return_value=completed) as run:
            self.assertEqual(identity_token_files._windows_sid(), "S-1-5-21-3196379906-2855396498-3525148474-1001")
        self.assertFalse(run.call_args.kwargs.get("text", False))
        self.assertIsNone(run.call_args.kwargs.get("encoding"))

    def test_utf8_username_still_yields_sid(self) -> None:
        payload = '"desktop\\用户","S-1-5-21-9"\r\n'.encode("utf-8")
        completed = subprocess.CompletedProcess(args=["whoami"], returncode=0, stdout=payload, stderr=b"")
        with patch("algorover.identity.token_files.subprocess.run", return_value=completed):
            self.assertEqual(identity_token_files._windows_sid(), "S-1-5-21-9")

    def test_missing_stdout_does_not_reach_the_matcher(self) -> None:
        for stdout in (None, b"", b"   \r\n"):
            identity_token_files._windows_sid.cache_clear()
            completed = subprocess.CompletedProcess(args=["whoami"], returncode=0, stdout=stdout, stderr=b"")
            with self.subTest(stdout=stdout), patch("algorover.identity.token_files.subprocess.run", return_value=completed):
                with self.assertRaises(auth.AuthError) as caught:
                    identity_token_files._windows_sid()
            self.assertEqual(caught.exception.code, "CREDENTIAL_STORE_ERROR")
            self.assertEqual(caught.exception.stage, "windows_sid")

    def test_whoami_failure_stays_a_credential_store_error(self) -> None:
        with patch(
            "algorover.identity.token_files.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["whoami"]),
        ):
            with self.assertRaises(auth.AuthError) as caught:
                identity_token_files._windows_sid()
        self.assertEqual(caught.exception.stage, "windows_sid")
