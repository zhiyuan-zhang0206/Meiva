from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from base.api_contracts.agent_contract import Harness, ProbedHarnessModel
from base.lm.harness.codex import CodexConfig
from meiva_meta_harness.domain.birth.harness import HarnessProbe, probe_local_harnesses
from meiva_meta_harness.domain.birth.harness_model_probe import probe_cli_models
from meiva_meta_harness.domain.model.harness_models import CatalogProbeResult

_BIN_DIRS = (".local/bin", "bin")
_NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
_TOKEN = "fixture-claude-subscription-token-" + "t" * 24


def _external_cli(home: Path, relative_dir: str, name: str) -> Path:
    binary = home / relative_dir / name
    binary.parent.mkdir(parents=True, exist_ok=True)
    _ = binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    return binary


def _stub_model_prober(
    harness: Harness,
    binary: str,
    *,
    user_home: Path,
    environment: dict[str, str],
    agy_stdout: str | None = None,
) -> CatalogProbeResult:
    del harness, binary, user_home, environment, agy_stdout
    model = ProbedHarnessModel(
        id="stub-model",
        reasoning_effort_options=("low", "high"),
        reasoning_effort_default="high",
    )
    return CatalogProbeResult(models=(model,))


def test_antigravity_probe_times_out_after_one_bounded_attempt(
    tmp_path: Path,
) -> None:
    _ = _external_cli(tmp_path, ".local/bin", "agy")
    calls: list[float] = []

    def timing_out_cli(
        argv: list[str], *, capture_output: bool, text: bool, timeout: float, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, env
        calls.append(timeout)
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

    rows = probe_local_harnesses(
        tmp_path,
        str(tmp_path / "empty-bin"),
        _BIN_DIRS,
        now=_NOW,
        environ={"HOME": str(tmp_path)},
        cli_runner=timing_out_cli,
        model_prober=probe_cli_models,
    )
    row = {candidate.harness: candidate for candidate in rows}[Harness.ANTIGRAVITY]

    assert len(calls) == 1
    assert calls[0] >= 18.0
    assert row.status == "unknown"
    assert "did not answer in time" in row.reason


def _inspecting_runner(
    seen_envs: dict[str, dict[str, str]],
) -> object:
    def run(
        argv: list[str], *, capture_output: bool, text: bool, timeout: float, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout
        name = Path(argv[0]).name
        seen_envs[name] = env
        if name == "claude":
            status = {
                "loggedIn": True,
                "authMethod": "claude.ai",
                "loginExpiresAt": (_NOW + timedelta(days=30)).isoformat().replace("+00:00", "Z"),
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(status), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")

    return run


def test_probe_uses_default_login_paths_and_preserves_home_path_and_xdg(
    tmp_path: Path,
) -> None:
    custom_bin = tmp_path / "custom-bin"
    _ = _external_cli(tmp_path, "custom-bin", "claude")
    _ = _external_cli(tmp_path, ".local/bin", "codex")
    custom_claude = tmp_path / "custom-claude"
    custom_claude.mkdir()
    custom_codex = tmp_path / "custom-codex"
    custom_codex.mkdir()
    seen_envs: dict[str, dict[str, str]] = {}

    rows: list[HarnessProbe] = probe_local_harnesses(
        now=_NOW,
        environ={
            "HOME": str(tmp_path),
            "PATH": str(custom_bin),
            "CLAUDE_CONFIG_DIR": str(custom_claude),
            "CODEX_HOME": str(custom_codex),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
            "ANTHROPIC_API_KEY": "fixture-ant-secret",
            "OPENAI_API_KEY": "fixture-openai-secret",
        },
        cli_runner=_inspecting_runner(seen_envs),  # type: ignore[arg-type]
        model_prober=_stub_model_prober,
    )
    by_harness = {row.harness: row for row in rows}
    claude_row = by_harness[Harness.CLAUDE_CODE]
    assert claude_row.status == "available"
    assert claude_row.on_path is True
    assert claude_row.binary == str(custom_bin / "claude")

    _assert_closed_probe_environment(seen_envs["claude"], tmp_path, custom_bin)


def _assert_closed_probe_environment(
    claude_env: dict[str, str], tmp_path: Path, custom_bin: Path
) -> None:
    assert claude_env["HOME"] == str(tmp_path)
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        assert name not in claude_env
    assert claude_env["XDG_CONFIG_HOME"] == str(tmp_path / "xdg-config")
    assert str(custom_bin) in claude_env["PATH"].split(":")
    assert str(tmp_path / ".local" / "bin") in claude_env["PATH"].split(":")
    assert "fixture-ant-secret" not in claude_env.values()
    assert "fixture-openai-secret" not in claude_env.values()


def _install_codex_app_server_fixture(binary: Path, *, mode: str) -> None:
    launch_args = CodexConfig(cwd=binary.parent).command(str(binary))[1:]
    _ = binary.write_text(
        f"#!{sys.executable}\n"
        + f"MODE = {mode!r}\n"
        + f"LAUNCH_ARGS = {launch_args!r}\n"
        + """\
import json
import sys

if sys.argv[1:] == ["login", "status"]:
    if MODE == "api_key":
        print("API key configured - sk-fixture***masked", file=sys.stderr)
    else:
        print("Logged in using ChatGPT", file=sys.stderr)
    sys.exit(0)

assert tuple(sys.argv[1:]) == LAUNCH_ARGS
init = json.loads(sys.stdin.buffer.readline())
print(json.dumps({"id": init["id"], "result": {}}), flush=True)
assert json.loads(sys.stdin.buffer.readline())["method"] == "initialized"

for raw in sys.stdin.buffer:
    req = json.loads(raw)
    method = req["method"]
    if method == "account/read":
        assert req["params"] == {"refreshToken": False}
        if MODE == "reused_refresh_token":
            print(
                "2026-11-19T07:33:09Z ERROR codex_login::auth::manager: Failed to refresh token: "
                "Your access token could not be refreshed because your refresh token was already used. "
                "Please log out and sign in again.",
                file=sys.stderr,
                flush=True,
            )
            print(
                json.dumps(
                    {
                        "id": req["id"],
                        "result": {"account": None, "requiresOpenaiAuth": True},
                    }
                ),
                flush=True,
            )
        else:
            print(
                json.dumps(
                    {
                        "id": req["id"],
                        "result": {
                            "account": {"type": "apiKey"}
                            if MODE == "api_key"
                            else {
                                "type": "chatgpt",
                                "email": "u@example.com",
                                "planType": "pro",
                            },
                            "requiresOpenaiAuth": True,
                        },
                    }
                ),
                flush=True,
            )
    elif method == "model/list":
        print(
            json.dumps(
                {
                    "id": req["id"],
                    "result": {
                        "data": [
                            {
                                "id": "gpt-6.1-sol",
                                "isDefault": True,
                                "defaultReasoningEffort": "medium",
                                "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
                            }
                        ]
                    },
                }
            ),
            flush=True,
        )
""",
        encoding="utf-8",
    )


def test_codex_probe_marks_reused_refresh_token_unavailable_even_when_login_status_passes(
    tmp_path: Path,
) -> None:
    binary = _external_cli(tmp_path, "bin", "codex")
    _install_codex_app_server_fixture(binary, mode="reused_refresh_token")

    rows = probe_local_harnesses(
        tmp_path,
        str(binary.parent),
        _BIN_DIRS,
        now=_NOW,
        environ={"HOME": str(tmp_path)},
        cli_runner=subprocess.run,
        model_prober=probe_cli_models,
    )
    row = {candidate.harness: candidate for candidate in rows}[Harness.CODEX]

    assert row.status == "unavailable"
    assert row.models == ()
    assert "refresh token was already used" in row.reason


def test_an_ambient_subscription_token_does_not_stand_in_for_a_login(tmp_path: Path) -> None:
    for name in ("codex", "agy"):
        _ = _external_cli(tmp_path, ".local/bin", name)
    _ = _external_cli(tmp_path, ".local/bin", "claude")
    seen: dict[str, dict[str, str]] = {}

    def runner(
        argv: list[str], *, capture_output: bool, text: bool, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout
        name = Path(argv[0]).name
        seen[name] = dict(env)
        if name == "claude":
            status = {"loggedIn": False, "authMethod": "claude.ai"}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(status), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Not logged in")

    rows = probe_local_harnesses(
        tmp_path,
        "/usr/bin:/bin",
        now=_NOW,
        environ={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "CLAUDE_CODE_OAUTH_TOKEN": _TOKEN,
        },
        cli_runner=runner,
        model_prober=_stub_model_prober,
    )
    by_harness = {row.harness: row for row in rows}

    assert by_harness[Harness.CLAUDE_CODE].status == "unavailable"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["claude"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["codex"]
    assert by_harness[Harness.CODEX].status == "unavailable"


@pytest.mark.parametrize("failure", ["timeout", "unusable"])
def test_stored_login_files_never_answer_when_the_cli_cannot(tmp_path: Path, failure: str) -> None:
    for name in ("claude", "codex", "agy"):
        _ = _external_cli(tmp_path, ".local/bin", name)
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    _ = (claude_dir / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "fixture-claude-access",
                    "refreshToken": "fixture-claude-refresh",
                    "expiresAt": int((_NOW + timedelta(hours=4)).timestamp() * 1000),
                    "refreshTokenExpiresAt": int((_NOW + timedelta(days=30)).timestamp() * 1000),
                }
            }
        ),
        encoding="utf-8",
    )
    _ = (tmp_path / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"email": "user@example.com"}}), encoding="utf-8"
    )
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    _ = (codex_dir / "auth.json").write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "fixture-codex-access",
                    "refresh_token": "fixture-codex-refresh",
                },
                "last_refresh": "2026-10-20T11:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    agy_token = tmp_path / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    agy_token.parent.mkdir(parents=True)
    _ = agy_token.write_text(
        json.dumps(
            {
                "token": {
                    "access_token": "fixture-agy-access",
                    "refresh_token": "fixture-agy-refresh",
                    "expiry": (_NOW + timedelta(hours=1)).isoformat(),
                }
            }
        ),
        encoding="utf-8",
    )

    def unusable_cli(
        argv: list[str], *, capture_output: bool, text: bool, timeout: float, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout, env
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=1.0)
        raise OSError("fixture CLI cannot run")

    rows = probe_local_harnesses(
        tmp_path,
        str(tmp_path / "empty-bin"),
        _BIN_DIRS,
        now=_NOW,
        environ={"HOME": str(tmp_path)},
        cli_runner=unusable_cli,
        model_prober=_stub_model_prober,
    )
    by_harness = {row.harness: row for row in rows}

    for harness in (Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY):
        assert by_harness[harness].status == "unknown"
    assert by_harness[Harness.MEIVA].status == "available"


