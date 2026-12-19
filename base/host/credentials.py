# meiva:note
# The host's one credentials file: 0600, owned by the host user, named by `host.json`.
#
# The file holds `NAME=value` lines in the consumers' own vocabulary. The allowed names live in
# `base/host/env/credential_contract.py` (`CREDENTIAL_NAMES`, re-exported here) so strict
# consumers can import the pure allowlist; an unknown name fails fast. The accepted syntax
# is exact:
#   - UTF-8 text without a byte-order mark (BOM).
#   - One `NAME=value` per line; blank lines and lines whose first non-whitespace character is
#     `#` are ignored.
#   - Leading and trailing whitespace around the line, name and value is stripped; CRLF is
#     accepted.
#   - `NAME` must be in `CREDENTIAL_NAMES`, and a name appears at most once.
#   - The value is written raw: it is non-empty, contains no NUL or carriage return, is not
#     wrapped in matching single or double quotes, and contains no ` #`. Quotes and inline
#     comments are not supported; `export`, interpolation and trailing-comment parsing are
#     refused rather than guessed at.
# Errors report `path:line` and the kind of error only. No part of a malformed or unknown line,
# and no credential value, ever appears in an error or a repr.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Final

from pydantic import TypeAdapter

from base.host.env.credential_contract import CREDENTIAL_NAMES as CREDENTIAL_NAMES
from base.paths.host_home import host_home

MAX_CREDENTIAL_FILE_BYTES: Final = 64 * 1024
_JSON_OBJECT = TypeAdapter(dict[str, object])


# meiva:note
# The credentials read from one file, by name. A read-only view whose `repr` shows names only,
# so a log line or traceback never carries a value.
@dataclass(frozen=True, slots=True)
class HostCredentials:
    secrets: Mapping[str, str] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "secrets", MappingProxyType(dict(self.secrets)))

    def __repr__(self) -> str:
        return f"HostCredentials(names={sorted(self.secrets)})"

    def get(self, name: str) -> str | None:
        return self.secrets.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.secrets))

    def delivered(self) -> Mapping[str, str]:
        """The credentials the host may hand to a provider or child process."""
        return dict(self.secrets)


NO_CREDENTIALS: Final = HostCredentials({})


# meiva:note
# `host.json`'s `credentials_file`: a path relative to the host home, with no parent traversal.
def relative_credentials_path(relative: Path) -> Path:
    if (
        not relative.parts
        or relative.is_absolute()
        or ".." in relative.parts
        or relative.parts[0] in {".", "~"}
    ):
        raise ValueError("host.json credentials_file must be a relative path within the host home")
    return relative


# meiva:note
# Read the credentials file named by `host.json`, relative to `home`. A host with no
# `credentials_file` has no credentials; a named file that is missing or invalid is refused.
# The inside-home containment check resolves the path before opening; the security boundary
# against the final component is the fd-based check in `read_credentials_file` (`O_NOFOLLOW`
# plus `fstat` regular-file/0600/owner). An intermediate directory symlink swapped between the
# containment check and the open is a best-effort race under a writable host home, not a
# privilege boundary.
def read_host_credentials(home: Path, relative: Path | None, *, uid: int) -> HostCredentials:
    if relative is None:
        return NO_CREDENTIALS
    path = home / relative_credentials_path(relative)
    resolved_home = home.resolve()
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ValueError(f"credentials file named by host.json does not exist: {path}") from None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"credentials file must not be a symlink: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"credentials file must be a regular file: {path}")
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise ValueError(f"credentials file cannot be resolved: {path}") from None
    if not resolved.is_relative_to(resolved_home):
        raise ValueError(f"credentials file must stay inside the host home: {path}")
    return read_credentials_file(path, uid=uid)


