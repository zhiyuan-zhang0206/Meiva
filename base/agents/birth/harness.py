from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from base.agents.birth.harness_cli_login import (
    HARNESS_BINARIES,
    CliRunner,
    LoginEvidence,
    cli_environment,
    cli_login,
)
from base.agents.birth.harness_model_probe import ModelProber, probe_cli_models
from base.agents.model.harness_models import CatalogProbeResult
from base.api_contracts.agent_contract import (
    Harness,
    HarnessAdapterKind,
    HarnessStatus,
    ProbedHarnessModel,
    harness_adapter_facts,
)
from base.host.env.harness_binaries import (
    HARNESS_BIN_DIRS,
    locate_harness_binary,
    resolve_user_home,
)


class HarnessProbe(NamedTuple):
    harness: Harness
    status: HarnessStatus
    reason: str
    binary: str | None = None
    on_path: bool = False
    models: tuple[ProbedHarnessModel, ...] = ()


# meiva:note
# Install directories a user-level CLI lands in even when the process PATH is
# trimmed. Agents start without the interactive shell profile, so a missing PATH
# entry alone is not proof that the harness is absent.
# meiva:link base/agents/docs/harness/harness.md


_EXTERNAL_HARNESSES = tuple(
    harness
    for harness in Harness
    if harness_adapter_facts(harness).kind is HarnessAdapterKind.EXTERNAL_CLI
)


_UNPROBED = set(_EXTERNAL_HARNESSES) - set(HARNESS_BINARIES)
if _UNPROBED:
    raise RuntimeError(
        f"harnesses missing a binary probe entry: {sorted(item.value for item in _UNPROBED)}"
    )


# meiva:note
# The variables a harness CLI reads its own credential from. The probe runs the CLI under
# `child_env`, which blanks every credential — so a CLI that answers "no login" while one of these
# is set in this process has answered a different question from the one the launch faces. Reading
# that answer as "signed out" is a claim the probe cannot support; it reports `unknown` instead
# (#6150: a claude_code agent ran a real turn with a key this probe had already declared absent).
# Each CLI is judged only by the variables it reads: a Claude key says nothing about a codex login.
_CREDENTIAL_ENV_NAMES: dict[Harness, tuple[str, ...]] = {
    Harness.CLAUDE_CODE: ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
    Harness.CODEX: ("OPENAI_API_KEY",),
    Harness.ANTIGRAVITY: (),
}


# meiva:note
# Which answer decides the row. A CLI that says "no login" while this process holds a credential the
# probe stripped has described the probe's environment, not the launcher's: `unknown` is the honest
# answer, `available` would be a claim nobody verified, and `unavailable` is what the row used to
# say. Otherwise the CLI's own answer is the only login truth; Meiva never reads its stored files.
def _login_evidence(
    cli_evidence: LoginEvidence,
    withheld: Sequence[str],
) -> LoginEvidence:
    if cli_evidence.signed_in is False and withheld:
        names = ", ".join(withheld)
        return LoginEvidence(
            signed_in=None,
            detail=f"{names} is set in this process but the CLI probe does not see it, and "
            f"{cli_evidence.detail}",
        )
    return cli_evidence


def _withheld_credentials(
    harness: Harness, environ: Mapping[str, str], probe_environment: Mapping[str, str]
) -> tuple[str, ...]:
    return tuple(
        name
        for name in _CREDENTIAL_ENV_NAMES[harness]
        if environ.get(name) and not probe_environment.get(name)
    )


def _resolved_probe_home(home: Path | None, environ: Mapping[str, str]) -> Path:
    if home is not None:
        return home
    env_home = environ.get("HOME")
    if env_home:
        return Path(env_home)
    return resolve_user_home(None)


def _probe_catalog_and_account(
    harness: Harness,
    path: str,
    *,
    home: Path,
    env: Mapping[str, str],
    cli_evidence: LoginEvidence,
    model_prober: ModelProber,
) -> CatalogProbeResult:
    if (
        harness is Harness.ANTIGRAVITY
        and cli_evidence.cli_stdout is None
        and model_prober is probe_cli_models
    ):
        return CatalogProbeResult(error=cli_evidence.detail)
    return model_prober(
        harness,
        path,
        home=home,
        environment=env,
        agy_stdout=cli_evidence.cli_stdout,
    )


