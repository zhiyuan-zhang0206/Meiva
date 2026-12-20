"""Conventions for the Agent Host bootstrap (`host.json`) that every reader derives the same way.

`host.json` names `port` or `local_token_file` only to differ from these values.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_HOST_PORT: Final[int] = 18281
LOCAL_TOKEN_FILE_NAME: Final[str] = "host-local.token"  # noqa: S105 - a file name
HOST_CONFIG_FILE_NAME: Final[str] = "host.json"


def host_config_path(home: Path) -> Path:
    """The host bootstrap file of the Agent Host home `home`."""
    return home / HOST_CONFIG_FILE_NAME


def default_local_token_file(home: Path) -> Path:
    """The host-local bearer token file of the Agent Host home `home`."""
    return home / LOCAL_TOKEN_FILE_NAME


@dataclass(frozen=True, slots=True)
class LocalHostConnection:
    """The local host connection a CLI process discovers from the host home."""

    token_file: Path
    browser_port: int
