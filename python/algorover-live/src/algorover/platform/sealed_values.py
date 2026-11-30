"""Values of the credentials file, sealed so the file does not show them.

A sealed value is ``enc:v1:<base64url(nonce | ciphertext | tag)>``. The key is 32 random
bytes in ``<Live state root>/auth/credential-key`` (owner-only), outside the account
directories: an account's credentials file copied or opened on its own shows no key.
Any program running as the same user can read the key file and open the values; this
does not protect against one.

Standard library only (a standby engine loads this through ``read_env``): the keystream is
HMAC-SHA256 over ``nonce | counter``, and the tag is HMAC-SHA256 over the variable name,
nonce and ciphertext, so a value moved to another name or altered does not open.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import tempfile

from algorover.platform.paths import state_root

PREFIX = "enc:v1:"
KEY_FILE = "credential-key"
_KEY_BYTES = 32
_NONCE_BYTES = 16
_TAG_BYTES = 16


def is_sealed(text: str) -> bool:
    return text.startswith(PREFIX)


def seal(name: str, value: str) -> str:
    """``value`` sealed for the variable ``name``; creates the key on first use."""
    encryption, authentication = _subkeys(_key(create=True))
    nonce = secrets.token_bytes(_NONCE_BYTES)
    ciphertext = _xor(value.encode("utf-8"), encryption, nonce)
    tag = _tag(authentication, name, nonce, ciphertext)
    return PREFIX + base64.urlsafe_b64encode(nonce + ciphertext + tag).decode("ascii")


def unseal(name: str, text: str) -> str | None:
    """The value sealed in ``text`` for ``name``; None when it does not open (no key, another
    key, another name, or altered text)."""
    try:
        raw = base64.urlsafe_b64decode(text.removeprefix(PREFIX).encode("ascii"))
    except (ValueError, binascii.Error):
        return None
    key = _key(create=False)
    if key is None or len(raw) < _NONCE_BYTES + _TAG_BYTES:
        return None
    encryption, authentication = _subkeys(key)
    nonce, ciphertext, tag = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:-_TAG_BYTES], raw[-_TAG_BYTES:]
    if not hmac.compare_digest(tag, _tag(authentication, name, nonce, ciphertext)):
        return None
    try:
        return _xor(ciphertext, encryption, nonce).decode("utf-8")
    except UnicodeDecodeError:
        return None


def _key_path() -> Path:
    return state_root() / "auth" / KEY_FILE


def _key(*, create: bool) -> bytes | None:
    path = _key_path()
    key = _read_key(path)
    if key is not None or not create:
        return key
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Written in full to a temporary file, then linked into place: a reader never sees a partial
    # key, and of two processes creating it at once both end up with the one that was linked first.
    descriptor, temporary = tempfile.mkstemp(prefix=f".{KEY_FILE}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            if os.name != "nt":
                os.fchmod(handle.fileno(), 0o600)
            handle.write(secrets.token_bytes(_KEY_BYTES).hex() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        Path(temporary).unlink(missing_ok=True)
    key = _read_key(path)
    if key is None:
        raise OSError(f"credential key unreadable: {path}")
    return key


def _read_key(path: Path) -> bytes | None:
    try:
        key = bytes.fromhex(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return key if len(key) == _KEY_BYTES else None


def _subkeys(key: bytes) -> tuple[bytes, bytes]:
    return (hmac.new(key, b"algorover credential encryption", hashlib.sha256).digest(),
            hmac.new(key, b"algorover credential authentication", hashlib.sha256).digest())


def _xor(data: bytes, key: bytes, nonce: bytes) -> bytes:
    stream = bytearray()
    counter = 0
    while len(stream) < len(data):
        stream += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(left ^ right for left, right in zip(data, stream))


def _tag(key: bytes, name: str, nonce: bytes, ciphertext: bytes) -> bytes:
    material = len(name.encode("utf-8")).to_bytes(4, "big") + name.encode("utf-8") + nonce + ciphertext
    return hmac.new(key, material, hashlib.sha256).digest()[:_TAG_BYTES]
