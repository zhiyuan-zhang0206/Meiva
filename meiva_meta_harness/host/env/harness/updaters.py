# meiva:note
# Shell-driven harness CLI install/update strategies (staged, native, and npm) with
# fail-closed version and required-flag verification plus rollback.
# meiva:link base/lm/harness/docs/cli-convergence.md

from __future__ import annotations

import os
import shlex
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from base.host.env.harness_binaries import locate_harness_binary
from meiva_meta_harness.host.env.harness.artifacts import (
    append_install_log,
    atomic_symlink_replace,
    backup_binary,
    claude_versions_dir,
    create_same_dir_backup,
    prune_claude_versions,
)
from meiva_meta_harness.host.env.harness.catalog import (
    HarnessSpec,
    HarnessUpdateOutcome,
    UpdateSource,
    install_command,
    is_upgrade_or_equal,
    parse_cli_version,
    staged_install_command,
)
from meiva_meta_harness.host.env.harness.policy import (
    CLAUDE_VERSION_RETENTION,
    CommandResult,
    InUseInspector,
    ShellRunner,
    missing_required_flags,
    native_update_env,
    npm_recovery_command,
    redact_secrets,
)


def _verify_required_flags(
    *,
    binary_path: str,
    harness: HarnessSpec,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
) -> tuple[bool, str]:
    if not harness.required_flags:
        return True, ""
    help_res = run_shell(f"{shlex.quote(binary_path)} --help", timeout=30.0, env=exec_env)
    if not help_res.ok:
        detail = help_res.stderr.strip() or f"--help exited {help_res.exit_code}"
        return False, f"flag verification failed: {detail}"
    missing = missing_required_flags(
        f"{help_res.stdout}\n{help_res.stderr}", harness.required_flags
    )
    if missing:
        missing_list = ", ".join(missing)
        return False, f"missing required CLI flags: {missing_list}"
    return True, ""


def _npm_prefix_override(
    harness: HarnessSpec, user_home: Path, exec_env: Mapping[str, str], run_shell: ShellRunner
) -> str:
    if harness.installer.kind != "npm":
        return ""
    root_res = run_shell("npm root -g", timeout=30.0, env=exec_env)
    root_dir = root_res.stdout.strip() if root_res.ok else ""
    if not root_dir or not os.access(root_dir, os.W_OK):
        return shlex.quote(str(user_home / ".local"))
    return ""


def _verify_staged_binary(
    *,
    harness: HarnessSpec,
    stage_dir: str,
    current_version: str,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
) -> tuple[str, str | None]:
    cmd = staged_install_command(harness, stage_dir)
    stage_res = run_shell(cmd, timeout=600.0, env=exec_env)
    if not stage_res.ok:
        return "", stage_res.stderr or "staging command failed"

    staged_bin = Path(stage_dir) / harness.binary
    if not staged_bin.is_file():
        return "", f"staged binary {staged_bin} was not created"
    staged_bin.chmod(0o755)

    verify_res = run_shell(f"{shlex.quote(str(staged_bin))} --version", timeout=30.0, env=exec_env)
    if not verify_res.ok:
        return "", verify_res.stderr or "staged verification failed"

    installed_ver = parse_cli_version(f"{verify_res.stdout}\n{verify_res.stderr}")
    if not installed_ver:
        return "", "staged verification failed: could not parse version"
    if not is_upgrade_or_equal(current_version, installed_ver):
        return (
            installed_ver,
            f"refused downgrade: got {installed_ver!r}, current is {current_version!r}",
        )

    return installed_ver, None


