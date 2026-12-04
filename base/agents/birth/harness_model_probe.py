from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import TypeGuard

from base.agents.model.harness_models import (
    CatalogProbeResult,
    classify_codex_account_probe,
    parse_antigravity_models,
    parse_claude_initialize,
    parse_codex_model_list,
)
from base.api_contracts.agent_contract import Harness
from base.host.boundary.untyped import object_of
from base.lm.harness.claude import SECRET_ENV_NAMES as CLAUDE_SECRET_ENV_NAMES
from base.lm.harness.codex import JsonRpcError, TransportClosedError
from base.lm.harness.codex.session import (
    CodexAppServerProbe,
)
from base.lm.harness.codex.session import (
    list_models as list_codex_models,
)
from base.lm.harness.codex.session import (
    probe_account_and_models as probe_codex_account_and_models,
)

CodexSession = Callable[..., Coroutine[object, object, CodexAppServerProbe]]
StdinRunner = Callable[..., "subprocess.CompletedProcess[str]"]
ModelProber = Callable[..., CatalogProbeResult]

_MODEL_PROBE_TIMEOUT_S: dict[Harness, float] = {
    Harness.CLAUDE_CODE: 12.0,
    Harness.CODEX: 10.0,
    Harness.ANTIGRAVITY: 18.0,
}

MODEL_PROBE_RETRY_TIMEOUT_S: dict[Harness, float] = {
    Harness.CODEX: 10.0,
    Harness.ANTIGRAVITY: 8.0,
}


def retry_once_on_timeout[T](harness: Harness, attempt: Callable[[float], T]) -> T:
    try:
        return attempt(_MODEL_PROBE_TIMEOUT_S[harness])
    except TimeoutError:
        return attempt(MODEL_PROBE_RETRY_TIMEOUT_S[harness])


def _decode_timeout_stdout(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw


def _is_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def _json_lines(stdout: str) -> list[dict[str, object]]:
    parsed: list[dict[str, object]] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            item = object_of(json.loads, line)
        except json.JSONDecodeError:
            continue
        if _is_dict(item):
            parsed.append(item)
    return parsed


def _run_cli(
    argv: list[str],
    *,
    stdin_payload: str | None,
    timeout: float,
    env: dict[str, str],
    runner: StdinRunner,
) -> tuple[str | None, str | None]:
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "env": env,
    }
    if stdin_payload is not None:
        kwargs["input"] = stdin_payload
    try:
        done = runner(argv, **kwargs)
    except subprocess.TimeoutExpired as exc:
        partial = _decode_timeout_stdout(exc.stdout)
        if partial.strip():
            return partial, f"`{' '.join(argv[:2])}` timed out after {timeout:.0f}s"
        return None, f"`{' '.join(argv[:2])}` did not answer within {timeout:.0f}s"
    except OSError as exc:
        return None, f"`{' '.join(argv[:2])}` could not run: {exc}"

    if done.returncode != 0 and not done.stdout.strip():
        stderr = done.stderr.strip().splitlines()
        summary = stderr[-1] if stderr else f"exit code {done.returncode}"
        return None, f"`{' '.join(argv[:2])}` failed: {summary}"
    return done.stdout, None


def _probe_codex_models(
    binary: str, *, home: Path, environment: Mapping[str, str]
) -> CatalogProbeResult:
    try:
        page = retry_once_on_timeout(
            Harness.CODEX,
            lambda timeout: asyncio.run(
                list_codex_models(binary, cwd=home, environ=environment, timeout=timeout)
            ),
        )
    except TimeoutError:
        return CatalogProbeResult(error=_codex_timeout_error())
    except (OSError, JsonRpcError, TransportClosedError) as exc:
        return CatalogProbeResult(error=f"codex app-server model probe failed: {exc}")
    return parse_codex_model_list([page])


