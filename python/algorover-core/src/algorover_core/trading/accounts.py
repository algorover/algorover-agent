"""Trading account identity (docs/architecture/design/03 section 4.1).

``account_ref`` identifies an AlgoRover (Marketplace) user, not an exchange account.
The unit of trading isolation is environment x user x venue x mode; the actual
exchange account behind the credentials is bound separately (``venue_account_id``).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat

from algorover_core.trading.protocol import ENVIRONMENTS

LOGGER = logging.getLogger("algorover.trading.accounts")
# The trading modes of an account. Logic compares against these names; tables keyed by mode spell the text.
DEMO = "demo"
LIVE = "live"
MODES = (DEMO, LIVE)
_ACCOUNT_REF = re.compile(r"^[0-9a-f]{64}$")
_VENUE = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")


def trading_account_key(environment: str, account_ref: str, venue: str, mode: str) -> str:
    if environment not in ENVIRONMENTS:
        raise ValueError(f"unknown environment {environment!r}")
    if not _ACCOUNT_REF.fullmatch(account_ref):
        raise ValueError("account_ref must be 64 lowercase hex characters")
    if not _VENUE.fullmatch(venue):
        raise ValueError(f"invalid venue {venue!r}")
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}")
    material = "\0".join((environment, account_ref, venue, mode)).encode("ascii")
    return "ta_" + hashlib.sha256(material).hexdigest()[:32]


def key_fingerprint(api_key: str) -> str:
    """Fallback ``venue_account_id`` when an adapter cannot report the account identity."""
    if not api_key:
        raise ValueError("api key is empty")
    return "key:" + hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


# -- on-disk layout of the trading service (docs/architecture/design/13 section 4) ------------

ACCOUNT_FILE = "account.json"


@dataclass(frozen=True)
class AccountIdentity:
    environment: str
    account_ref: str
    venue: str
    mode: str

    @property
    def key(self) -> str:
        return trading_account_key(self.environment, self.account_ref, self.venue, self.mode)

    def to_dict(self) -> dict[str, str]:
        return {"environment": self.environment, "account_ref": self.account_ref, "venue": self.venue,
                "mode": self.mode, "trading_account_key": self.key}


def service_directory(state_root: Path) -> Path:
    return state_root / "tradingd"


def account_directory(state_root: Path, key: str) -> Path:
    return service_directory(state_root) / "accounts" / key


def upgrade_hold_path(state_root: Path) -> Path:
    """Present between an upgrade's drain and ``service.resume_after_upgrade`` (11 section 3)."""
    return service_directory(state_root) / "upgrade-hold"


def secure_service_directories(state_root: Path) -> None:
    """Create ``tradingd/`` and ``tradingd/accounts/`` (0700); take group and other write access off existing ones.

    ``mkdir(parents=True, mode=0o700)`` applies the mode to the last directory only, so with a
    002 umask (Ubuntu's default for an ordinary user) earlier versions created ``accounts/``
    0775. A journal migration refuses to write its backup below a directory others can write
    (06 section 6) and the engine of every account then failed to start after an upgrade.
    Only these two directories are changed: the state root and everything above it are the user's.
    """
    service = service_directory(state_root)
    service.mkdir(parents=True, exist_ok=True, mode=0o700)
    accounts = service / "accounts"
    accounts.mkdir(exist_ok=True, mode=0o700)
    if os.name == "nt":
        return
    for directory in (service, accounts):
        try:
            info = directory.lstat()  # a link is the user's arrangement: its target is not ours to change
            mode = stat.S_IMODE(info.st_mode)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or not mode & 0o022
                    or mode & stat.S_ISVTX):
                continue
            directory.chmod(mode & ~0o022)
        except OSError:
            continue  # unchanged: the journal's own check names the problem when a migration needs a backup
        LOGGER.warning("removed group and other write access from a trading service directory",
                       extra={"event": "trading.directory.secured",
                              "params": {"directory": directory.name, "mode": f"{mode:04o}"}})


def write_account_identity(state_root: Path, identity: AccountIdentity) -> Path:
    """Create the account directory on first use (the supervisor does this before it starts the engine)."""
    secure_service_directories(state_root)
    directory = account_directory(state_root, identity.key)
    directory.mkdir(exist_ok=True, mode=0o700)
    path = directory / ACCOUNT_FILE
    if not path.exists():
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(identity.to_dict(), sort_keys=True), encoding="utf-8")
        temporary.replace(path)
    return directory


def read_account_identity(state_root: Path, key: str) -> AccountIdentity:
    value = json.loads((account_directory(state_root, key) / ACCOUNT_FILE).read_text(encoding="utf-8"))
    identity = AccountIdentity(value["environment"], value["account_ref"], value["venue"], value["mode"])
    if identity.key != key:
        raise ValueError("account identity does not match its directory")
    return identity


def list_accounts(state_root: Path, environment: str) -> list[AccountIdentity]:
    """Every trading account of ``environment`` that has been used on this machine."""
    root = service_directory(state_root) / "accounts"
    found = []
    for directory in sorted(root.glob("ta_*")) if root.is_dir() else ():
        try:
            identity = read_account_identity(state_root, directory.name)
        except (OSError, ValueError, KeyError):
            continue
        if identity.environment == environment:
            found.append(identity)
    return found