@pytest.mark.parametrize(
    ("said", "status", "reason"),
    [
        ("Not logged in", "unavailable", "not signed in: codex login status reports no login"),
        (
            "Error checking login status: fixture-unreadable-store",
            "unknown",
            "login state unknown: codex login status could not check the login (exit code 1)",
        ),
    ],
)
def test_codex_exit_1_says_whether_there_is_no_login_or_no_answer(
    tmp_path: Path, said: str, status: str, reason: str
) -> None:
    binary = _external_cli(tmp_path, "bin", "codex")
    _ = binary.write_text(f"#!/bin/sh\necho '{said}' >&2\nexit 1\n", encoding="utf-8")

    rows = probe_local_harnesses(
        tmp_path,
        str(binary.parent),
        _BIN_DIRS,
        now=_NOW,
        environ={"HOME": str(tmp_path)},
        cli_runner=subprocess.run,
        model_prober=_stub_model_prober,
    )
    row = {candidate.harness: candidate for candidate in rows}[Harness.CODEX]

    assert row.status == status
    assert reason in row.reason
    assert "fixture-unreadable-store" not in row.reason


@pytest.mark.parametrize("mode", ["live", "api_key"])
def test_codex_probe_reports_available_without_proactive_refresh_when_account_is_live(
    tmp_path: Path, mode: str
) -> None:
    binary = _external_cli(tmp_path, "bin", "codex")
    _install_codex_app_server_fixture(binary, mode=mode)

    rows = probe_local_harnesses(
        tmp_path,
        str(binary.parent),
        _BIN_DIRS,
        now=_NOW,
        environ={"HOME": str(tmp_path)},
        cli_runner=subprocess.run,
        model_prober=probe_cli_models,
    )
    row = {candidate.harness: candidate for candidate in rows}[Harness.CODEX]

    assert row.status == "available"
    assert "sk-fixture" not in row.reason
    assert [model.id for model in row.models] == ["gpt-6.1-sol"]


def test_probe_home_is_the_user_account_home_not_a_provider_home(tmp_path: Path) -> None:
    user_home = tmp_path / "account"
    provider_home = tmp_path / ".claude"
    user_home.mkdir()
    provider_home.mkdir()
    for name in ("claude", "codex", "agy"):
        _ = _external_cli(user_home, ".local/bin", name)
    seen_envs: dict[str, dict[str, str]] = {}

    def runner(
        argv: list[str], *, capture_output: bool, text: bool, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout
        name = Path(argv[0]).name
        seen_envs[name] = dict(env)
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Not logged in")

    _ = probe_local_harnesses(
        user_home,
        str(tmp_path / "empty-bin"),
        _BIN_DIRS,
        now=_NOW,
        environ={"HOME": str(provider_home), "MEIVA_NODE_HOME": str(tmp_path / "host-home")},
        cli_runner=runner,
        model_prober=_stub_model_prober,
    )

    for name in ("claude", "codex", "agy"):
        assert seen_envs[name]["HOME"] == str(user_home)
        assert seen_envs[name]["HOME"] != str(provider_home)
        assert seen_envs[name]["MEIVA_NODE_HOME"] == str(tmp_path / "host-home")
