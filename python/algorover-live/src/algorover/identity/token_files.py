"""The sign-in token files of this computer: their directory, lock, permissions (Windows ACL), and atomic reads and writes."""

from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
from threading import Lock
import time
from typing import Any
from algorover.platform.file_lock import FileLock
from algorover.platform.process import no_window_flags
from algorover.platform.paths import state_root
from algorover.identity.errors import AuthError
from algorover.identity import credential_store


LOGGER = logging.getLogger("algorover.auth")


_WINDOWS_ACL_LOCK = Lock()


_WINDOWS_ACL_FINGERPRINTS: dict[tuple[str, bool], tuple[int, int, int, int, int]] = {}


def _credential_store_error(stage: str, exc: BaseException | None = None) -> AuthError:
    return credential_store.credential_store_error(stage, exc)


def _auth_dir() -> Path:
    requested_root = state_root().expanduser().absolute()
    _validate_requested_chain(requested_root)
    # Canonicalize platform aliases such as macOS /var -> /private/var, while
    # still rejecting a user-controlled state root that is itself a link.
    root = requested_root.resolve(strict=False)
    path = root / "auth"
    if path.exists() and _is_reparse(path):
        raise AuthError("CREDENTIAL_STORE_ERROR")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.chmod(0o700)
        if stat.S_IMODE(path.stat().st_mode) != 0o700 or path.stat().st_uid != os.getuid():
            raise AuthError("CREDENTIAL_STORE_ERROR")
    else:
        _secure_windows_acl_once(path, directory=True, stage="auth_dir_acl")
    return path


def _paths() -> tuple[Path, Path]:
    root = _auth_dir()
    return root / "credentials.json", root / "auth.lock"


def _is_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _validate_requested_chain(path: Path) -> None:
    """Reject user-controlled links in every existing component of a state path."""
    macos_aliases = {Path("/tmp"), Path("/var"), Path("/etc")} if sys.platform == "darwin" else set()
    for component in [*reversed(path.parents), path]:
        if not component.exists() and not component.is_symlink():
            continue
        if _is_reparse(component) and component not in macos_aliases:
            raise AuthError("CREDENTIAL_STORE_ERROR")


def _decode_windows_command_output(data: bytes | str | None) -> str:
    """Decode stdout from a Windows console command such as ``whoami``.

    The child writes the OEM code page. ``text=True`` under UTF-8 mode decodes
    that stream in the reader thread; a non-UTF-8 username (for example GBK
    byte ``0xd5``) raises there, the thread exits before appending, and
    ``stdout`` comes back as ``None``.
    """
    if not data:
        return ""
    if isinstance(data, str):
        return data
    for encoding in ("utf-8", "oem", "mbcs"):
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


