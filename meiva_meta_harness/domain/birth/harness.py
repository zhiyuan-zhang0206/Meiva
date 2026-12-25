from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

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
)
from base.host.env.processes import ProcessHomes, probe_environment
from base.paths.home import home_from_env
from base.paths.host_home import host_home
from meiva_meta_harness.domain.birth.harness_cli_login import (
    HARNESS_BINARIES,
    CliRunner,
    LoginEvidence,
    cli_login,
)
from meiva_meta_harness.domain.birth.harness_model_probe import ModelProber, probe_cli_models
from meiva_meta_harness.domain.model.harness_models import CatalogProbeResult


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
# meiva:link meiva_meta_harness/docs/agents/harness/harness.md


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


def _resolved_user_home(user_home: Path | None, environ: Mapping[str, str]) -> Path:
    if user_home is not None:
        return user_home
    env_home = environ.get("HOME")
    if env_home:
        return Path(env_home)
    raise ValueError("probe_local_harnesses requires user_home or HOME in environ")


def _probe_catalog_and_account(
    harness: Harness,
    path: str,
    *,
    user_home: Path,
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
        user_home=user_home,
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
    user_home: Path,
    path_env: str | None,
    bin_dirs: Sequence[str],
    *,
    now: datetime,
    environ: Mapping[str, str],
    cli_runner: CliRunner | None = None,
    model_prober: ModelProber = probe_cli_models,
) -> HarnessProbe:
    binary = HARNESS_BINARIES[harness]
    path, on_path = locate_harness_binary(
        binary, home=user_home, path_env=path_env, bin_dirs=bin_dirs
    )
    if path is None:
        searched = ", ".join(
            entry if Path(entry).is_absolute() else f"~/{entry}" for entry in bin_dirs
        )
        return HarnessProbe(
            harness, "unavailable", f"the {binary} command was not found on PATH or in {searched}"
        )
    installed = f"installed at {path}" if on_path else f"installed at {path} (not on PATH)"
    env = probe_environment(
        harness.value,
        environ=environ,
        homes=ProcessHomes(
            user_home,
            host_home(environ, user_home=user_home),
            home_from_env(environ, user_home=user_home),
        ),
    )
    cli_evidence = cli_login(harness, path, runner=cli_runner, environment=env, now=now)
    if cli_evidence.signed_in is True:
        probed = _probe_catalog_and_account(
            harness,
            path,
            user_home=user_home,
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
            evidence=cli_evidence,
            probed=probed,
        )
    if cli_evidence.signed_in is False:
        return HarnessProbe(
            harness,
            "unavailable",
            f"{installed}; not signed in: {cli_evidence.detail}. Run {binary} once and sign in",
            path,
            on_path,
        )
    return HarnessProbe(
        harness,
        "unknown",
        f"{installed}; login state unknown: {cli_evidence.detail}. "
        f"Run {binary} once in a terminal to confirm it is signed in",
        path,
        on_path,
    )


# meiva:note
# The probe asks each CLI and reads no stored credential file; it starts no session and
# spends no model quota, and a sign-in or model catalogue it cannot prove stays `unknown`
# rather than being guessed either way.
# meiva:link meiva_meta_harness/docs/agents/harness/harness.md
def probe_local_harnesses(
    user_home: Path | None = None,
    path_env: str | None = None,
    bin_dirs: Sequence[str] | None = None,
    *,
    now: datetime,
    environ: Mapping[str, str],
    cli_runner: CliRunner | None = None,
    model_prober: ModelProber = probe_cli_models,
) -> list[HarnessProbe]:
    resolved_home = _resolved_user_home(user_home, environ)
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
