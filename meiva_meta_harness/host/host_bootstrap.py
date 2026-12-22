"""Conventions for the Agent Host bootstrap (`host.json`) that every reader derives the same way.

`host.json` names `port` only to differ from `DEFAULT_HOST_PORT`. All Class-1 operator, browser,
CLI, peer, and shared-service bearer auth uses `<host_home>/meiva.token`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_HOST_PORT: Final[int] = 18281
MEIVA_TOKEN_FILE_NAME: Final[str] = "meiva.token"  # noqa: S105 - a file name
LOCAL_MCP_TOKEN_FILE_NAME: Final[str] = "local-mcp.token"  # noqa: S105 - a file name
HOST_CONFIG_FILE_NAME: Final[str] = "host.json"


def host_config_path(home: Path) -> Path:
    """The host bootstrap file of the Agent Host home `home`."""
    return home / HOST_CONFIG_FILE_NAME


def meiva_token_file(home: Path) -> Path:
    """The unified operator, browser, and peer bearer token file of the Agent Host home `home`."""
    return home / MEIVA_TOKEN_FILE_NAME


def local_mcp_token_file(home: Path) -> Path:
    """The bearer token file of this machine's local model sessions and Bridge."""
    return home / LOCAL_MCP_TOKEN_FILE_NAME


@dataclass(frozen=True, slots=True)
class LocalHostConnection:
    """The local host connection a CLI process discovers from the host home."""

    token_file: Path
    browser_port: int
