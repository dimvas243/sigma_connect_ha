"""Local credentials for Sigma Cloud diagnostic scripts (never log values)."""
import json
import os
import stat
from getpass import getpass
from pathlib import Path

DEFAULT_FILE = Path(__file__).resolve().parents[1] / ".sigma-cloud-credentials.json"


class CredentialError(Exception):
    """Safe, credential-free error message."""


def add_credentials_argument(parser):
    parser.add_argument("--credentials", type=Path, metavar="FILE",
                        help="Read login from FILE (default: repository .sigma-cloud-credentials.json)")


def read_credentials(path=None):
    """Use a private JSON file, or prompt if the default file does not exist."""
    explicit = path is not None
    path = Path(path) if explicit else DEFAULT_FILE
    try:
        with path.open(encoding="utf-8") as handle:
            if os.name == "posix" and stat.S_IMODE(os.fstat(handle.fileno()).st_mode) & 0o077:
                raise CredentialError("Credentials file must be private (chmod 600).")
            data = json.load(handle)
    except FileNotFoundError:
        if explicit:
            raise CredentialError("Specified credentials file not found.") from None
        return input("Sigma Cloud email: ").strip(), getpass("Sigma Cloud password: ")
    except (OSError, ValueError):
        raise CredentialError("Cannot read credentials file: expected valid JSON.") from None

    if not isinstance(data, dict):
        raise CredentialError("Credentials file must contain email and password strings.")
    email, password = data.get("email"), data.get("password")
    if not isinstance(email, str) or not email.strip() or not isinstance(password, str) or not password:
        raise CredentialError("Credentials file must contain email and password strings.")
    return email.strip(), password