def _signed_in_probe_row(
    harness: Harness,
    binary: str,
    path: str,
    *,
    on_path: bool,
    installed: str,
    evidence: LoginEvidence,
    probed: CatalogProbeResult,
) -> HarnessProbe:
    if probed.signed_in is False:
        detail = (probed.error or "login credentials are invalid").rstrip(".")
        return HarnessProbe(
            harness,
            "unavailable",
            f"{installed}; not signed in: {detail}. Run {binary} once and sign in",
            path,
            on_path,
        )
    if probed.models:
        return HarnessProbe(
            harness,
            "available",
            f"{installed}; {evidence.detail}",
            path,
            on_path,
            models=probed.models,
        )
    failure = probed.error or "no models returned"
    return HarnessProbe(
        harness,
        "unknown",
        f"{installed}; {evidence.detail}, but model catalogue probe failed: {failure}",
        path,
        on_path,
    )


def _probe_external(
    harness: Harness,
    home: Path,
    path_env: str | None,
    bin_dirs: Sequence[str],
    *,
    now: datetime,
    environ: Mapping[str, str],
    cli_runner: CliRunner = subprocess.run,
    model_prober: ModelProber = probe_cli_models,
) -> HarnessProbe:
    binary = HARNESS_BINARIES[harness]
    path, on_path = locate_harness_binary(binary, home=home, path_env=path_env, bin_dirs=bin_dirs)
    if path is None:
        searched = ", ".join(
            entry if Path(entry).is_absolute() else f"~/{entry}" for entry in bin_dirs
        )
        return HarnessProbe(
            harness, "unavailable", f"the {binary} command was not found on PATH or in {searched}"
        )
    installed = f"installed at {path}" if on_path else f"installed at {path} (not on PATH)"
    env = cli_environment(environ, home=home, path_env=path_env)
    withheld = _withheld_credentials(harness, environ, env)
    cli_evidence = cli_login(harness, path, runner=cli_runner, environment=env, now=now)
    evidence = _login_evidence(cli_evidence, withheld)
    if evidence.signed_in is True:
        probed = _probe_catalog_and_account(
            harness,
            path,
            home=home,
            env=env,
            cli_evidence=cli_evidence,
            model_prober=model_prober,
        )
        return _signed_in_probe_row(
            harness,
            binary,
            path,
            on_path=on_path,
            installed=installed,
            evidence=evidence,
            probed=probed,
        )
    if evidence.signed_in is False:
        return HarnessProbe(
            harness,
            "unavailable",
            f"{installed}; not signed in: {evidence.detail}. Run {binary} once and sign in",
            path,
            on_path,
        )
    return HarnessProbe(
        harness,
        "unknown",
        f"{installed}; login state unknown: {evidence.detail}. "
        f"Run {binary} once in a terminal to confirm it is signed in",
        path,
        on_path,
    )


# meiva:note
# The probe asks each CLI and reads no stored credential file; it starts no session and
# spends no model quota, and a sign-in or model catalogue it cannot prove stays `unknown`
# rather than being guessed either way.
# meiva:link base/agents/docs/harness/harness.md
def probe_local_harnesses(
    home: Path | None = None,
    path_env: str | None = None,
    bin_dirs: Sequence[str] | None = None,
    *,
    now: datetime,
    environ: Mapping[str, str],
    cli_runner: CliRunner = subprocess.run,
    model_prober: ModelProber = probe_cli_models,
) -> list[HarnessProbe]:
    resolved_home = _resolved_probe_home(home, environ)
    resolved_path_env = environ.get("PATH") if path_env is None else path_env
    resolved_bin_dirs = HARNESS_BIN_DIRS if bin_dirs is None else bin_dirs
    external = list(_EXTERNAL_HARNESSES)
    with ThreadPoolExecutor(max_workers=len(external)) as pool:
        futures = {
            harness: pool.submit(
                _probe_external,
                harness,
                resolved_home,
                resolved_path_env,
                resolved_bin_dirs,
                now=now,
                environ=environ,
                cli_runner=cli_runner,
                model_prober=model_prober,
            )
            for harness in external
        }
        probed_external = {harness: future.result() for harness, future in futures.items()}
    return [
        HarnessProbe(harness, "available", "built-in runtime; needs no external CLI or login")
        if harness_adapter_facts(harness).kind is HarnessAdapterKind.BUILT_IN
        else probed_external[harness]
        for harness in Harness
    ]
