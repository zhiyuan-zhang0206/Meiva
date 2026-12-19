# meiva:link base/agents/docs/harness/availability.md

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from base.agents.birth.harness import probe_local_harnesses
from base.agents.birth.harness_cli_login import (
    current_credential_revision,
    verified_credential_revision,
)
from base.agents.birth.harness_credentials import (
    ANTIGRAVITY_SESSION_FILE,
    credential_revision,
    launch_environ,
    subscription_credentials,
)
from base.agents.model.harness_models import CatalogProbeResult
from base.api_contracts.agent_contract import Harness, ProbedHarnessModel

_NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
_TOKEN = "fixture-claude-subscription-token-" + "t" * 24


def _iso(offset: timedelta) -> str:
    return (_NOW + offset).isoformat().replace("+00:00", "Z")


def _status(
    *, logged_in: bool = True, expires: str | None = None, method: str = "claude.ai"
) -> dict[str, object]:
    return {
        "loggedIn": logged_in,
        "authMethod": method,
        "email": "user@example.com",
        "orgId": "org-1",
        "loginExpiresAt": expires if expires is not None else _iso(timedelta(days=30)),
    }


class _Cli:
    def __init__(self, status: dict[str, object]) -> None:
        self.status = status
        self.envs: list[dict[str, str]] = []

    def __call__(
        self,
        argv: list[str],
        *,
        capture_output: bool,
        text: bool,
        timeout: float,
        env: Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout
        assert argv[1:] == ["auth", "status", "--json"]
        self.envs.append(dict(env))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.status), stderr="")


@pytest.fixture
def home(tmp_path: Path) -> Path:
    binary = tmp_path / ".local" / "bin" / "claude"
    binary.parent.mkdir(parents=True)
    _ = binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    return tmp_path


def _environ(home: Path, token: str | None = None) -> dict[str, str]:
    environ = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    if token is not None:
        environ["CLAUDE_CODE_OAUTH_TOKEN"] = token
    return environ


def _write_credentials(home: Path, access: str, refresh: str) -> None:
    directory = home / ".claude"
    directory.mkdir(exist_ok=True)
    record = {"claudeAiOauth": {"accessToken": access, "refreshToken": refresh}}
    _ = (directory / ".credentials.json").write_text(json.dumps(record), encoding="utf-8")


def _revision(home: Path, cli: _Cli, token: str | None = None) -> str | None:
    return current_credential_revision(
        Harness.CLAUDE_CODE, home=home, environ=_environ(home, token), now=_NOW, runner=cli
    )


def _verified(home: Path, cli: _Cli, previous: str | None, token: str | None = None) -> str | None:
    return verified_credential_revision(
        Harness.CLAUDE_CODE,
        home=home,
        environ=_environ(home, token),
        previous=previous,
        now=_NOW,
        runner=cli,
    )


class _ReachedLoginError(Exception):
    pass


def _seed_external_credentials(home: Path) -> None:
    _write_credentials(home, "a" * 32, "r" * 32)
    codex = home / ".codex"
    codex.mkdir(exist_ok=True)
    _ = (codex / "auth.json").write_text(
        json.dumps({"tokens": {"access_token": "c" * 32, "refresh_token": "r" * 32}}),
        encoding="utf-8",
    )
    agy = home / ANTIGRAVITY_SESSION_FILE
    agy.parent.mkdir(parents=True, exist_ok=True)
    _ = agy.write_text(
        json.dumps({"token": {"access_token": "g" * 32, "refresh_token": "r" * 32}}),
        encoding="utf-8",
    )


@pytest.mark.parametrize("harness", list(Harness))
def test_credential_revision_is_none_only_for_the_built_in_harness(
    harness: Harness, tmp_path: Path
) -> None:
    revision = credential_revision(
        harness, home=tmp_path, environ={}, cli_login=("fixture-cli-identity",)
    )

    assert (revision is None) is (harness is Harness.MEIVA)


@pytest.mark.parametrize("harness", list(Harness))
def test_verified_credential_revision_stops_before_login_only_for_built_in(
    harness: Harness, home: Path
) -> None:
    _seed_external_credentials(home)
    for name in ("claude", "codex", "agy"):
        binary = home / ".local" / "bin" / name
        if not binary.exists():
            _ = binary.write_text("#!/bin/sh\n", encoding="utf-8")
            binary.chmod(0o755)

    def runner(
        argv: list[str],
        *,
        capture_output: bool,
        text: bool,
        timeout: float,
        env: Mapping[str, str],
    ) -> subprocess.CompletedProcess[str]:
        del argv, capture_output, text, timeout, env
        raise _ReachedLoginError

    environ = _environ(home, _TOKEN)
    if harness is Harness.MEIVA:
        assert (
            verified_credential_revision(
                harness,
                home=home,
                environ=environ,
                previous=None,
                now=_NOW,
                runner=runner,
            )
            is None
        )
    else:
        with pytest.raises(_ReachedLoginError):
            _ = verified_credential_revision(
                harness,
                home=home,
                environ=environ,
                previous=None,
                now=_NOW,
                runner=runner,
            )


