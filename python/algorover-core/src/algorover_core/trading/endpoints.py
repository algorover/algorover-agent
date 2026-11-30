"""Local endpoints and the shared authentication token (docs/architecture/design/05 section 4.1).

Sockets never live under the state root: macOS limits Unix socket paths to 104 bytes.
Every name carries the environment so production and Local on one machine never
connect to each other's trading service. Linux keeps the Unix socket unless
``socket(AF_UNIX)`` itself returns EPERM; then the listener binds ``127.0.0.1`` and
publishes the port under the state root.
"""

from __future__ import annotations

from collections.abc import Callable
import errno
import getpass
import hashlib
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile

from algorover_core.trading.accounts import account_directory
from algorover_core.trading.protocol import ENVIRONMENTS

_UNIX_PATH_LIMIT = 100  # leave headroom below the 104-byte macOS limit
TOKEN_BYTES = 32


def _user_hash() -> str:
    identity = f"{os.environ.get('USERDOMAIN', '')}\\{getpass.getuser()}" if os.name == "nt" else str(os.getuid())
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]


def _check_environment(environment: str) -> None:
    if environment not in ENVIRONMENTS:
        raise ValueError(f"unknown environment {environment!r}")


def socket_directory(environment: str) -> Path:
    """Private per-user directory for Unix sockets (POSIX only)."""
    _check_environment(environment)
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    runtime_root = Path(runtime_dir) if runtime_dir and Path(runtime_dir).is_dir() else None
    base = runtime_root / "algorover" if runtime_root is not None else \
        Path(tempfile.gettempdir()) / f"algorover-{_user_hash()}"
    directory = base / environment
    if len(str(directory)) + len("/engine-000000000000.sock") > _UNIX_PATH_LIMIT:
        name = f"algorover-{_user_hash()}"
        if runtime_root is not None:
            # The long-path fallback must still keep the isolation of an explicit XDG root and
            # must not overwrite the socket of the same user's default service.
            digest = hashlib.sha256(os.fsencode(runtime_root.resolve())).hexdigest()[:16]
            name += f"-xdg-{digest}"
        directory = Path("/tmp") / name / environment
    return directory


def ensure_private_directory(directory: Path) -> Path:
    """Create ``directory`` (0700, owned by us); refuse symlinks and foreign owners."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for path in (directory.parent, directory):
        if path.is_symlink():
            raise PermissionError(f"refusing symlinked endpoint directory {path}")
    stat = directory.stat()
    if os.name != "nt":
        if stat.st_uid != os.getuid():
            raise PermissionError(f"endpoint directory {directory} is owned by another user")
        directory.chmod(0o700)
    return directory


def _require_state_root(state_root: Path | None) -> Path:
    if state_root is None:
        raise ValueError("tcp transport needs the state root")
    return state_root


def supervisor_address(environment: str, state_root: Path | None = None) -> str:
    _check_environment(environment)
    if transport_family() == "AF_INET":
        return str(supervisor_port_path(_require_state_root(state_root)))
    if os.name == "nt":
        return rf"\\.\pipe\algorover-{environment}-{_user_hash()}-tradingd"
    return str(socket_directory(environment) / "tradingd.sock")


def engine_address(environment: str, trading_account_key: str, state_root: Path | None = None) -> str:
    _check_environment(environment)
    if transport_family() == "AF_INET":
        return str(engine_port_path(_require_state_root(state_root), trading_account_key))
    short = trading_account_key.removeprefix("ta_")[:12]
    if os.name == "nt":
        return rf"\\.\pipe\algorover-{environment}-{_user_hash()}-engine-{short}"
    return str(socket_directory(environment) / f"engine-{short}.sock")


def _probe_unix_socket() -> None:
    """Create an ``AF_UNIX`` socket and close it. A refusal happens before ``bind``."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.close()


def select_transport_family(platform: str, unix_probe: Callable[[], None]) -> str:
    """Named pipe on Windows, Unix socket on macOS, and on Linux unless ``socket(AF_UNIX)`` returns EPERM.

    Only that errno selects TCP. A later ``bind`` failure (a directory that cannot hold a socket
    file, a path that is not a socket) stays an error. ``unix_probe`` is not called on other platforms.
    """
    if platform == "win32":
        return "AF_PIPE"
    if platform != "linux":
        return "AF_UNIX"
    try:
        unix_probe()
    except OSError as error:
        if error.errno == errno.EPERM:
            return "AF_INET"
        raise
    return "AF_UNIX"


_family: str | None = None


def transport_family() -> str:
    """The family this process uses. The Linux probe is cached: the restriction does not change."""
    global _family
    if _family is None:
        _family = select_transport_family(sys.platform, _probe_unix_socket)
    return _family


def supervisor_port_path(state_root: Path) -> Path:
    """Where the supervisor publishes ``127.0.0.1``'s port when Unix sockets are refused."""
    return state_root / "tradingd" / "tcp-port"


def engine_port_path(state_root: Path, trading_account_key: str) -> Path:
    return account_directory(state_root, trading_account_key) / "tcp-port"


def publish_tcp_port(path: Path, port: int) -> None:
    """Atomically publish ``port`` (0600). The parent directory is 0700 and must be ours."""
    if path.is_symlink():
        raise PermissionError(f"refusing symlinked tcp port file {path}")
    directory = path.parent
    if directory.is_symlink():
        raise PermissionError(f"refusing symlinked endpoint directory {directory}")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        if directory.stat().st_uid != os.getuid():
            raise PermissionError(f"endpoint directory {directory} is owned by another user")
        directory.chmod(0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, f"{port}\n".encode("ascii"))
    except BaseException:
        os.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise
    os.close(descriptor)
    os.replace(temporary, path)
    if os.name != "nt":
        os.chmod(path, 0o600)


def read_tcp_port(path: Path) -> int:
    """The port in ``path``. A symlink is not followed."""
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError("trading tcp port file is missing")
    text = path.read_text(encoding="ascii").strip()
    if not text.isdigit():
        raise OSError("trading tcp port file is malformed")
    port = int(text)
    if not 1 <= port <= 65535:
        raise OSError("trading tcp port file is malformed")
    return port


def remove_tcp_port(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()


def token_path(state_root: Path) -> Path:
    return state_root / "tradingd" / "auth-token"


def ensure_auth_token(state_root: Path) -> bytes:
    """Create the token on first use (trading service side); 0600 on POSIX."""
    path = token_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise PermissionError("refusing symlinked auth token")
    if not path.exists():
        value = secrets.token_hex(TOKEN_BYTES).encode("ascii")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(descriptor, value)
        except BaseException:
            os.close(descriptor)
            path.unlink(missing_ok=True)
            raise
        os.close(descriptor)
    return read_auth_token(state_root)


def read_auth_token(state_root: Path) -> bytes:
    path = token_path(state_root)
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError("trading service auth token is missing")
    value = path.read_bytes().strip()
    if len(value) != TOKEN_BYTES * 2:
        raise PermissionError("trading service auth token is malformed")
    return value
