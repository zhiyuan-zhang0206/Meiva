from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from base.api_contracts.agent_contract import (
    Harness,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.lifecycle import run_bounded
from base.host.env.process_lifecycle import ProcessKind
from meiva_meta_harness.domain.birth.harness_model_probe import AGY_MODELS_TIMEOUT_S


@dataclass(frozen=True)
class LoginEvidence:
    signed_in: bool | None
    detail: str
    cli_stdout: str | None = None
    account_email: str | None = None


CliRunner = Callable[..., "subprocess.CompletedProcess[str]"]

HARNESS_BINARIES = {
    Harness.CLAUDE_CODE: "claude",
    Harness.CODEX: "codex",
    Harness.ANTIGRAVITY: "agy",
}

# meiva:link meiva_meta_harness/docs/agents/harness/availability.md
_CLI_STATUS_ARGS: dict[Harness, tuple[str, ...]] = {
    Harness.CLAUDE_CODE: ("auth", "status", "--json"),
    Harness.CODEX: ("login", "status"),
    Harness.ANTIGRAVITY: ("models",),
}

# meiva:link meiva_meta_harness/docs/agents/harness/availability.md
_LOGIN_TIMEOUTS: dict[Harness, float] = {
    Harness.CLAUDE_CODE: 8.0,
    Harness.CODEX: 8.0,
    Harness.ANTIGRAVITY: AGY_MODELS_TIMEOUT_S,
}


def iso_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


# meiva:link meiva_meta_harness/docs/agents/harness/availability.md
def _answered_claude(done: subprocess.CompletedProcess[str], *, now: datetime) -> LoginEvidence:
    try:
        record = object_of(json.loads, done.stdout)
    except json.JSONDecodeError:
        return LoginEvidence(signed_in=None, detail="claude auth status printed no JSON")
    if not is_object_dict(record):
        return LoginEvidence(signed_in=None, detail="claude auth status printed no login state")
    logged_in = record.get("loggedIn")
    if logged_in is True:
        expires = iso_timestamp(record.get("loginExpiresAt"))
        if expires is not None and expires <= now:
            return LoginEvidence(
                signed_in=False,
                detail=f"claude auth status reports a login that expired at {expires.isoformat()}",
            )
        email = record.get("email")
        return LoginEvidence(
            signed_in=True,
            detail=f"claude auth status reports a login ({record.get('authMethod') or 'unknown'})",
            account_email=email.strip() if isinstance(email, str) and email.strip() else None,
        )
    if logged_in is False:
        return LoginEvidence(signed_in=False, detail="claude auth status reports no login")
    return LoginEvidence(signed_in=None, detail="claude auth status reported no login state")


# meiva:note
# `codex login status` exits 0 for every kind of login and words each one differently ("Logged in
# using ChatGPT", "API key configured - ..."), so the exit code alone proves a login. It exits 1
# both without a login and when it could not check; only then does its text decide which. The text
# can hold a masked key or an account email, so it never enters the detail.
# meiva:link meiva_meta_harness/docs/agents/harness/availability.md
def _answered_codex(done: subprocess.CompletedProcess[str]) -> LoginEvidence:
    if done.returncode == 0:
        return LoginEvidence(signed_in=True, detail="codex login status reports a login")
    if "not logged in" in f"{done.stdout}\n{done.stderr}".lower():
        return LoginEvidence(signed_in=False, detail="codex login status reports no login")
    return LoginEvidence(
        signed_in=None,
        detail=f"codex login status could not check the login (exit code {done.returncode})",
    )


def _answered_agy(done: subprocess.CompletedProcess[str]) -> LoginEvidence:
    said = f"{done.stdout}\n{done.stderr}".lower()
    if done.returncode == 0 and done.stdout.strip():
        return LoginEvidence(
            signed_in=True,
            detail="agy models listed the catalogue, which needs a login",
            cli_stdout=done.stdout,
        )
    if done.returncode != 0 and ("sign in" in said or "authentication required" in said):
        return LoginEvidence(signed_in=False, detail="agy models asked for a sign-in")
    return LoginEvidence(signed_in=None, detail="agy models reported no login state")


def _answered(
    harness: Harness, done: subprocess.CompletedProcess[str], *, now: datetime
) -> LoginEvidence:
    match harness:
        case Harness.CLAUDE_CODE:
            return _answered_claude(done, now=now)
        case Harness.CODEX:
            return _answered_codex(done)
        case Harness.ANTIGRAVITY:
            return _answered_agy(done)
        case Harness.MEIVA:
            raise AssertionError("the built-in runtime has no CLI to ask")


def cli_login(
    harness: Harness,
    binary: str,
    *,
    environment: Mapping[str, str],
    now: datetime,
    runner: CliRunner | None = None,
) -> LoginEvidence:
    args = _CLI_STATUS_ARGS[harness]
    timeout = _LOGIN_TIMEOUTS[harness]
    try:
        argv = [binary, *args]
        if runner is None:
            done = run_bounded(
                ProcessKind.EXTERNAL_PROBE,
                argv,
                timeout,
                harness=harness.value,
                capture_output=True,
                text=True,
                env=environment,
            )
        else:
            done = runner(argv, capture_output=True, text=True, timeout=timeout, env=environment)
    except subprocess.TimeoutExpired:
        return LoginEvidence(
            signed_in=None,
            detail=f"`{binary} {' '.join(args)}` did not answer in time ({timeout:g}s)",
        )
    except OSError as exc:
        return LoginEvidence(
            signed_in=None, detail=f"`{binary} {' '.join(args)}` could not run: {exc}"
        )
    return _answered(harness, done, now=now)