def test_a_keychain_login_has_a_revision_without_any_credentials_file(home: Path) -> None:
    assert _revision(home, _Cli(_status())) is not None


def test_a_failure_recorded_without_a_fingerprint_clears_on_a_confirmed_login(home: Path) -> None:
    released = _verified(home, _Cli(_status()), None)

    assert released is not None
    assert released == _revision(home, _Cli(_status()))


def test_the_login_that_failed_never_clears_its_own_halt(home: Path) -> None:
    _write_credentials(home, "a" * 32, "r" * 32)
    cli = _Cli(_status())
    failed = _revision(home, cli)

    assert _verified(home, cli, failed) is None


def test_a_fresh_keychain_login_clears_the_halt_though_a_stale_file_is_unchanged(
    home: Path,
) -> None:
    _write_credentials(home, "a" * 32, "r" * 32)
    failed = _revision(home, _Cli(_status(expires=_iso(timedelta(hours=-1)))))
    relogged = _Cli(_status(expires=_iso(timedelta(days=40))))

    assert _verified(home, relogged, failed) == _revision(home, relogged)


def test_a_fresh_file_login_clears_the_halt(home: Path) -> None:
    _write_credentials(home, "a" * 32, "r" * 32)
    cli = _Cli(_status())
    failed = _revision(home, cli)
    _write_credentials(home, "b" * 32, "s" * 32)

    assert _verified(home, cli, failed) is not None


@pytest.mark.parametrize(
    "status",
    [
        _status(logged_in=False),
        _status(expires=_iso(timedelta(seconds=-1))),
    ],
    ids=["logged-out", "login-past-its-hard-end"],
)
def test_no_confirmed_login_keeps_a_fingerprintless_halt(
    home: Path, status: dict[str, object]
) -> None:
    assert _verified(home, _Cli(status), None) is None


def test_a_configured_subscription_token_is_the_revision(home: Path) -> None:
    _write_credentials(home, "a" * 32, "r" * 32)
    cli = _Cli(_status(method="oauth_token", expires=""))
    first = _revision(home, cli, _TOKEN)
    second = _revision(home, cli, _TOKEN[:-1] + "u")

    assert first is not None
    assert first == credential_revision(
        Harness.CLAUDE_CODE, home=home, environ={"CLAUDE_CODE_OAUTH_TOKEN": _TOKEN}
    )
    assert first != second
    assert _TOKEN not in first
    assert cli.envs[0]["CLAUDE_CODE_OAUTH_TOKEN"] == _TOKEN


def test_a_new_subscription_token_clears_the_halt_its_predecessor_caused(home: Path) -> None:
    cli = _Cli(_status(method="oauth_token", expires=""))
    failed = _revision(home, cli, _TOKEN)

    assert _verified(home, cli, failed, _TOKEN) is None
    assert _verified(home, cli, failed, _TOKEN + "2") is not None


def test_only_claude_code_is_launched_with_the_claude_subscription_token() -> None:
    environ = {
        "PATH": "/bin",
        "CLAUDE_CODE_OAUTH_TOKEN": _TOKEN,
        "ANTHROPIC_API_KEY": "fixture-anthropic-api-key",
    }

    assert subscription_credentials(environ) == {"CLAUDE_CODE_OAUTH_TOKEN": _TOKEN}
    assert launch_environ(Harness.CLAUDE_CODE, environ) == environ
    for other in (Harness.CODEX, Harness.ANTIGRAVITY, Harness.MEIVA):
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in launch_environ(other, environ)


def _prober(
    harness: Harness,
    binary: str,
    *,
    home: Path,
    environment: dict[str, str],
    agy_stdout: str | None = None,
) -> CatalogProbeResult:
    del harness, binary, home, environment, agy_stdout
    return CatalogProbeResult(models=(ProbedHarnessModel(id="stub-model"),))


def test_a_token_only_machine_probes_claude_available(home: Path) -> None:
    for name in ("codex", "agy"):
        binary = home / ".local" / "bin" / name
        _ = binary.write_text("#!/bin/sh\n", encoding="utf-8")
        binary.chmod(0o755)
    seen: dict[str, dict[str, str]] = {}

    def runner(
        argv: list[str], *, capture_output: bool, text: bool, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout
        name = Path(argv[0]).name
        seen[name] = dict(env)
        if name == "claude":
            token = env.get("CLAUDE_CODE_OAUTH_TOKEN")
            status = _status(method="oauth_token") if token else _status(logged_in=False)
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(status), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Not logged in")

    rows = probe_local_harnesses(
        home,
        "/usr/bin:/bin",
        now=_NOW,
        environ=_environ(home, _TOKEN),
        cli_runner=runner,
        model_prober=_prober,
    )
    by_harness = {row.harness: row for row in rows}

    assert by_harness[Harness.CLAUDE_CODE].status == "available"
    assert seen["claude"]["CLAUDE_CODE_OAUTH_TOKEN"] == _TOKEN
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["codex"]
    assert by_harness[Harness.CODEX].status == "unavailable"
