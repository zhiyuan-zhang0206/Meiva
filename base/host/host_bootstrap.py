"""Conventions for the Agent Host bootstrap (`host.json`) that every reader derives the same way.

`host.json` names `port` or `local_token_file` only to differ from these values.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

DEFAULT_HOST_PORT: Final[int] = 18281
# domain-owner-ok: the token file name every provisioned host already has on disk
LOCAL_TOKEN_FILE_NAME: Final[str] = "owner-local.token"  # noqa: S105 - a file name


def default_local_token_file(home: Path) -> Path:
    """The host-local bearer token file of the Agent Host home `home`."""
    return home / LOCAL_TOKEN_FILE_NAME
