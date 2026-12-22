"""The machine's local MCP token file, which its Host writes on the first start."""

from collections.abc import Callable
from pathlib import Path

from base.host.atomic_io import write_text_atomic
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file


def ensure_local_mcp_token(home: Path, mint: Callable[[], str]) -> Path:
    """Keep the existing token, so the configured sessions stay valid across restarts."""
    path = local_mcp_token_file(home)
    if not path.exists():
        write_text_atomic(path, mint() + "\n", mode=0o600)
    return path