@lru_cache(maxsize=1)
def _windows_sid() -> str:
    try:
        result = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            timeout=5,
            check=True,
            creationflags=no_window_flags(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _credential_store_error("windows_sid", exc) from exc
    stdout = _decode_windows_command_output(result.stdout)
    if not stdout.strip():
        raise _credential_store_error("windows_sid")
    match = __import__("re").search(r"S-1-[0-9-]+", stdout)
    if not match:
        raise _credential_store_error("windows_sid")
    return match.group(0)


def _secure_windows_acl(path: Path, *, directory: bool, stage: str = "windows_acl") -> None:
    if os.name != "nt":
        return
    sid = _windows_sid()
    grant = f"*{sid}:{'(OI)(CI)' if directory else ''}(F)"
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", grant], capture_output=True, timeout=10, check=True, creationflags=no_window_flags())
    except (OSError, subprocess.SubprocessError) as exc:
        raise _credential_store_error(f"{stage}_apply", exc) from exc
    try:
        subprocess.run(["icacls", str(path), "/verify"], capture_output=True, timeout=10, check=True, creationflags=no_window_flags())
    except (OSError, subprocess.SubprocessError) as exc:
        raise _credential_store_error(f"{stage}_verify", exc) from exc


def _secure_windows_acl_once(path: Path, *, directory: bool, stage: str) -> None:
    if os.name != "nt":
        return
    key = (str(path.absolute()), directory)
    with _WINDOWS_ACL_LOCK:
        try:
            info = path.stat()
        except OSError as exc:
            raise _credential_store_error(f"{stage}_stat", exc) from exc
        fingerprint = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if _WINDOWS_ACL_FINGERPRINTS.get(key) == fingerprint:
            return
        _secure_windows_acl(path, directory=directory, stage=stage)
        try:
            info = path.stat()
        except OSError as exc:
            raise _credential_store_error(f"{stage}_stat", exc) from exc
        _WINDOWS_ACL_FINGERPRINTS[key] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _validate_file(path: Path, *, acl_stage: str = "credential_acl") -> None:
    if not path.exists():
        return
    if _is_reparse(path) or not path.is_file():
        raise AuthError("CREDENTIAL_STORE_ERROR")
    if os.name != "nt" and (path.stat().st_uid != os.getuid() or stat.S_IMODE(path.stat().st_mode) != 0o600):
        raise AuthError("CREDENTIAL_STORE_ERROR")
    if os.name == "nt":
        _secure_windows_acl_once(path, directory=False, stage=acl_stage)


@contextmanager
def _credential_lock():
    _, lock_path = _paths()
    if not lock_path.exists():
        try:
            descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
            if os.name == "nt":
                _secure_windows_acl_once(lock_path, directory=False, stage="lock_acl")
        except FileExistsError:
            pass
    _validate_file(lock_path, acl_stage="lock_acl")
    with FileLock(str(lock_path)):
        if os.name != "nt" and lock_path.exists():
            lock_path.chmod(0o600)
        _validate_file(lock_path, acl_stage="lock_acl")
        yield
        _validate_file(lock_path, acl_stage="lock_acl")


def _read_unlocked() -> dict[str, Any] | None:
    """The saved session: both tokens and the account, all from ``credentials.json`` (ADR 0037).

    A record without its refresh token was saved by a release that kept that token in the system
    keyring. The keyring is no longer read, so such a record cannot be renewed: it is removed and
    the user signs in again.
    """
    path, _ = _paths()
    _validate_file(path)
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuthError("CREDENTIALS_INVALID") from exc
    if not isinstance(value, dict):
        raise AuthError("CREDENTIALS_INVALID")
    refresh = value.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        path.unlink(missing_ok=True)
        LOGGER.warning("saved session has no refresh token in the credential file; sign-in is required",
                       extra={"event": "auth.credentials.retired", "result": "sign_in_required",
                              "params": {"storage": str(value.get("storage"))[:16]}})
        return None
    return value


def _read_metadata_unlocked() -> dict[str, Any] | None:
    """Read validated account metadata without returning a refresh token."""
    value = _read_unlocked()
    if value is None:
        return None
    return {key: item for key, item in value.items() if key != "refresh_token"}


def _atomic_json(path: Path, value: dict[str, Any] | list[Any]) -> None:
    temporary = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    if temporary.exists() or temporary.is_symlink():
        raise AuthError("CREDENTIAL_STORE_ERROR")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        if os.name == "nt":
            try:
                _secure_windows_acl(temporary, directory=False, stage="credential_acl")
            except Exception:
                os.close(descriptor)
                raise
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        _validate_file(path)
        os.replace(temporary, path)
        if os.name != "nt":
            path.chmod(0o600)
        else:
            _secure_windows_acl_once(path, directory=False, stage="credential_acl")
        if os.name != "nt":
            directory_descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def _save_unlocked(path: Path, tokens: dict[str, Any], user: dict[str, Any] | None = None,
                   *, login_id: str | None = None) -> None:
    """Write the session to ``credentials.json`` (owner-only; ADR 0037): both tokens and the account."""
    previous: dict[str, Any] | None = None
    _validate_file(path)
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            previous = loaded if isinstance(loaded, dict) else None
        except (OSError, json.JSONDecodeError):
            previous = None
    record = {"access_token": tokens["access_token"], "access_expires_at": time.time() + int(tokens["expires_in"]),
              "refresh_token": tokens["refresh_token"], "session_expires_at": tokens["session_expires_at"], "user": user}
    durable_login_id = login_id or tokens.get("login_id") or (previous or {}).get("login_id")
    if isinstance(durable_login_id, str) and durable_login_id:
        record["login_id"] = durable_login_id
    try:
        _atomic_json(path, record)
    except AuthError:
        raise
    except Exception as exc:
        raise _credential_store_error("metadata_replace", exc) from exc


def _clear_unlocked(path: Path) -> None:
    path.unlink(missing_ok=True)
