# meiva:note
# Pure decisions for the Claude Code login keepalive: the exact command, how to read the
# login status, and what one round reports. The round itself (locating the binary, running
# processes, printing, emitting) lives in `schedules/jobs/harness/claude_auth_keepalive.py`.
#
# The keepalive only runs the CLI. Claude Code refreshes its own access token and writes the rotated
# credentials back; the refresh token is single-use, so nothing here may call the OAuth refresh
# endpoint or touch a credentials file.
# meiva:link schedules/README.md

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, TypeGuard

from base.host.boundary.untyped import object_of

__all__ = [
    "KEEPALIVE_MODEL",
    "KEEPALIVE_PROMPT",
    "KEEPALIVE_TIMEOUT_S",
    "LOGIN_EXPIRY_WARNING",
    "STATUS_TIMEOUT_S",
    "TIMEOUT_EXIT_CODE",
    "KeepaliveDecision",
    "LoginStatus",
    "WithoutRun",
    "decide_run",
    "decide_without_run",
    "keepalive_argv",
    "login_status_argv",
    "read_login_status",
    "warn_on_expiry",
]

# meiva:note
# The cheapest model, a fixed one-line prompt, no tools: the round has to cost almost nothing and
# finish in a single turn, because its only purpose is the CLI's own token refresh.
KEEPALIVE_MODEL = "haiku"
KEEPALIVE_PROMPT = "Reply with the single word: ok"
KEEPALIVE_TIMEOUT_S = 120.0
STATUS_TIMEOUT_S = 30.0

# meiva:note
# What the process runner reports for a command that outlived its timeout.
TIMEOUT_EXIT_CODE = 124

# meiva:link schedules/README.md
LOGIN_EXPIRY_WARNING = timedelta(days=7)

_TAIL_LINES = 5
_TAIL_CHARS = 800

# meiva:note
# Token shapes that must never reach a log: `sk-` keys, bearer headers, JWTs, and
# `accessToken` / `refresh_token` style key-value pairs (the key is kept, the value masked).
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{8,}"), "***"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-~+/=]+"), "Bearer ***"),
    (re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*"), "***"),
    (
        re.compile(
            r"""(?i)((?:access|refresh)[_\-]?token(?:\\?["'])?\s*[:=]\s*(?:\\?["'])?)[^\s"'\\,}]+"""
        ),
        r"\1***",
    ),
)

Status = Literal["ok", "failed", "skipped"]

# meiva:note
# The reasons a round ends without having run the keepalive command.
WithoutRun = Literal[
    "non_production", "oauth_token_configured", "claude_not_found", "not_logged_in", "login_expired"
]


@dataclass(frozen=True)
class KeepaliveDecision:
    status: Status
    reason: str
    log_line: str
    telemetry_payload: Mapping[str, object]


def _is_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


# meiva:note
# The prompt goes in on stdin: `--tools` takes a variable number of values and would swallow a
# positional prompt placed after it.
def keepalive_argv(claude_path: str) -> tuple[str, ...]:
    return (
        claude_path,
        "-p",
        "--model",
        KEEPALIVE_MODEL,
        "--tools",
        "",
        "--no-session-persistence",
        "--output-format",
        "text",
    )


def login_status_argv(claude_path: str) -> tuple[str, ...]:
    return (claude_path, "auth", "status", "--json")


@dataclass(frozen=True)
class LoginStatus:
    logged_in: bool | None
    expires_at: datetime | None


# meiva:note
# `True`/`False` from the status command's `loggedIn` field, `None` when the output says neither
# (an unparsable or differently shaped answer): an unreadable status is not a verdict, and the
# round then lets the keepalive command itself find out.
# meiva:link schedules/README.md
def read_login_status(status_stdout: str) -> LoginStatus:
    try:
        parsed = object_of(json.loads, status_stdout)
    except ValueError:
        return LoginStatus(None, None)
    if not _is_object_dict(parsed):
        return LoginStatus(None, None)
    flag = parsed.get("loggedIn")
    return LoginStatus(
        flag if isinstance(flag, bool) else None, _zoned(parsed.get("loginExpiresAt"))
    )


def _zoned(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


# meiva:note
# The last lines of a process's output with credential-shaped text masked: enough to say why a
# command failed, bounded so a runaway stderr cannot become the log.
def _output_tail(text: str) -> str:
    masked = text
    for pattern, replacement in _SECRET_PATTERNS:
        masked = pattern.sub(replacement, masked)
    lines = [line.rstrip() for line in masked.strip().splitlines() if line.strip()]
    tail = " | ".join(lines[-_TAIL_LINES:])
    return tail[-_TAIL_CHARS:]


_WITHOUT_RUN: dict[WithoutRun, tuple[Status, str]] = {
    "non_production": ("skipped", "skipped: non-production identity"),
    "oauth_token_configured": (
        "skipped",
        "skipped: sessions sign in with the configured CLAUDE_CODE_OAUTH_TOKEN, which does not "
        "rotate and needs no refresh",
    ),
    "claude_not_found": (
        "failed",
        "failed: the claude executable was not found on this machine; nothing to keep alive",
    ),
    "not_logged_in": (
        "failed",
        "failed: claude reports it is not logged in on this machine; run `claude auth login`",
    ),
    "login_expired": (
        "failed",
        "failed: the claude login on this machine has expired; run `claude auth login`, or "
        "configure a `claude setup-token` token as CLAUDE_CODE_OAUTH_TOKEN",
    ),
}


def decide_without_run(reason: WithoutRun) -> KeepaliveDecision:
    status, log_line = _WITHOUT_RUN[reason]
    return KeepaliveDecision(
        status=status,
        reason=reason,
        log_line=log_line,
        telemetry_payload={"status": status, "reason": reason},
    )


def decide_run(exit_code: int, stdout: str, stderr: str) -> KeepaliveDecision:
    if exit_code == 0:
        return KeepaliveDecision(
            status="ok",
            reason="",
            log_line="ok: claude ran once and refreshed its own login if it was due",
            telemetry_payload={"status": "ok", "exit_code": 0},
        )
    reason = "timeout" if exit_code == TIMEOUT_EXIT_CODE else "nonzero_exit"
    detail = _output_tail(stderr) or _output_tail(stdout)
    return KeepaliveDecision(
        status="failed",
        reason=reason,
        log_line=f"failed: {reason} (exit code {exit_code}); output tail: {detail or '(none)'}",
        telemetry_payload={"status": "failed", "reason": reason, "exit_code": exit_code},
    )


# meiva:link schedules/README.md
def warn_on_expiry(
    decision: KeepaliveDecision, expires_at: datetime | None, *, now: datetime
) -> KeepaliveDecision:
    if expires_at is None or expires_at - now > LOGIN_EXPIRY_WARNING:
        return decision
    left = max(expires_at - now, timedelta(0))
    return replace(
        decision,
        log_line=(
            f"WARNING: the claude login on this machine expires at {expires_at.isoformat()} "
            f"(in {left.days}d {left.seconds // 3600}h) and no refresh extends it; run "
            f"`claude auth login`, or configure a `claude setup-token` token as "
            f"CLAUDE_CODE_OAUTH_TOKEN. {decision.log_line}"
        ),
        telemetry_payload={
            **decision.telemetry_payload,
            "expires_soon": True,
            "login_expires_at": expires_at.isoformat(),
            "login_expiry_timestamp_seconds": (
                0.0 if decision.reason == "login_expired" else expires_at.timestamp()
            ),
        },
    )
