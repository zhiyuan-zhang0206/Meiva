from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, tzinfo
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from base.lm.harness.antigravity import AgySession, AgyTransport, AntigravityConfig
from base.lm.harness.antigravity.mcp_config import session_gemini_dir
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.session.acp.transport import StdioMcpToolScope


# meiva:note
# The zone a harness CLI child runs in, which is how it reads a cron expression: the `TZ` the launcher
# passes (or the host's own, which the child inherits), else the host process's local zone.
# meiva:link base/lm/harness/claude/docs/background-tasks.md
def cli_timezone(environ: Mapping[str, str]) -> tzinfo | None:
    name = environ.get("TZ")
    if name:
        try:
            return ZoneInfo(name)
        except ZoneInfoNotFoundError:
            return None
    return datetime.now().astimezone().tzinfo


def open_antigravity_session(
    config: AntigravityConfig,
    *,
    environ: Mapping[str, str],
    binding: SessionBinding,
    clock: SessionClock,
    mcp_scopes: tuple[StdioMcpToolScope, ...] = (),
    denied_mcp_urls: tuple[str, ...] = (),
    on_process: Callable[[int], Awaitable[None]] | None = None,
) -> AgySession:
    owner_uid = os.getuid()
    return AgySession(
        config,
        environ=environ,
        binding=binding,
        clock=clock,
        on_process=on_process,
        transport_factory=lambda: AgyTransport.create(
            config,
            environ=environ,
            owner_uid=owner_uid,
            generation_id=uuid4().hex,
            clock=clock,
            mcp_scopes=mcp_scopes,
            gemini_dir=partial(
                session_gemini_dir,
                Path(environ["HOME"]),
                denied_mcp_urls,
                partial(TemporaryDirectory, prefix="agy-mcp-"),
            ),
        ),
    )
