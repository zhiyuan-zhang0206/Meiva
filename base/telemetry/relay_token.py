# meiva:note
# The OTLP relay ingress bearer a home presents and accepts, and the files that hold it.
#
# Two on-disk sources, both under `$MEIVA_HOME/db-authority/` (the paths predate this module and
# live hosts keep them, so they do not move):
#
# - `unit.json`: a capability file an earlier release installed on a runner home. Only its
#   `api.telemetry` string is read; nothing else in it is used any more.
# - `telemetry-token`: the private file a home publishes its own token in
#   (`ensure_telemetry_token`).
#
# `telemetry_bearer` prefers `unit.json` when it exists, else the published token. The token is
# random, minted once per home and never derived from another secret, so nothing rotates it.

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from base.host.private_storage import write_private_bytes

__all__ = [
    "ensure_telemetry_token",
    "read_telemetry_token",
    "telemetry_bearer",
    "telemetry_token_path",
    "unit_capability_path",
]

_DIRECTORY = "db-authority"
TELEMETRY_TOKEN_FILE = "telemetry-token"  # noqa: S105 — a file name, not a credential


def telemetry_token_path(home: Path) -> Path:
    """The private file a home keeps its published telemetry token in."""
    return home / _DIRECTORY / TELEMETRY_TOKEN_FILE


def unit_capability_path(home: Path) -> Path:
    """The installed capability file whose `api.telemetry` a runner home presents."""
    return home / _DIRECTORY / "unit.json"


# meiva:note
# Keep the home's telemetry token: a published one stays, else `fresh` is published (0600).
#
# The caller draws `fresh` so this function reads no random source and a test can place any
# value. A blank `fresh` raises before anything is read or written: a blank token would
# authenticate nobody and look published.
def ensure_telemetry_token(home: Path, fresh: str) -> None:
    if not fresh.strip():
        raise ValueError("a fresh telemetry token is non-blank")
    if read_telemetry_token(home) is None:
        write_private_bytes(telemetry_token_path(home), fresh.strip().encode())


def read_telemetry_token(home: Path) -> str | None:
    """The published telemetry token, or None when none was published."""
    try:
        body = telemetry_token_path(home).read_bytes()
    except FileNotFoundError:
        return None
    return body.decode().strip() or None


class _UnitApi(BaseModel):
    telemetry: str = Field(min_length=1, repr=False)


# meiva:note
# The one part of an installed `unit.json` still read: `api.telemetry`. Every other field the file
# carries is ignored.
class _UnitFile(BaseModel):
    api: _UnitApi


# meiva:note
# The `api.telemetry` string of an installed `unit.json`, or None when the file is absent. A file
# that exists but does not carry a non-empty string there raises (a `ValueError`): it is a corrupt
# capability, not an absent one, and must not fall through to another token.
def _unit_telemetry(home: Path) -> str | None:
    try:
        body = unit_capability_path(home).read_bytes()
    except FileNotFoundError:
        return None
    return _UnitFile.model_validate_json(body).api.telemetry


# meiva:note
# The OTLP relay ingress bearer `home` presents and accepts, or None when the home holds neither
# an installed `unit.json` nor a published telemetry token.
def telemetry_bearer(home: Path) -> str | None:
    token = _unit_telemetry(home)
    return token if token is not None else read_telemetry_token(home)
