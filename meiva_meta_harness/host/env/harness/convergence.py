# meiva:note
# Local external harness CLI convergence: installs missing CLIs at latest and
# performs upgrade-only native updates with fail-closed verification and rollback,
# without interrupting running agent processes.
# meiva:link base/lm/harness/docs/cli-convergence.md

from __future__ import annotations

import shlex
import shutil
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from base.host.env.harness_binaries import locate_harness_binary
from base.native_process.os_platform import file_lock
from meiva_meta_harness.host.env.harness.artifacts import default_in_use_paths
from meiva_meta_harness.host.env.harness.catalog import (
    AUTO_UPDATE_CLIS,
    CATALOG,
    ConvergenceReport,
    HarnessSpec,
    HarnessUpdateOutcome,
    OutcomeStatus,
    UpdateSource,
    is_upgrade_or_equal,
    parse_cli_version,
)
from meiva_meta_harness.host.env.harness.policy import (
    CLAUDE_VERSION_RETENTION as CLAUDE_VERSION_RETENTION,
)
from meiva_meta_harness.host.env.harness.policy import CommandResult as CommandResult
from meiva_meta_harness.host.env.harness.policy import InUseInspector as InUseInspector
from meiva_meta_harness.host.env.harness.policy import ShellRunner as ShellRunner
from meiva_meta_harness.host.env.harness.policy import native_update_env
from meiva_meta_harness.host.env.harness.updaters import (
    update_native_cli,
    update_npm,
    update_staged,
)

__all__ = [
    "CLAUDE_VERSION_RETENTION",
    "CommandResult",
    "ConvergenceReport",
    "HarnessUpdateOutcome",
    "InUseInspector",
    "OutcomeStatus",
    "ShellRunner",
    "UpdateSource",
    "converge_local_harness_clis",
]


def _missing_prerequisite(
    harness: HarnessSpec, *, is_install: bool, path_env: str | None
) -> str | None:
    if harness.installer.native_update_args and not is_install:
        return None
    needed = "npm" if harness.installer.kind == "npm" else "curl"
    return needed if shutil.which(needed, path=path_env) is None else None


# meiva:note
# npm writes every file of a global package again even when it installs the version that is already
# there, and `codex update` runs such an install. The Host takes new files for an update and reopens
# the sessions that run them, so a current package must not be installed again. Without an answer
# from the registry the update runs as usual.
# meiva:link base/lm/harness/docs/cli-convergence.md
def _npm_package_is_current(
    harness: HarnessSpec,
    current_version: str,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
) -> bool:
    if harness.installer.kind != "npm" or not current_version:
        return False
    answer = run_shell(
        f"npm view {harness.installer.target} version",
        timeout=60.0,
        env=native_update_env(exec_env, harness),
    )
    latest = parse_cli_version(answer.stdout) if answer.ok else ""
    return bool(latest) and is_upgrade_or_equal(latest, current_version)


def _dispatch_harness_update(
    *,
    harness: HarnessSpec,
    found: str | None,
    current_version: str,
    user_home: Path,
    search_path: str | None,
    bin_dirs: Sequence[str] | None,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
    backup_dir: Path,
    log_file: Path,
    now: datetime,
    source: UpdateSource,
    inspect_in_use: InUseInspector,
) -> HarnessUpdateOutcome:
    if found is not None and _npm_package_is_current(harness, current_version, exec_env, run_shell):
        return HarnessUpdateOutcome(
            cli=harness.cli,
            status="up_to_date",
            previous_version=current_version,
            installed_version=current_version,
            binary_path=found,
        )
    if found is not None and harness.installer.native_update_args:
        return update_native_cli(
            harness=harness,
            found=found,
            current_version=current_version,
            user_home=user_home,
            search_path=search_path,
            bin_dirs=bin_dirs,
            exec_env=exec_env,
            run_shell=run_shell,
            log_file=log_file,
            now=now,
            source=source,
            inspect_in_use=inspect_in_use,
        )
    if harness.installer.supports_staged_dir:
        return update_staged(
            harness=harness,
            found_path=user_home / ".local" / "bin" / harness.binary,
            current_version=current_version,
            exec_env=exec_env,
            run_shell=run_shell,
            backup_dir=backup_dir,
            log_file=log_file,
            now=now,
            source=source,
        )
    if harness.installer.kind == "script":
        return update_native_cli(
            harness=harness,
            found=None,
            current_version=current_version,
            user_home=user_home,
            search_path=search_path,
            bin_dirs=bin_dirs,
            exec_env=exec_env,
            run_shell=run_shell,
            log_file=log_file,
            now=now,
            source=source,
            inspect_in_use=inspect_in_use,
        )
    return update_npm(
        harness=harness,
        found=found,
        current_version=current_version,
        user_home=user_home,
        search_path=search_path,
        bin_dirs=bin_dirs,
        exec_env=exec_env,
        run_shell=run_shell,
        backup_dir=backup_dir,
        log_file=log_file,
        now=now,
        source=source,
    )


def converge_local_harness_clis(
    *,
    user_home: Path,
    meiva_home: Path,
    now: datetime,
    source: UpdateSource,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
    harnesses: Sequence[HarnessSpec] | None = None,
    install_missing: bool = True,
    bin_dirs: Sequence[str] | None = None,
    inspect_in_use: InUseInspector | None = None,
) -> ConvergenceReport:
    lock_path = meiva_home / "run" / "harness-cli-update.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with file_lock(lock_path, timeout_s=120.0):
        search_path = exec_env.get("PATH")
        in_use_inspector: InUseInspector = (
            inspect_in_use
            if inspect_in_use is not None
            else lambda versions_dir: default_in_use_paths(versions_dir, path_env=search_path)
        )
        targets = (
            tuple(CATALOG[name] for name in AUTO_UPDATE_CLIS) if harnesses is None else harnesses
        )
        outcomes: list[HarnessUpdateOutcome] = []
        backup_dir = meiva_home / "backups" / "harness-cli"
        log_file = meiva_home / "onboarding" / "install-log.jsonl"

        for harness in targets:
            found, _ = locate_harness_binary(
                harness.binary, home=user_home, path_env=search_path, bin_dirs=bin_dirs
            )
            if found is None and not install_missing:
                outcomes.append(HarnessUpdateOutcome(cli=harness.cli, status="skipped_absent"))
                continue

            current_version = ""
            if found is not None:
                ver_res = run_shell(f"{shlex.quote(found)} --version", timeout=30.0, env=exec_env)
                current_version = (
                    parse_cli_version(f"{ver_res.stdout}\n{ver_res.stderr}") if ver_res.ok else ""
                )

            missing_tool = _missing_prerequisite(
                harness, is_install=found is None, path_env=search_path
            )
            if missing_tool is not None:
                outcomes.append(
                    HarnessUpdateOutcome(
                        cli=harness.cli,
                        status="failed",
                        previous_version=current_version,
                        binary_path=found or "",
                        detail=f"missing prerequisite {missing_tool}",
                    )
                )
                continue

            outcomes.append(
                _dispatch_harness_update(
                    harness=harness,
                    found=found,
                    current_version=current_version,
                    user_home=user_home,
                    search_path=search_path,
                    bin_dirs=bin_dirs,
                    exec_env=exec_env,
                    run_shell=run_shell,
                    backup_dir=backup_dir,
                    log_file=log_file,
                    now=now,
                    source=source,
                    inspect_in_use=in_use_inspector,
                )
            )

        return ConvergenceReport(outcomes=tuple(outcomes))