def update_staged(
    *,
    harness: HarnessSpec,
    found_path: Path,
    current_version: str,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
    backup_dir: Path,
    log_file: Path,
    now: datetime,
    source: UpdateSource,
) -> HarnessUpdateOutcome:
    found = str(found_path)
    method = f"staged:{harness.installer.target}"
    try:
        found_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            dir=found_path.parent, prefix=f".{harness.cli}-stage-"
        ) as stage_dir:
            installed_ver, err = _verify_staged_binary(
                harness=harness,
                stage_dir=stage_dir,
                current_version=current_version,
                exec_env=exec_env,
                run_shell=run_shell,
            )
            if err is not None:
                detail = redact_secrets(err.strip())
                append_install_log(
                    log_file,
                    now=now,
                    harness=harness,
                    status="failed",
                    previous_version=current_version,
                    installed_version=installed_ver,
                    method=method,
                    source=source,
                    detail=detail,
                )
                return HarnessUpdateOutcome(
                    cli=harness.cli,
                    status="failed",
                    previous_version=current_version,
                    binary_path=found,
                    detail=detail,
                )

            if current_version and installed_ver == current_version:
                return HarnessUpdateOutcome(
                    cli=harness.cli,
                    status="up_to_date",
                    previous_version=current_version,
                    installed_version=installed_ver,
                    binary_path=found,
                )

            _ = backup_binary(found_path, backup_dir, harness.cli, current_version)
            staged_bin = Path(stage_dir) / harness.binary
            _ = staged_bin.replace(found_path)

            append_install_log(
                log_file,
                now=now,
                harness=harness,
                status="updated",
                previous_version=current_version,
                installed_version=installed_ver,
                method=method,
                source=source,
            )
            return HarnessUpdateOutcome(
                cli=harness.cli,
                status="updated",
                previous_version=current_version,
                installed_version=installed_ver,
                binary_path=found,
            )
    except Exception as exc:
        detail = redact_secrets(f"staging failed: {exc}")
        append_install_log(
            log_file,
            now=now,
            harness=harness,
            status="failed",
            previous_version=current_version,
            installed_version="",
            method=method,
            source=source,
            detail=detail,
        )
        return HarnessUpdateOutcome(
            cli=harness.cli,
            status="failed",
            previous_version=current_version,
            binary_path=found,
            detail=detail,
        )


def _rollback_native_update(
    *,
    harness: HarnessSpec,
    found_path: Path,
    previous_target: str,
    same_dir_backup: Path | None,
    current_version: str,
    user_home: Path,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
) -> tuple[bool, str]:
    if previous_target:
        try:
            current_target = str(found_path.readlink()) if found_path.is_symlink() else None
            if current_target != previous_target:
                atomic_symlink_replace(found_path, previous_target)
                return True, f" (rolled back symlink to {previous_target})"
        except OSError as exc:
            return False, f" (symlink rollback failed: {exc})"
    if same_dir_backup is not None and same_dir_backup.is_file():
        try:
            _ = same_dir_backup.replace(found_path)
            return True, " (restored previous binary from backup)"
        except OSError as exc:
            return False, f" (backup restore failed: {exc})"
    if harness.installer.kind == "npm" and current_version:
        prefix = _npm_prefix_override(harness, user_home, exec_env, run_shell)
        rb_cmd = npm_recovery_command(harness, current_version, prefix=prefix)
        rb_res = run_shell(rb_cmd, timeout=600.0, env=exec_env)
        return (
            rb_res.ok,
            f" (reinstalled previous version {current_version}: {'ok' if rb_res.ok else 'failed'})",
        )
    if previous_target:
        return False, " (symlink unchanged)"
    return False, ""


def _verify_native_update(
    *,
    harness: HarnessSpec,
    action_res: CommandResult,
    cmd: str,
    verify_path: str,
    current_version: str,
    update_env: Mapping[str, str],
    run_shell: ShellRunner,
) -> tuple[str, bool | None, str]:
    if not action_res.ok:
        return "", None, action_res.stderr.strip() or f"{cmd} exited {action_res.exit_code}"
    if not verify_path:
        return "", None, f"{harness.binary} binary was not found after update"
    verify_res = run_shell(f"{shlex.quote(verify_path)} --version", timeout=30.0, env=update_env)
    if not verify_res.ok:
        return "", None, verify_res.stderr.strip() or "--version verification failed"
    installed_ver = parse_cli_version(f"{verify_res.stdout}\n{verify_res.stderr}")
    if not installed_ver:
        return "", None, "version verification failed: could not parse version"
    if not is_upgrade_or_equal(current_version, installed_ver):
        return (
            installed_ver,
            None,
            f"refused downgrade: got {installed_ver!r}, current is {current_version!r}",
        )
    if not harness.required_flags:
        return installed_ver, None, ""
    flags_ok, flags_detail = _verify_required_flags(
        binary_path=verify_path,
        harness=harness,
        exec_env=update_env,
        run_shell=run_shell,
    )
    return installed_ver, flags_ok, "" if flags_ok else flags_detail


