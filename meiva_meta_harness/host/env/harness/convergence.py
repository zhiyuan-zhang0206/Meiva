# meiva:note
# Local external harness CLI convergence: installs missing CLIs at latest and
# performs upgrade-only native updates with fail-closed verification and rollback,
# without interrupting running agent processes.
# meiva:link base/lm/harness/docs/cli-convergence.md

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from base.host.env.harness_binaries import locate_harness_binary
from base.host.env.processes import NETWORK_PROXY_KEYS, TEMP_DIR_KEYS
from base.native_process.os_platform import file_lock
from meiva_meta_harness.host.env.harness.catalog import (
    AUTO_UPDATE_CLIS,
    CATALOG,
    ConvergenceReport,
    HarnessSpec,
    HarnessUpdateOutcome,
    OutcomeStatus,
    UpdateSource,
    install_command,
    is_upgrade_or_equal,
    parse_cli_version,
    staged_install_command,
    version_key,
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

CLAUDE_VERSION_RETENTION = 2

_BASE_UPDATE_ENV_KEYS: frozenset[str] = (
    frozenset({"PATH", "HOME"}) | frozenset(TEMP_DIR_KEYS) | NETWORK_PROXY_KEYS
)
_CLI_HOME_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "codex": ("CODEX_HOME",),
    "agy": ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"),
}
_VERSION_FILENAME_PATTERN = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$")
_SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class ShellRunner(Protocol):
    def __call__(
        self, command: str, *, timeout: float, env: Mapping[str, str]
    ) -> CommandResult: ...


class InUseInspector(Protocol):
    def __call__(self, versions_dir: Path, /) -> set[Path] | None: ...


def _npm_recovery_command(harness: HarnessSpec, version: str, *, prefix: str = "") -> str:
    if harness.installer.kind != "npm":
        raise ValueError(f"npm recovery requires npm installer; got {harness.cli}")
    if not version:
        raise ValueError(f"npm recovery requires a non-empty version; got {version!r}")
    where = f" --prefix {prefix}" if prefix else ""
    return f"npm install -g{where} {harness.installer.target}@{shlex.quote(version)}"


def _missing_required_flags(help_text: str, required_flags: tuple[str, ...]) -> tuple[str, ...]:
    missing: list[str] = []
    for flag in required_flags:
        pattern = rf"(?<![A-Za-z0-9_-]){re.escape(flag)}(?![A-Za-z0-9_-])"
        if re.search(pattern, help_text) is None:
            missing.append(flag)
    return tuple(missing)


def _redact(text: str) -> str:
    return _SECRET_PATTERN.sub("sk-***", text)


def _native_update_env(exec_env: Mapping[str, str], harness: HarnessSpec) -> dict[str, str]:
    """Keep only non-secret path, home, CLI home, temp, and proxy keys for native updates."""
    allowed = _BASE_UPDATE_ENV_KEYS | frozenset(_CLI_HOME_ENV_KEYS.get(harness.cli, ()))
    return {k: v for k, v in exec_env.items() if k in allowed}


