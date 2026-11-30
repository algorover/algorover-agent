"""Runtime Host lifetime ownership for one local Runtime state root."""

from __future__ import annotations

from contextlib import AbstractContextManager
import json
import os
from pathlib import Path
import secrets
import tempfile

from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.mcp.adapter import ProfileTokens


DEFAULT_HOST_PORT = 0


class HostConnectionAuthority:
    """Persist stable loopback audiences so staged plugins survive Host restart."""

    def __init__(self, state_root: Path, *, port: int = DEFAULT_HOST_PORT) -> None:
        if not 0 <= port <= 65535:
            raise ValueError("Runtime Host port is invalid")
        self.state_root = state_root
        self.port = port
        self.path = state_root / "connection-authority.json"

    def load_or_create(self, *, renew: bool = False) -> ProfileTokens:
        self._prepare_root()
        if self.path.exists() and not renew:
            return self._read()
        if self.path.is_symlink():
            raise ContractError("connection_authority_invalid", "Host authority must not be a symlink")
        tokens = ProfileTokens(_token(), _token())
        value = {
            "schema": "algorover-host-connection-authority-v1",
            "port": self.port,
            "live": tokens.live,
            "live_app": tokens.live_app,
        }
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=self.state_root
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(value, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                temporary.chmod(0o600)
            try:
                os.replace(temporary, self.path)
            except OSError:
                if self.path.exists():
                    return self._read()
                raise
            return tokens
        finally:
            temporary.unlink(missing_ok=True)

    def _prepare_root(self) -> None:
        if self.state_root.exists() and (
            self.state_root.is_symlink() or not self.state_root.is_dir()
        ):
            raise ContractError("plugin_state_invalid", "plugin state root is invalid")
        self.state_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name != "nt":
            self.state_root.chmod(0o700)

    def _read(self) -> ProfileTokens:
        if self.path.is_symlink() or not self.path.is_file():
            raise ContractError("connection_authority_invalid", "Host connection authority is invalid")
        if os.name != "nt" and self.path.stat().st_mode & 0o077:
            raise ContractError("connection_authority_insecure", "Host connection authority is not owner-only")
        try:
            value = json.loads(
                self.path.read_text(encoding="utf-8"),
                parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)),
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ContractError("connection_authority_invalid", "Host connection authority is invalid") from error
        required = {"schema", "port", "live", "live_app"}
        if (
            not isinstance(value, dict)
            or set(value) != required
            or value.get("schema") != "algorover-host-connection-authority-v1"
            or value.get("port") != self.port
        ):
            raise ContractError("connection_authority_invalid", "Host connection authority differs")
        try:
            return ProfileTokens(value["live"], value["live_app"])
        except (TypeError, ValueError) as error:
            raise ContractError("connection_authority_invalid", "Host connection authority differs") from error


class RuntimeHostLock(AbstractContextManager["RuntimeHostLock"]):
    """Hold a non-blocking cross-process lock for the complete Host lifetime."""

    def __init__(self, state_root: Path) -> None:
        self.state_root = state_root
        self.path = state_root / "host.lock"
        self.handle = None
        self.instance_id = secrets.token_urlsafe(18)

    def acquire(self) -> "RuntimeHostLock":
        if self.handle is not None:
            raise ContractError("host_lock_invalid", "Runtime Host lock is already acquired")
        if self.state_root.exists() and (
            self.state_root.is_symlink() or not self.state_root.is_dir()
        ):
            raise ContractError("state_root_invalid", "Runtime state root is not a regular directory")
        self.state_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.path.is_symlink() or (self.path.exists() and not self.path.is_file()):
            raise ContractError("host_lock_invalid", "Runtime Host lock path is invalid")
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(self.path, flags, 0o600)
            self.handle = os.fdopen(descriptor, "r+b", buffering=0)
            self._lock()
            owner = json.dumps(
                {
                    "schema": "algorover-runtime-host-owner-v1",
                    "pid": os.getpid(),
                    "instance_id": self.instance_id,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            self.handle.seek(0)
            self.handle.truncate()
            self.handle.write(owner + b"\n")
            if os.name != "nt":
                os.fchmod(self.handle.fileno(), 0o600)
            os.fsync(self.handle.fileno())
        except OSError as error:
            if self.handle is not None:
                self.handle.close()
                self.handle = None
            raise ContractError(
                "host_already_running",
                "another Runtime Host owns this state root",
            ) from error
        return self

    def _lock(self) -> None:
        assert self.handle is not None
        if os.name == "nt":
            import msvcrt

            self.handle.seek(0)
            if self.handle.read(1) == b"":
                self.handle.write(b"0")
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def close(self) -> None:
        if self.handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None

    def __enter__(self) -> "RuntimeHostLock":
        return self.acquire()

    def __exit__(self, *_: object) -> None:
        self.close()


def _token() -> str:
    return secrets.token_urlsafe(48)