def _post_native_success(
    *,
    harness: HarnessSpec,
    verify_path: str,
    previous_resolved: Path | None,
    user_home: Path,
    inspect_in_use: InUseInspector,
) -> None:
    if harness.cli != "claude":
        return
    verify_path_obj = Path(verify_path)
    protected: set[Path] = {verify_path_obj.resolve()}
    if previous_resolved is not None:
        protected.add(previous_resolved)
    versions_dir = claude_versions_dir(verify_path_obj, user_home)
    _ = prune_claude_versions(
        versions_dir,
        retain_count=CLAUDE_VERSION_RETENTION,
        protected_paths=frozenset(protected),
        inspect_in_use=inspect_in_use,
    )


def update_native_cli(
    *,
    harness: HarnessSpec,
    found: str | None,
    current_version: str,
    user_home: Path,
    search_path: str | None,
    bin_dirs: Sequence[str] | None,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
    log_file: Path,
    now: datetime,
    source: UpdateSource,
    inspect_in_use: InUseInspector,
) -> HarnessUpdateOutcome:
    update_env = native_update_env(exec_env, harness)
    is_install = found is None
    previous_target = ""
    previous_resolved: Path | None = None
    same_dir_backup: Path | None = None
    found_path = Path(found) if found is not None else None

    if found_path is not None:
        if found_path.is_symlink():
            previous_target = str(found_path.readlink())
            previous_resolved = found_path.resolve()
        else:
            same_dir_backup = create_same_dir_backup(found_path)
        cmd = shlex.join([str(found_path), *harness.installer.native_update_args])
        method = f"native:{' '.join(harness.installer.native_update_args)}"
    else:
        cmd = install_command(harness)
        method = f"{harness.installer.kind}:{harness.installer.target}"

    try:
        action_res = run_shell(cmd, timeout=600.0, env=update_env)
        new_found, _ = locate_harness_binary(
            harness.binary, home=user_home, path_env=search_path, bin_dirs=bin_dirs
        )
        verify_path = new_found if new_found is not None else (found or "")
        installed_ver, flags_ok, error_reason = _verify_native_update(
            harness=harness,
            action_res=action_res,
            cmd=cmd,
            verify_path=verify_path,
            current_version=current_version,
            update_env=update_env,
            run_shell=run_shell,
        )

        if not error_reason:
            _post_native_success(
                harness=harness,
                verify_path=verify_path,
                previous_resolved=previous_resolved,
                user_home=user_home,
                inspect_in_use=inspect_in_use,
            )
            if not is_install and current_version and installed_ver == current_version:
                return HarnessUpdateOutcome(
                    cli=harness.cli,
                    status="up_to_date",
                    previous_version=current_version,
                    installed_version=installed_ver,
                    binary_path=verify_path,
                )
            append_install_log(
                log_file,
                now=now,
                harness=harness,
                status="updated",
                previous_version=current_version,
                installed_version=installed_ver,
                method=method,
                source=source,
                previous_target=previous_target,
                flags_ok=flags_ok,
                rolled_back=False,
            )
            return HarnessUpdateOutcome(
                cli=harness.cli,
                status="updated",
                previous_version=current_version,
                installed_version=installed_ver,
                binary_path=verify_path,
            )

        rolled_back = False
        rollback_note = ""
        if found_path is not None:
            rolled_back, rollback_note = _rollback_native_update(
                harness=harness,
                found_path=found_path,
                previous_target=previous_target,
                same_dir_backup=same_dir_backup,
                current_version=current_version,
                user_home=user_home,
                exec_env=update_env,
                run_shell=run_shell,
            )
        detail = redact_secrets(f"{error_reason}{rollback_note}")
        append_install_log(
            log_file,
            now=now,
            harness=harness,
            status="failed",
            previous_version=current_version,
            installed_version=installed_ver,
            method=method,
            source=source,
            previous_target=previous_target,
            flags_ok=flags_ok,
            rolled_back=rolled_back,
            detail=detail,
        )
        return HarnessUpdateOutcome(
            cli=harness.cli,
            status="failed",
            previous_version=current_version,
            installed_version=installed_ver,
            binary_path=verify_path,
            detail=detail,
        )
    finally:
        if same_dir_backup is not None:
            same_dir_backup.unlink(missing_ok=True)