def _default_in_use_paths(versions_dir: Path, *, path_env: str | None) -> set[Path] | None:
    """Return resolved paths under versions_dir held open by any process, or None if unavailable."""
    lsof = shutil.which("lsof", path=path_env)
    if lsof is None:
        return None
    try:
        proc = subprocess.run(  # noqa: S603 — fixed lsof argv inspecting version binaries
            [lsof, "-Fn", "+D", str(versions_dir)],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # lsof exits 1 with empty output when no process holds a file open; any stderr or other
    # exit status means inspection was incomplete, so callers must skip pruning.
    if proc.returncode == 0:
        found: set[Path] = set()
        for line in proc.stdout.splitlines():
            if line.startswith("n"):
                found.add(Path(line[1:]).resolve())
        return found
    if proc.returncode == 1 and not proc.stdout.strip() and not proc.stderr.strip():
        return set()
    return None


def _atomic_symlink_replace(link_path: Path, target: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=link_path.parent, prefix=f".{link_path.name}.rollback-")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.unlink()
        tmp_path.symlink_to(target)
        tmp_path.replace(link_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _create_same_dir_backup(found_path: Path) -> Path | None:
    """Copy a regular file to a sibling temp path so rollback via replace() is atomic."""
    if not (found_path.is_file() and not found_path.is_symlink()):
        return None
    fd, tmp_name = tempfile.mkstemp(dir=found_path.parent, prefix=f".{found_path.name}.backup-")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(found_path, tmp_path)
        return tmp_path
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _append_install_log(
    log_file: Path,
    *,
    now: datetime,
    harness: HarnessSpec,
    status: OutcomeStatus,
    previous_version: str,
    installed_version: str,
    method: str,
    source: UpdateSource,
    previous_target: str = "",
    flags_ok: bool | None = None,
    rolled_back: bool = False,
    detail: str = "",
) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, object] = {
        "at": now.isoformat(timespec="seconds"),
        "harness": harness.cli,
        "status": status,
        "previous": previous_version,
        "installed": installed_version,
        "previous_target": previous_target,
        "flags_ok": flags_ok,
        "rolled_back": rolled_back,
        "method": method,
        "source": source,
        "detail": _redact(detail),
    }
    with log_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def _backup_binary(
    found_path: Path, backup_dir: Path, cli: str, current_version: str
) -> Path | None:
    if not (found_path.is_file() and not found_path.is_symlink()):
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"{cli}-{current_version or 'unknown'}.bak"
    shutil.copy2(found_path, backup_path)
    return backup_path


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
    missing = _missing_required_flags(
        f"{help_res.stdout}\n{help_res.stderr}", harness.required_flags
    )
    if missing:
        missing_list = ", ".join(missing)
        return False, f"missing required CLI flags: {missing_list}"
    return True, ""


def _prune_claude_versions(
    versions_dir: Path,
    *,
    retain_count: int,
    protected_paths: frozenset[Path],
    inspect_in_use: InUseInspector,
) -> tuple[Path, ...]:
    if not versions_dir.is_dir():
        return ()
    candidates = [
        entry
        for entry in versions_dir.iterdir()
        if entry.is_file()
        and not entry.is_symlink()
        and _VERSION_FILENAME_PATTERN.fullmatch(entry.name) is not None
    ]
    if len(candidates) <= retain_count:
        return ()
    in_use = inspect_in_use(versions_dir)
    if in_use is None:
        return ()
    ranked = sorted(candidates, key=lambda p: version_key(p.name), reverse=True)
    keep: set[Path] = {p.resolve() for p in ranked[:retain_count]}
    keep.update(p.resolve() for p in protected_paths)
    keep.update(p.resolve() for p in in_use)
    removed: list[Path] = []
    for candidate in ranked:
        if candidate.resolve() in keep:
            continue
        candidate.unlink(missing_ok=True)
        removed.append(candidate)
    return tuple(removed)


def _claude_versions_dir(binary_path: Path, user_home: Path) -> Path:
    resolved = binary_path.resolve()
    if resolved.parent.name == "versions" and resolved.parent.parent.name == "claude":
        return resolved.parent
    return user_home / ".local" / "share" / "claude" / "versions"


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


def _update_staged(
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
                detail = _redact(err.strip())
                _append_install_log(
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

            _backup_binary(found_path, backup_dir, harness.cli, current_version)
            staged_bin = Path(stage_dir) / harness.binary
            staged_bin.replace(found_path)

            _append_install_log(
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
        detail = _redact(f"staging failed: {exc}")
        _append_install_log(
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
                _atomic_symlink_replace(found_path, previous_target)
                return True, f" (rolled back symlink to {previous_target})"
        except OSError as exc:
            return False, f" (symlink rollback failed: {exc})"
    if same_dir_backup is not None and same_dir_backup.is_file():
        try:
            same_dir_backup.replace(found_path)
            return True, " (restored previous binary from backup)"
        except OSError as exc:
            return False, f" (backup restore failed: {exc})"
    if harness.installer.kind == "npm" and current_version:
        prefix = _npm_prefix_override(harness, user_home, exec_env, run_shell)
        rb_cmd = _npm_recovery_command(harness, current_version, prefix=prefix)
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
    versions_dir = _claude_versions_dir(verify_path_obj, user_home)
    _prune_claude_versions(
        versions_dir,
        retain_count=CLAUDE_VERSION_RETENTION,
        protected_paths=frozenset(protected),
        inspect_in_use=inspect_in_use,
    )


def _update_native_cli(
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
    update_env = _native_update_env(exec_env, harness)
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
            same_dir_backup = _create_same_dir_backup(found_path)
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
            _append_install_log(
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
        detail = _redact(f"{error_reason}{rollback_note}")
        _append_install_log(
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
            backup_path.replace(found)
            return True, " (restored previous binary from backup)"
        except OSError as rb_exc:
            return False, f" (backup restore failed: {rb_exc})"
    if current_version:
        rb_cmd = _npm_recovery_command(harness, current_version, prefix=prefix)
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


def _update_npm(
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
        _backup_binary(Path(found), backup_dir, harness.cli, current_version)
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
        _append_install_log(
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
    detail = _redact(f"{error_reason}{rollback_note}")
    _append_install_log(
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
        env=_native_update_env(exec_env, harness),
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
        return _update_native_cli(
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
        return _update_staged(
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
        return _update_native_cli(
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
    return _update_npm(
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
            else lambda versions_dir: _default_in_use_paths(versions_dir, path_env=search_path)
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
