from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from base.agents.birth.harness_credentials import (
    credential_revision,
    launch_environ,
    subscription_credentials,
)
from base.agents.birth.harness_model_probe import (
    AGY_MODELS_TIMEOUTS,
    ProbeTimeouts,
    probe_codex_status,
    retry_once_on_timeout,
)
from base.api_contracts.agent_contract import Harness
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.harness_binaries import harness_child_path, locate_harness_binary
from base.lm.harness.engine import CredentialAuthority


@dataclass(frozen=True)
class LoginEvidence:
    signed_in: bool | None
    detail: str
    cli_stdout: str | None = None
    identity: tuple[str, ...] = ()


CliRunner = Callable[..., "subprocess.CompletedProcess[str]"]

HARNESS_BINARIES = {
    Harness.CLAUDE_CODE: "claude",
    Harness.CODEX: "codex",
    Harness.ANTIGRAVITY: "agy",
}

# meiva:link base/agents/docs/harness/availability.md
_CLI_STATUS_ARGS: dict[Harness, tuple[str, ...]] = {
    Harness.CLAUDE_CODE: ("auth", "status", "--json"),
    Harness.CODEX: ("login", "status"),
    Harness.ANTIGRAVITY: ("models",),
}

# meiva:link base/agents/docs/harness/availability.md
_LOGIN_TIMEOUTS: dict[Harness, ProbeTimeouts] = {
    Harness.CLAUDE_CODE: ProbeTimeouts(first=8.0),
    Harness.CODEX: ProbeTimeouts(first=8.0),
    Harness.ANTIGRAVITY: AGY_MODELS_TIMEOUTS,
}

_PROBE_AUTH_ENV_KEYS = (
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "DBUS_SESSION_BUS_ADDRESS",
)

# meiva:link base/agents/docs/harness/availability.md
_CLAUDE_LOGIN_IDENTITY = ("authMethod", "email", "orgId", "loginExpiresAt")


def iso_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


# meiva:link base/agents/docs/harness/availability.md
def cli_environment(
    harness: Harness, environ: Mapping[str, str], *, home: Path, path_env: str | None
) -> dict[str, str]:
    from base.host.env.registry import child_env

    environment = child_env(environ)
    environment["HOME"] = str(home)
    for key in _PROBE_AUTH_ENV_KEYS:
        value = environ.get(key)
        if value:
            environment[key] = value
    environment.update(launch_environ(harness, subscription_credentials(environ)))
    environment["PATH"] = harness_child_path(path_env=path_env, home=home)
    return environment


# meiva:link base/agents/docs/harness/availability.md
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
        return LoginEvidence(
            signed_in=True,
            detail=f"claude auth status reports a login ({record.get('authMethod') or 'unknown'})",
            identity=tuple(str(record.get(key) or "") for key in _CLAUDE_LOGIN_IDENTITY),
        )
    if logged_in is False:
        return LoginEvidence(signed_in=False, detail="claude auth status reports no login")
    return LoginEvidence(signed_in=None, detail="claude auth status reported no login state")


def _answered_codex(done: subprocess.CompletedProcess[str]) -> LoginEvidence:
    said = f"{done.stdout}\n{done.stderr}".lower()
    if done.returncode == 0 and "logged in" in said:
        return LoginEvidence(signed_in=True, detail="codex login status reports a login")
    if done.returncode != 0 and "not logged in" in said:
        return LoginEvidence(signed_in=False, detail="codex login status reports no login")
    return LoginEvidence(signed_in=None, detail="codex login status reported no login state")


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
    runner: CliRunner = subprocess.run,
) -> LoginEvidence:
    args = _CLI_STATUS_ARGS[harness]
    env = dict(environment)

    def attempt(budget: float) -> subprocess.CompletedProcess[str]:
        try:
            return runner([binary, *args], capture_output=True, text=True, timeout=budget, env=env)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError from exc

    try:
        done = retry_once_on_timeout(_LOGIN_TIMEOUTS[harness], attempt)
    except TimeoutError:
        return LoginEvidence(
            signed_in=None, detail=f"`{binary} {' '.join(args)}` did not answer in time"
        )
    except OSError as exc:
        return LoginEvidence(
            signed_in=None, detail=f"`{binary} {' '.join(args)}` could not run: {exc}"
        )
    return _answered(harness, done, now=now)


def _local_login(
    harness: Harness,
    *,
    home: Path,
    environ: Mapping[str, str],
    now: datetime,
    runner: CliRunner,
) -> tuple[LoginEvidence, str, dict[str, str]] | None:
    path_env = environ.get("PATH")
    binary, _ = locate_harness_binary(HARNESS_BINARIES[harness], home=home, path_env=path_env)
    if binary is None:
        return None
    env = cli_environment(harness, environ, home=home, path_env=path_env)
    return cli_login(harness, binary, environment=env, now=now, runner=runner), binary, env


def _verify_login(
    harness: Harness,
    *,
    home: Path,
    environ: Mapping[str, str],
    now: datetime,
    runner: CliRunner,
) -> bool:
    answer = _local_login(harness, home=home, environ=environ, now=now, runner=runner)
    if answer is None or answer[0].signed_in is not True:
        return False
    _, binary, env = answer
    return harness is not Harness.CODEX or (
        probe_codex_status(binary, home=home, environment=env).signed_in is True
    )


# meiva:link base/agents/docs/harness/availability.md
def current_credential_revision(
    harness: Harness,
    *,
    home: Path,
    environ: Mapping[str, str],
    now: datetime,
    runner: CliRunner = subprocess.run,
) -> str | None:
    cli_identity: tuple[str, ...] = ()
    if harness is Harness.CLAUDE_CODE:
        answer = _local_login(harness, home=home, environ=environ, now=now, runner=runner)
        cli_identity = () if answer is None else answer[0].identity
    return credential_revision(harness, home=home, environ=environ, cli_login=cli_identity)


# meiva:link base/agents/docs/harness/availability.md
def verified_credential_revision(
    harness: Harness,
    *,
    home: Path,
    environ: Mapping[str, str],
    previous: str | None,
    now: datetime,
    runner: CliRunner = subprocess.run,
) -> str | None:
    if harness is Harness.MEIVA:
        return None

    def current() -> str | None:
        return current_credential_revision(
            harness, home=home, environ=environ, now=now, runner=runner
        )

    revision = current()
    if revision is None or revision == previous:
        return None
    if not _verify_login(harness, home=home, environ=environ, now=now, runner=runner):
        return None
    return revision if current() == revision else None


def credential_authority(
    harness: Harness, *, home: Path, environ: Mapping[str, str], now: Callable[[], datetime]
) -> CredentialAuthority:
    async def revision() -> str | None:
        return await asyncio.to_thread(
            current_credential_revision, harness, home=home, environ=environ, now=now()
        )

    async def verify(previous: str | None) -> str | None:
        return await asyncio.to_thread(
            verified_credential_revision,
            harness,
            home=home,
            environ=environ,
            previous=previous,
            now=now(),
        )

    return CredentialAuthority(revision, verify)