# meiva:note
# Read one credentials file at an explicit path. The file is 0600, owned by `uid`, and a
# regular file (not a symlink); parsing accepts only `NAME=value` lines whose name is in
# `CREDENTIAL_NAMES`. Errors name the file, line and variable, never a value.
def read_credentials_file(path: Path, *, uid: int) -> HostCredentials:
    if not path.is_absolute():
        raise ValueError(f"credentials file path must be absolute: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ValueError(f"credentials file does not exist: {path}") from None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"credentials file must not be a symlink: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"credentials file must be a regular file: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError(f"credentials file must be a regular file: {path}")
        if stat.S_IMODE(opened.st_mode) != 0o600:
            raise ValueError(f"credentials file must have mode 0600: {path}")
        if opened.st_uid != uid:
            raise ValueError(f"credentials file must be owned by the host user: {path}")
        raw = handle.read(MAX_CREDENTIAL_FILE_BYTES + 1)
    if len(raw) > MAX_CREDENTIAL_FILE_BYTES:
        raise ValueError(f"credentials file is too large: {path}")
    return HostCredentials(_parse_credentials(path, raw))


def _parse_credentials(path: Path, raw: bytes) -> dict[str, str]:
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError(
            f"{path}:1: UTF-8 byte-order mark (BOM) is not supported; "
            "write the file as UTF-8 without a BOM"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"credentials file is not UTF-8 text: {path}") from None
    secrets: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        name, value = _parse_credential_line(path, line_number, line)
        if name in secrets:
            raise ValueError(f"{path}:{line_number}: duplicate credential {name}")
        secrets[name] = value
    return secrets


def _parse_credential_line(path: Path, line_number: int, line: str) -> tuple[str, str]:
    if "=" not in line:
        raise ValueError(f"{path}:{line_number}: expected NAME=value")
    name, _, value = line.partition("=")
    name, value = name.strip(), value.strip()
    if name not in CREDENTIAL_NAMES:
        raise ValueError(f"{path}:{line_number}: unknown credential name")
    if (len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}) or " #" in value:
        raise ValueError(
            f"{path}:{line_number}: credential {name}: quotes/inline comments are not "
            "supported; write the raw value"
        )
    if not value:
        raise ValueError(f"{path}:{line_number}: credential {name} has an empty value")
    if any(character in value for character in "\0\r"):
        raise ValueError(f"{path}:{line_number}: credential {name} carries a control character")
    return name, value


# meiva:note
# A lazy source of the credentials named by the host home's `host.json`. SDK and exec processes
# resolve it only when a consumer first asks for a provider or web key, so importing `meiva` or
# loading plugins in a checkout without a host home never reads a credential file. An explicit
# `host.json` that names a missing or invalid credentials file fails at that first read; no
# `host.json` in the host home means there is no credential source for this process.
class CredentialSource:
    """The credentials of one host home, read once on first use."""

    def __init__(
        self,
        *,
        environ: Mapping[str, str] | None = None,
        user_home: Path | None = None,
        uid: int = -1,
        fixed: HostCredentials | None = None,
    ) -> None:
        self._environ = environ
        self._user_home = user_home
        self._uid = uid
        self._fixed = fixed
        self._loaded: HostCredentials | None = None

    @classmethod
    def from_environment(
        cls, *, environ: Mapping[str, str], user_home: Path, uid: int
    ) -> CredentialSource:
        return cls(environ=environ, user_home=user_home, uid=uid)

    @classmethod
    def fixed(cls, credentials: HostCredentials) -> CredentialSource:
        return cls(fixed=credentials)

    def load(self) -> HostCredentials:
        if self._fixed is not None:
            return self._fixed
        if self._loaded is None:
            if self._environ is None or self._user_home is None or self._uid < 0:
                raise ValueError("credential source has no host environment to read")
            home = host_home(self._environ, user_home=self._user_home)
            self._loaded = read_node_credentials(home, uid=self._uid)
        return self._loaded


# meiva:note
# Read the credentials file named by `<host_home>/host.json`, if there is one. The document is a
# JSON object; only `credentials_file` is read here (the host runtime's strict NodeConfig validates
# the rest at boot). A host.json that names no credentials_file means no credentials.
def read_node_credentials(host_home_dir: Path, *, uid: int) -> HostCredentials:
    config_path = host_home_dir / "host.json"
    try:
        info = config_path.lstat()
    except FileNotFoundError:
        raise ValueError(
            f"host credentials are unavailable: no host.json in host home {host_home_dir}"
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"host.json must not be a symlink: {config_path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"host.json must be a regular file: {config_path}")
    try:
        raw = config_path.read_bytes()
    except OSError as exc:
        raise ValueError(f"host.json cannot be read: {config_path}: {exc}") from None
    try:
        document = _JSON_OBJECT.validate_json(raw)
    except ValueError:
        raise ValueError(f"host.json is not valid UTF-8 JSON object: {config_path}") from None
    raw_relative = document.get("credentials_file")
    if raw_relative is None:
        return NO_CREDENTIALS
    if not isinstance(raw_relative, str):
        raise TypeError("host.json credentials_file must be a relative path string")
    return read_host_credentials(
        host_home_dir, relative_credentials_path(Path(raw_relative)), uid=uid
    )
