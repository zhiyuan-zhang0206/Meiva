# meiva:note
# The host's one credentials file: 0600, owned by the host user, named by `host.json`.
#
# The file holds `NAME=value` lines in the consumers' own vocabulary. The allowed names live
# here, next to the reader (`CREDENTIAL_NAMES`); an unknown name fails fast. The accepted syntax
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

from base.host.env.agent_env import WEB_CREDENTIAL_NAMES

MAX_CREDENTIAL_FILE_BYTES: Final = 64 * 1024

# meiva:note
# The closed set of credential names the host, its sidecars and the desktop app may read. These
# are the consumers' own variable names: provider keys, provider extras, web-search keys, the
# EmbeddingGemma bearer token, and the desktop auto-login's local cluster secret.
CREDENTIAL_NAMES: Final[frozenset[str]] = WEB_CREDENTIAL_NAMES | frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_WORKSPACE_ID",
        "BASETEN_API_KEY",
        "DASHSCOPE_API_KEY",
        "GEMINI_API_KEY",
        "GLM_API_KEY",
        "LIQUID_API_KEY",
        "LOCAL_DECISION_API_KEY",
        "MEIVA_CLUSTER_SECRET",
        "MEIVA_EMBEDDINGGEMMA_API_KEY",
        "MIMO_API_KEY",
        "MOONSHOT_API_KEY",
        "NACE_API_KEY",
        "OPENAI_API_KEY",
        "TYPESAFE_API_KEY",
    }
)

# meiva:note
# Credentials the host accepts in the file but never hands to a provider or child process. The
# desktop app reads `MEIVA_CLUSTER_SECRET` from the same 0600 file itself for local auto-login.
DESKTOP_CREDENTIAL_NAMES: Final[frozenset[str]] = frozenset({"MEIVA_CLUSTER_SECRET"})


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
        return {
            name: value
            for name, value in self.secrets.items()
            if name not in DESKTOP_CREDENTIAL_NAMES
        }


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
