"""The host's credential files: `<host home>/credentials/<NAME>`, read once at start.

Design: docs/decisions/runtime/hosts/2026-12-18-credential-files.md. Only the host reads the
directory, and it translates each credential for the children it launches; nothing else receives
one.
"""

from __future__ import annotations

import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from base.lm.harness.claude import OAUTH_TOKEN_ENV
from base.lm.providers.registry import chat_provider_key_envs

from .config import read_private_file

CREDENTIALS_DIRECTORY = "credentials"
MAX_CREDENTIAL_BYTES = 4096

# The closed set of credential names: the Claude Code token and the key variable of every built-in
# chat provider, read from their static declarations (no home, no catalog build).
CREDENTIAL_NAMES = frozenset({OAUTH_TOKEN_ENV, *chat_provider_key_envs()})


# meiva:note
# The credentials the host read at start, by variable name.
#
# The mapping is a read-only view and `repr` shows names only, so a log line or a traceback never
# carries a value.
@dataclass(frozen=True, slots=True)
class HostCredentials:
    secrets: Mapping[str, str] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "secrets", MappingProxyType(dict(self.secrets)))

    def __repr__(self) -> str:
        return f"HostCredentials(names={sorted(self.secrets)})"

    def oauth_token(self) -> str | None:
        """The Claude Code subscription token, delivered to a Claude Code CLI child."""
        return self.secrets.get(OAUTH_TOKEN_ENV)

    def provider_keys(self) -> dict[str, str]:
        """The provider API keys, delivered as the model credential of a Native agent that takes
        its credential from the runner."""
        return {name: value for name, value in self.secrets.items() if name != OAUTH_TOKEN_ENV}


NO_CREDENTIALS = HostCredentials({})


def read_host_credentials(
    home: Path, *, uid: int, launch_environ: Mapping[str, str]
) -> HostCredentials:
    """Read `<home>/credentials/`, or refuse with an error that names the file or variable.

    A missing directory means no credentials. The host refuses to start when the directory is not
    a real 0700 directory of `uid`, when a file has a name outside `CREDENTIAL_NAMES`, is not a
    regular 0600 file of `uid` (no symlink), is empty or over 4 KiB, or holds a newline other
    than one trailing `\\n`, or when a credential has a file and is also named in
    `launch_environ`. A credential named only in the launch environment is left to its existing
    path.

    `home` is the resolved host home.
    """
    directory = home / CREDENTIALS_DIRECTORY
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return NO_CREDENTIALS
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(
            f"the credentials path must be a directory, not a link or file: {directory}"
        )
    if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError(
            f"the credentials directory must be mode 0700 and owned by the host user: {directory}"
        )
    secrets: dict[str, str] = {}
    for path in sorted(directory.iterdir()):
        if path.name not in CREDENTIAL_NAMES:
            raise ValueError(
                f"unknown credential file {path}: the names are {sorted(CREDENTIAL_NAMES)}"
            )
        raw = read_private_file(
            path, home=home, max_bytes=MAX_CREDENTIAL_BYTES, owner_uid=uid, exact_mode=0o600
        )
        secrets[path.name] = _value(path, raw)
        if path.name in launch_environ:
            raise ValueError(
                f"credential {path.name} has a file ({path}) and is also in the host's launch "
                "environment; keep one source"
            )
    return HostCredentials(secrets)


def _value(path: Path, raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"credential file is not UTF-8 text: {path}") from None
    value = text.removesuffix("\n")
    if not value:
        raise ValueError(f"credential file is empty: {path}")
    if any(character in value for character in "\n\r\0"):
        raise ValueError(
            f"credential file must hold one line (a value and one trailing newline): {path}"
        )
    return value
