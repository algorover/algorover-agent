import base64
import json
import unittest
from importlib.util import find_spec
from uuid import uuid4


def decode_part(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


@unittest.skipUnless(find_spec("coinbase") is not None, "Coinbase SDK not installed in this target")
class CoinbaseSigningTests(unittest.TestCase):
    def test_observed_gateway_refusals_leave_permissions_unverified(self):
        from algorover.venues.coinbase_intl.credentials import unverified_permission_step
        from algorover.venues.credential_check import classify
        from coinbase.deribit.errors import DeribitAuthError

        # These two formats come from real HTTP and WebSocket rejection responses respectively.
        for message in ("public/auth rejected (HTTP 401): [13004] invalid_credentials",
                        "public/auth rejected: [13004] invalid_credentials"):
            failure = classify("COINBASE_INTL", DeribitAuthError(message))
            self.assertEqual((failure.code, failure.venue_code), ("authentication_failed", "13004"))
            self.assertEqual(unverified_permission_step(failure),
                             {"step": "permissions", "status": "skipped", "code": "authentication_required"})

    def test_form_uses_the_same_complete_key_name_for_save_and_test(self):
        from algorover.services.credentials import CredentialsService
        from algorover_core.runtime_operations import OwnerFailure
        from coinbase.deribit.auth.cdp_jwt import build_cdp_jwt
        from cryptography.hazmat.primitives.asymmetric import ed25519

        name = f"organizations/{uuid4()}/apiKeys/{uuid4()}"
        key = ed25519.Ed25519PrivateKey.generate()
        secret = base64.b64encode(key.private_bytes_raw() + key.public_key().public_bytes_raw()).decode("ascii")
        fields = {"api_key": "COINBASE_INTL_LIVE_API_KEY", "api_secret": "COINBASE_INTL_LIVE_API_SECRET"}
        for require in (False, True):
            values = CredentialsService._values({"values": {"api_key": f" {name}\t", "api_secret": secret}},
                                                 fields, require=require)
            self.assertEqual(values["api_key"], name)
            self.assertTrue(values["api_secret"] == secret)
            header, claims, sig = build_cdp_jwt(values["api_key"], values["api_secret"]).split(".")
            self.assertEqual((json.loads(decode_part(header))["kid"], json.loads(decode_part(claims))["sub"]), (name, name))
            key.public_key().verify(decode_part(sig), f"{header}.{claims}".encode("ascii"))
            with self.assertRaises(OwnerFailure):
                CredentialsService._values({"values": {"api_key": "  "}}, fields, require=require)
        self.assertEqual(CredentialsService._values({"values": {"api_key": ""}}, fields, require=False), {})

    def test_explicit_sdk_auth_refusal_is_distinct_from_a_disconnected_socket(self):
        from coinbase.deribit import DeribitRetailClient, DeribitRetailWSClient
        from coinbase.deribit.errors import DeribitConnectionError, DeribitRPCError
        from nautilus_trader.adapters.coinbase_intl.sdk import permission_refusal

        with self.assertRaises(DeribitRPCError) as denied:
            DeribitRetailClient(api_key=None, api_secret=None).call("private/get_account_summary", {"currency": "USDC"})
        with self.assertRaises(DeribitConnectionError) as lost:
            DeribitRetailWSClient(api_key=None, api_secret=None).call("public/test")
        self.assertTrue(permission_refusal(denied.exception))
        self.assertFalse(permission_refusal(lost.exception))

    def test_sdk_signs_each_supported_cdp_export_with_the_corresponding_public_key(self):
        from coinbase.deribit.auth.cdp_jwt import build_cdp_jwt
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519, utils
        from nautilus_trader.adapters.coinbase_intl.sdk import decoded_secret

        p256 = ec.generate_private_key(ec.SECP256R1())
        ed = ed25519.Ed25519PrivateKey.generate()
        seed = ed.private_bytes_raw()
        pem = serialization.Encoding.PEM
        formats = serialization.PrivateFormat
        cases = [
            (p256, "ES256", p256.private_bytes(pem, formats.TraditionalOpenSSL, serialization.NoEncryption())),
            (ed, "EdDSA", ed.private_bytes(pem, formats.PKCS8, serialization.NoEncryption())),
            (ed, "EdDSA", base64.b64encode(seed)),
            (ed, "EdDSA", base64.b64encode(seed + ed.public_key().public_bytes_raw())),
        ]
        for key, algorithm, raw in cases:
            key_id = str(uuid4())
            secret = decoded_secret(raw.decode("ascii").replace("\n", "\\n"))
            nonces = set()
            for _ in range(2):
                header, payload, signature = build_cdp_jwt(key_id, secret).split(".")
                info, claims = json.loads(decode_part(header)), json.loads(decode_part(payload))
                self.assertEqual((info["kid"], info["alg"], claims["iss"], claims["sub"]),
                                 (key_id, algorithm, "cdp", key_id))
                self.assertNotIn("uri", claims)
                self.assertIn(claims["exp"] - claims["nbf"], (120, 121))
                nonces.add(info["nonce"])
                signed = (header + "." + payload).encode("ascii")
                sig = decode_part(signature)
                if algorithm == "ES256":
                    signature_der = utils.encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
                    key.public_key().verify(signature_der, signed, ec.ECDSA(hashes.SHA256()))
                else:
                    key.public_key().verify(sig, signed)
            self.assertEqual(len(nonces), 2)
