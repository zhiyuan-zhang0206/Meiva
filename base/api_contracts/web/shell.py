from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class ShellCaptureResponse(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": (
                "GET /api/agents/{id}/shell/{sid} response — a recent tail of one\n"
                "persistent-shell session's terminal output.\n"
                "\n"
                "`lines` is the session's most recent output (up to the last 200 lines,\n"
                "history that has scrolled past included), one string per line with no\n"
                "trailing newline. `session_name` is the resolved session name the\n"
                "capture came from. Backs the shell monitor page, which polls it while open;\n"
                "the session must be live (404 otherwise).\n"
                "\n"
                "`created_at` / `uptime_seconds` come from the runner's session record\n"
                "(the launch epoch + probe-time uptime); `expires_at` is the gateway-owned\n"
                "TTL deadline from `agent_shell_ttls` — None when the session has no TTL\n"
                "row (page and schedule sessions carry their own lifecycle).\n"
                "`renewals` / `last_renewed_at` carry the\n"
                "row's explicit-renewal facts (meiva.shell.sessions.renew); the monitor page\n"
                "shows a renewed-count badge so an extension is visible, never silent.\n"
                "Together they let the monitor page's title bar render runtime + TTL\n"
                "without a second probe."
            )
        },
    )

    agent_id: int
    session_id: int
    session_name: str
    lines: list[str]
    created_at: datetime | None = None
    uptime_seconds: int = 0
    expires_at: datetime | None = None
    renewals: int = 0
    last_renewed_at: datetime | None = None