def _rollback_npm(
    *,
    harness: HarnessSpec,
    found: str | None,
    current_version: str,
    backup_path: Path | None,
    prefix: str,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
) -> tuple[bool, str]:
    if found is not None and backup_path is not None and backup_path.is_file():
        try:
            _ = backup_path.replace(found)
            return True, " (restored previous binary from backup)"
        except OSError as rb_exc:
            return False, f" (backup restore failed: {rb_exc})"
    if current_version:
        rb_cmd = npm_recovery_command(harness, current_version, prefix=prefix)
        rb_res = run_shell(rb_cmd, timeout=600.0, env=exec_env)
        return (
            rb_res.ok,
            f" (reinstalled previous version {current_version}: {'ok' if rb_res.ok else 'failed'})",
        )
    return False, ""


def _verify_npm_install(
    *,
    harness: HarnessSpec,
    install_res: CommandResult,
    cmd: str,
    verify_path: str,
    current_version: str,
    exec_env: Mapping[str, str],
    run_shell: ShellRunner,
) -> tuple[str, str]:
    if not install_res.ok:
        return "", install_res.stderr.strip() or f"{cmd} exited {install_res.exit_code}"
    if not verify_path:
        return "", f"{harness.binary} binary was not found after install"
    verify_res = run_shell(f"{shlex.quote(verify_path)} --version", timeout=30.0, env=exec_env)
    if not verify_res.ok:
        return "", verify_res.stderr.strip() or "--version verification failed"
    installed_ver = parse_cli_version(f"{verify_res.stdout}\n{verify_res.stderr}")
    if not installed_ver:
        return "", "version verification failed: could not parse version"
    if not is_upgrade_or_equal(current_version, installed_ver):
        return (
            installed_ver,
            f"refused downgrade: got {installed_ver!r}, current is {current_version!r}",
        )
    return installed_ver, ""


def update_npm(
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
) -> HarnessUpdateOutcome:
    prefix = _npm_prefix_override(harness, user_home, exec_env, run_shell)
    backup_path = (
        backup_binary(Path(found), backup_dir, harness.cli, current_version)
        if found is not None
        else None
    )
    cmd = install_command(harness, prefix=prefix)
    method = f"{harness.installer.kind}:{harness.installer.target}@latest"
    install_res = run_shell(cmd, timeout=600.0, env=exec_env)

    new_found, _ = locate_harness_binary(
        harness.binary, home=user_home, path_env=search_path, bin_dirs=bin_dirs
    )
    verify_path = new_found if new_found is not None else (found or "")
    installed_ver, error_reason = _verify_npm_install(
        harness=harness,
        install_res=install_res,
        cmd=cmd,
        verify_path=verify_path,
        current_version=current_version,
        exec_env=exec_env,
        run_shell=run_shell,
    )

    if not error_reason:
        if found is not None and current_version and installed_ver == current_version:
            return HarnessUpdateOutcome(
                cli=harness.cli,
                status="up_to_date",
                previous_version=current_version,
                installed_version=installed_ver,
                binary_path=verify_path,
            )
        append_install_log(
            log_file,
            now=now,
            harness=harness,
            status="updated",
            previous_version=current_version,
            installed_version=installed_ver,
            method=method,
            source=source,
        )
        return HarnessUpdateOutcome(
            cli=harness.cli,
            status="updated",
            previous_version=current_version,
            installed_version=installed_ver,
            binary_path=verify_path,
        )

    rolled_back, rollback_note = _rollback_npm(
        harness=harness,
        found=found,
        current_version=current_version,
        backup_path=backup_path,
        prefix=prefix,
        exec_env=exec_env,
        run_shell=run_shell,
    )
    detail = redact_secrets(f"{error_reason}{rollback_note}")
    append_install_log(
        log_file,
        now=now,
        harness=harness,
        status="failed",
        previous_version=current_version,
        installed_version=installed_ver,
        method=method,
        source=source,
        rolled_back=rolled_back,
        detail=detail,
    )
    return HarnessUpdateOutcome(
        cli=harness.cli,
        status="failed",
        previous_version=current_version,
        installed_version=installed_ver,
        binary_path=verify_path,
        detail=detail,
    )