def _codex_timeout_error() -> str:
    return (
        f"codex app-server model probe timed out after {_MODEL_PROBE_TIMEOUT_S[Harness.CODEX]:.0f}s "
        f"and again after {MODEL_PROBE_RETRY_TIMEOUT_S[Harness.CODEX]:.0f}s"
    )


# meiva:note
# Verifies Codex account status (`account/read` with `refreshToken: False` plus app-server stderr)
# alongside the model list in one session, catching already-used refresh tokens without rotating
# valid ones or spending inference quota.
# meiva:link base/agents/docs/harness/availability.md
def probe_codex_status(
    binary: str,
    *,
    home: Path,
    environment: Mapping[str, str],
    session: CodexSession = probe_codex_account_and_models,
) -> CatalogProbeResult:
    try:
        probe = retry_once_on_timeout(
            Harness.CODEX,
            lambda budget: asyncio.run(
                session(binary, cwd=home, environ=environment, timeout=budget)
            ),
        )
    except TimeoutError:
        return CatalogProbeResult(error=_codex_timeout_error())
    except (OSError, JsonRpcError, TransportClosedError) as exc:
        return CatalogProbeResult(error=f"codex app-server model probe failed: {exc}")

    signed_in, auth_detail = classify_codex_account_probe(
        probe.account_result,
        probe.account_error,
        probe.account_error_code,
        probe.stderr_text,
    )
    if signed_in is False:
        return CatalogProbeResult(
            error=auth_detail or "codex app-server reports no active account",
            signed_in=False,
        )
    if probe.models_page is None:
        return CatalogProbeResult(
            error=auth_detail or "codex app-server returned no model list",
            signed_in=signed_in,
        )
    parsed = parse_codex_model_list([probe.models_page])
    return CatalogProbeResult(
        models=parsed.models,
        error=parsed.error or auth_detail,
        signed_in=signed_in,
    )


def _probe_claude_models(
    binary: str, *, environment: Mapping[str, str], runner: StdinRunner
) -> CatalogProbeResult:
    env = {key: value for key, value in environment.items() if key != "CLAUDECODE"}
    env.update(dict.fromkeys(CLAUDE_SECRET_ENV_NAMES, ""))
    stdin_payload = (
        json.dumps(
            {
                "type": "control_request",
                "request_id": "probe-init",
                "request": {"subtype": "initialize"},
            }
        )
        + "\n"
    )
    stdout, err = _run_cli(
        [
            binary,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
        ],
        stdin_payload=stdin_payload,
        timeout=_MODEL_PROBE_TIMEOUT_S[Harness.CLAUDE_CODE],
        env=env,
        runner=runner,
    )
    if stdout is None:
        return CatalogProbeResult(error=err or "claude initialize produced no output")
    for message in _json_lines(stdout):
        if message.get("type") == "control_response":
            return parse_claude_initialize(message)
    return CatalogProbeResult(error=err or "claude emitted no initialize control_response")


def probe_cli_models(
    harness: Harness,
    binary: str,
    *,
    home: Path,
    environment: Mapping[str, str],
    agy_stdout: str | None = None,
    runner: StdinRunner = subprocess.run,
    timeout: float | None = None,
) -> CatalogProbeResult:
    if harness is Harness.ANTIGRAVITY:
        if agy_stdout is not None:
            return parse_antigravity_models(agy_stdout)
        budget = _MODEL_PROBE_TIMEOUT_S[Harness.ANTIGRAVITY] if timeout is None else timeout
        stdout, err = _run_cli(
            [binary, "models"],
            stdin_payload=None,
            timeout=budget,
            env=dict(environment),
            runner=runner,
        )
        if stdout is None:
            return CatalogProbeResult(error=err or "agy models produced no output")
        return parse_antigravity_models(stdout)
    if harness is Harness.CODEX:
        return _probe_codex_models(binary, home=home, environment=environment)
    if harness is Harness.CLAUDE_CODE:
        return _probe_claude_models(binary, environment=environment, runner=runner)
    raise AssertionError(f"built-in harness {harness.value!r} has no external CLI model probe")
