"""Display config — DisplaySettings.

User-facing window and pagination defaults: how many items a list surface
returns by default, how far a history window may page, and the fetch sizes
the web UI uses when walking a timeline (task #3696, user ruling 2026-09-17:
every user-facing limit is configurable and each carries its reason).

Fields land in this module together with their consumers, one batch per pull
request. A field's ``description`` states the reason for its default value,
and its ``restart_required`` names the process kind that must be restarted
after a change.

Defaults obey the same protective ranges as explicit API windows. Validating
the configuration prevents an omitted query parameter from bypassing those
limits; invalid boot values and candidate edits fail instead of being clamped.
"""

from __future__ import annotations

from pydantic import Field

from base.config.base import EnvSettings


class DisplaySettings(EnvSettings):
    """User-facing listing/window defaults (see the module docstring)."""

    timeline_default_limit: int = Field(
        title="Default timeline page size",
        default=50,
        ge=1,
        le=1000,
        alias="MEIVA_TIMELINE_DEFAULT_LIMIT",
        description=(
            "Default number of projected record items used for external reply-suggestion context. "
            "A short tail keeps context reads bounded while retaining several recent messages."
        ),
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    shell_capture_default_lines: int = Field(
        title="Default shell output tail (lines)",
        default=200,
        ge=50,
        le=2000,
        alias="MEIVA_SHELL_CAPTURE_DEFAULT_LINES",
        description=(
            "Default tail window (lines) of a shell capture when the caller passes none: "
            "the shell monitor page's poll (GET /api/agents/{id}/shell/{sid}), the SDK's "
            "meiva.shell.sessions.capture(), and the pty CLI's bare `capture` op. 200 lines "
            "is a few screenfuls and matches the monitor page's own default; the valid "
            "range (50..2000 at the API, hard clamp 100000 at the pty-sessions service) stays fixed "
            "(protective constants, task #3696 exception inventory)."
        ),
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    neighbors_default_depth: int = Field(
        title="Default agent relationship depth",
        default=1,
        alias="MEIVA_NEIGHBORS_DEFAULT_DEPTH",
        description=(
            "Default tie-walk depth of GET /api/agents/{id}/neighbors when the caller "
            "omits it. 1 returns direct "
            "ties only - the inspector's default view; each extra hop discounts tie "
            "strength, and the 5-hop ceiling stays a protective constant."
        ),
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )
    neighbors_default_limit: int = Field(
        title="Default agent relationship limit",
        default=20,
        alias="MEIVA_NEIGHBORS_DEFAULT_LIMIT",
        description=(
            "Default cap on the neighbors returned (strongest first) by the same "
            "reads when the caller passes none. 20 fills the relationship view "
            "without dragging a whole fleet's tie list into one response; the "
            "100 ceiling stays a protective constant."
        ),
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )
