from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.host.env.harness.catalog import (
    CATALOG,
    CLAUDE_REQUIRED_FLAGS,
    HarnessSpec,
    Installer,
    is_upgrade_or_equal,
    parse_cli_version,
)
from meiva_meta_harness.host.env.harness.convergence import (
    CommandResult,
    converge_local_harness_clis,
)

_ALL_CLAUDE_HELP = "\n".join(f"  {flag}  desc" for flag in CLAUDE_REQUIRED_FLAGS)


class FakeShellRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, float, Mapping[str, str]]] = []
        self.handlers: list[
            tuple[Callable[[str], bool], Callable[[str, Mapping[str, str]], CommandResult]]
        ] = []

    def handle(
        self,
        matcher: Callable[[str], bool] | str,
        handler: (
            Callable[[str], CommandResult]
            | Callable[[str, Mapping[str, str]], CommandResult]
            | CommandResult
        ),
    ) -> None:
        match_fn: Callable[[str], bool] = (
            (lambda cmd: matcher in cmd) if isinstance(matcher, str) else matcher
        )
        handle_fn: Callable[[str, Mapping[str, str]], CommandResult]
        if isinstance(handler, CommandResult):
            result = handler

            def _const(_c: str, _e: Mapping[str, str]) -> CommandResult:
                return result

            handle_fn = _const
        else:
            import inspect

            params = len(inspect.signature(handler).parameters)
            if params == 1:
                one = handler

                def _one(c: str, _e: Mapping[str, str]) -> CommandResult:
                    return one(c)  # type: ignore[call-arg]

                handle_fn = _one
            else:
                handle_fn = handler  # type: ignore[assignment]
        self.handlers.append((match_fn, handle_fn))

    def __call__(self, command: str, *, timeout: float, env: Mapping[str, str]) -> CommandResult:
        self.calls.append((command, timeout, dict(env)))
        for matcher, handler in reversed(self.handlers):
            if matcher(command):
                return handler(command, env)
        return CommandResult(exit_code=0, stdout="", stderr="")


def _no_in_use(_versions_dir: Path) -> set[Path] | None:
    return set()


def _read_log_entry(meiva_home: Path) -> dict[str, object]:
    entry = object_of(
        json.loads, (meiva_home / "onboarding" / "install-log.jsonl").read_text().strip()
    )
    assert is_object_dict(entry)
    return entry


def _make_claude_symlink_layout(
    user_home: Path, versions: tuple[str, ...], active: str
) -> tuple[Path, Path]:
    versions_dir = user_home / ".local" / "share" / "claude" / "versions"
    versions_dir.mkdir(parents=True, exist_ok=True)
    for ver in versions:
        binary = versions_dir / ver
        binary.write_text(f"#!/bin/sh\necho claude {ver}\n")
        binary.chmod(0o755)
    bin_dir = user_home / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / "claude"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(versions_dir / active)
    return link, versions_dir


def test_parse_cli_version() -> None:
    assert parse_cli_version("claude 2.1.322") == "2.1.322"
    assert parse_cli_version("agy version 1.4.2\ncommit abc") == "1.4.2"
    assert parse_cli_version("dsh 0.1.5-rc.3") == "0.1.5-rc.3"
    assert parse_cli_version("no version here") == ""


def test_version_ordering_helpers() -> None:
    assert is_upgrade_or_equal("", "1.0.0") is True
    assert is_upgrade_or_equal("1.0.0", "") is False
    assert is_upgrade_or_equal("2.1.322", "2.1.346") is True
    assert is_upgrade_or_equal("2.1.346", "2.1.346") is True
    assert is_upgrade_or_equal("2.1.346", "2.1.322") is False
    assert is_upgrade_or_equal("1.4.2", "1.4.10") is True


def test_skips_uninstalled_clis_when_install_missing_false(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    user_home.mkdir()
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    absent_spec = HarnessSpec(
        cli="missing_tool",
        runtime=None,
        binary="nonexistent_binary_xyz_123",
        installer=Installer(kind="script", target="https://example.com"),
        config=(),
        stores=(),
    )

    runner = FakeShellRunner()
    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime.now(UTC),
        source="converge",
        exec_env={"PATH": ""},
        run_shell=runner,
        harnesses=[absent_spec],
        install_missing=False,
    )

    assert report.ok is True
    assert len(runner.calls) == 0
    assert len(report.outcomes) == 1
    assert report.outcomes[0].status == "skipped_absent"


def _make_claude_update_handler(
    link: Path,
    versions_dir: Path,
    new_version: str,
    seen_update_env: dict[str, str],
) -> Callable[[str, Mapping[str, str]], CommandResult]:
    def handle_claude(cmd: str, env: Mapping[str, str]) -> CommandResult:
        if cmd.endswith(" update"):
            seen_update_env.update(env)
            new_bin = versions_dir / new_version
            new_bin.write_text(f"#!/bin/sh\necho claude {new_version}\n")
            new_bin.chmod(0o755)
            link.unlink()
            link.symlink_to(new_bin)
            return CommandResult(exit_code=0, stdout=f"Updated to {new_version}\n", stderr="")
        if "--help" in cmd:
            return CommandResult(exit_code=0, stdout=_ALL_CLAUDE_HELP, stderr="")
        if "--version" in cmd:
            ver = link.readlink().name
            return CommandResult(exit_code=0, stdout=f"{ver} (Claude Code)\n", stderr="")
        return CommandResult(exit_code=0, stdout="", stderr="")

    return handle_claude


def test_claude_native_update_preserves_proxy_and_strips_secrets(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    link, versions_dir = _make_claude_symlink_layout(user_home, ("2.1.322",), active="2.1.322")
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    seen_update_env: dict[str, str] = {}
    runner = FakeShellRunner()
    runner.handle(
        "claude", _make_claude_update_handler(link, versions_dir, "2.1.346", seen_update_env)
    )

    allowed_env = {
        "PATH": f"{link.parent}:/usr/bin:/bin",
        "HOME": str(user_home),
        "HTTP_PROXY": "http://proxy.invalid:8080",
        "HTTPS_PROXY": "http://proxy.invalid:8443",
        "ALL_PROXY": "socks5://proxy.invalid:1080",
        "NO_PROXY": "localhost,127.0.0.1",
        "http_proxy": "http://proxy.invalid:8080",
        "https_proxy": "http://proxy.invalid:8443",
        "all_proxy": "socks5://proxy.invalid:1080",
        "no_proxy": "localhost",
    }
    noisy_env = {
        **allowed_env,
        "CLAUDE_CONFIG_DIR": str(user_home / ".claude"),
        "ANTHROPIC_API_KEY": "sk-secret-should-not-leak",
        "OPENAI_API_KEY": "sk-secret-should-not-leak-2",
        "MEIVA_INTERNAL_TOKEN": "should-not-leak",
    }

    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime(2026, 12, 20, 4, 30, tzinfo=UTC),
        source="schedule",
        exec_env=noisy_env,
        run_shell=runner,
        harnesses=[CATALOG["claude"]],
        inspect_in_use=_no_in_use,
    )

    assert report.ok is True
    assert seen_update_env == allowed_env
    assert link.readlink().name == "2.1.346"


def test_claude_native_update_prunes_and_logs_structured_outcome(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    link, versions_dir = _make_claude_symlink_layout(
        user_home, ("2.1.290", "2.1.310", "2.1.322"), active="2.1.322"
    )
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    runner = FakeShellRunner()
    runner.handle("claude", _make_claude_update_handler(link, versions_dir, "2.1.346", {}))

    open_version = (versions_dir / "2.1.290").resolve()
    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime(2026, 12, 20, 4, 30, tzinfo=UTC),
        source="schedule",
        exec_env={"PATH": f"{link.parent}:/usr/bin:/bin"},
        run_shell=runner,
        harnesses=[CATALOG["claude"]],
        inspect_in_use=lambda _dir: {open_version},
    )

    assert report.ok is True
    assert [(o.previous_version, o.installed_version) for o in report.updated] == [
        ("2.1.322", "2.1.346")
    ]
    # Latest 2 (2.1.346, 2.1.322) + open (2.1.290) kept; unused 2.1.310 pruned.
    assert sorted(p.name for p in versions_dir.iterdir()) == ["2.1.290", "2.1.322", "2.1.346"]

    log_entry = _read_log_entry(meiva_home)
    assert {
        k: log_entry[k]
        for k in (
            "harness",
            "status",
            "previous",
            "installed",
            "previous_target",
            "flags_ok",
            "rolled_back",
        )
    } == {
        "harness": "claude",
        "status": "updated",
        "previous": "2.1.322",
        "installed": "2.1.346",
        "previous_target": str(versions_dir / "2.1.322"),
        "flags_ok": True,
        "rolled_back": False,
    }


def test_claude_rolls_back_symlink_when_required_flag_missing(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    link, versions_dir = _make_claude_symlink_layout(user_home, ("2.1.322",), active="2.1.322")
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    def handle_claude(cmd: str) -> CommandResult:
        if cmd.endswith(" update"):
            new_bin = versions_dir / "2.2.0"
            new_bin.write_text("#!/bin/sh\necho 2.2.0\n")
            new_bin.chmod(0o755)
            link.unlink()
            link.symlink_to(new_bin)
            return CommandResult(exit_code=0, stdout="Updated\n", stderr="")
        if "--help" in cmd:
            return CommandResult(
                exit_code=0,
                stdout=_ALL_CLAUDE_HELP.replace("--replay-user-messages", "--removed-flag").replace(
                    "--resume  desc", "--resume-other  desc"
                ),
                stderr="",
            )
        if "--version" in cmd:
            ver = link.readlink().name
            return CommandResult(exit_code=0, stdout=f"{ver}\n", stderr="")
        return CommandResult(exit_code=0, stdout="", stderr="")

    runner = FakeShellRunner()
    runner.handle("claude", handle_claude)

    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime.now(UTC),
        source="schedule",
        exec_env={"PATH": f"{link.parent}:/usr/bin:/bin"},
        run_shell=runner,
        harnesses=[CATALOG["claude"]],
        inspect_in_use=_no_in_use,
    )

    assert report.ok is False
    assert len(report.failed) == 1
    assert "--replay-user-messages" in report.failed[0].detail
    assert "--resume" in report.failed[0].detail
    assert link.readlink() == versions_dir / "2.1.322"

    log_entry = _read_log_entry(meiva_home)
    assert log_entry["status"] == "failed"
    assert log_entry["flags_ok"] is False
    assert log_entry["rolled_back"] is True
    assert log_entry["previous_target"] == str(versions_dir / "2.1.322")


def test_claude_rolls_back_symlink_on_downgrade(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    link, versions_dir = _make_claude_symlink_layout(
        user_home, ("2.1.322", "2.1.346"), active="2.1.346"
    )
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    def handle_claude(cmd: str) -> CommandResult:
        if cmd.endswith(" update"):
            link.unlink()
            link.symlink_to(versions_dir / "2.1.322")
            return CommandResult(exit_code=0, stdout="Switched\n", stderr="")
        if "--version" in cmd:
            ver = link.readlink().name
            return CommandResult(exit_code=0, stdout=f"{ver}\n", stderr="")
        return CommandResult(exit_code=0, stdout=_ALL_CLAUDE_HELP, stderr="")

    runner = FakeShellRunner()
    runner.handle("claude", handle_claude)

    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime.now(UTC),
        source="schedule",
        exec_env={"PATH": f"{link.parent}:/usr/bin:/bin"},
        run_shell=runner,
        harnesses=[CATALOG["claude"]],
        inspect_in_use=_no_in_use,
    )

    assert report.ok is False
    assert "refused downgrade" in report.failed[0].detail
    assert link.readlink() == versions_dir / "2.1.346"


def test_claude_skips_pruning_when_inspector_unavailable(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    link, versions_dir = _make_claude_symlink_layout(
        user_home, ("2.1.290", "2.1.310", "2.1.322"), active="2.1.322"
    )
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    def handle_claude(cmd: str) -> CommandResult:
        if "--help" in cmd:
            return CommandResult(exit_code=0, stdout=_ALL_CLAUDE_HELP, stderr="")
        if "--version" in cmd:
            return CommandResult(exit_code=0, stdout="2.1.322\n", stderr="")
        return CommandResult(exit_code=0, stdout="Already up to date\n", stderr="")

    runner = FakeShellRunner()
    runner.handle("claude", handle_claude)

    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime.now(UTC),
        source="schedule",
        exec_env={"PATH": f"{link.parent}:/usr/bin:/bin"},
        run_shell=runner,
        harnesses=[CATALOG["claude"]],
        inspect_in_use=lambda _dir: None,
    )

    assert report.ok is True
    assert report.outcomes[0].status == "up_to_date"
    assert sorted(p.name for p in versions_dir.iterdir()) == ["2.1.290", "2.1.310", "2.1.322"]


def test_codex_native_update_upgrades_and_strips_secrets(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    bin_dir = user_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    codex_bin = bin_dir / "codex"
    codex_bin.write_text("#!/bin/sh\necho old\n")
    codex_bin.chmod(0o755)
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    installed_version = "0.160.0"
    seen_env: dict[str, str] = {}

    def handle_codex(cmd: str, env: Mapping[str, str]) -> CommandResult:
        nonlocal installed_version
        if cmd.endswith(" update"):
            seen_env.update(env)
            installed_version = "0.168.0"
            codex_bin.write_text("#!/bin/sh\necho new\n")
            return CommandResult(exit_code=0, stdout="Updated\n", stderr="")
        if "--version" in cmd:
            return CommandResult(exit_code=0, stdout=f"codex {installed_version}\n", stderr="")
        return CommandResult(exit_code=0, stdout="", stderr="")

    runner = FakeShellRunner()
    runner.handle("codex", handle_codex)

    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime(2026, 12, 20, 4, 30, tzinfo=UTC),
        source="schedule",
        exec_env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(user_home),
            "CODEX_HOME": str(user_home / ".codex"),
            "HTTPS_PROXY": "http://proxy.invalid:8443",
            "OPENAI_API_KEY": "sk-should-not-leak",
            "CLAUDE_CONFIG_DIR": str(user_home / ".claude"),
        },
        run_shell=runner,
        harnesses=[CATALOG["codex"]],
        bin_dirs=(),
    )

    assert report.ok is True
    assert [(o.previous_version, o.installed_version) for o in report.updated] == [
        ("0.160.0", "0.168.0")
    ]
    assert seen_env == {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(user_home),
        "CODEX_HOME": str(user_home / ".codex"),
        "HTTPS_PROXY": "http://proxy.invalid:8443",
    }
    assert not list(bin_dir.glob(".codex.backup-*"))
    log_entry = _read_log_entry(meiva_home)
    assert log_entry["method"] == "native:update"
    assert log_entry["status"] == "updated"


def test_codex_native_update_refuses_downgrade_and_rolls_back(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    bin_dir = user_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    codex_bin = bin_dir / "codex"
    codex_bin.write_text("#!/bin/sh\necho old\n")
    codex_bin.chmod(0o755)
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    installed_version = "0.168.0"

    def handle_codex(cmd: str) -> CommandResult:
        nonlocal installed_version
        if cmd.endswith(" update"):
            installed_version = "0.160.0"
            codex_bin.write_text("#!/bin/sh\necho older\n")
            return CommandResult(exit_code=0, stdout="ok\n", stderr="")
        if "--version" in cmd:
            return CommandResult(exit_code=0, stdout=f"codex {installed_version}\n", stderr="")
        return CommandResult(exit_code=0, stdout="", stderr="")

    runner = FakeShellRunner()
    runner.handle("codex", handle_codex)

    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime.now(UTC),
        source="schedule",
        exec_env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        run_shell=runner,
        harnesses=[CATALOG["codex"]],
        bin_dirs=(),
    )

    assert report.ok is False
    assert "refused downgrade" in report.failed[0].detail
    assert "restored previous binary from backup" in report.failed[0].detail
    assert codex_bin.read_text() == "#!/bin/sh\necho old\n"
    assert not list(bin_dir.glob(".codex.backup-*"))


def _real_shell(command: str, *, timeout: float, env: Mapping[str, str]) -> CommandResult:
    done = subprocess.run(  # noqa: S603 - the fixture scripts below
        ["/bin/sh", "-c", command],
        env=dict(env),
        timeout=timeout,
        capture_output=True,
        text=True,
        check=False,
    )
    return CommandResult(done.returncode, done.stdout, done.stderr)


def _npm_installed_codex(prefix: Path, npm_view: str) -> Path:
    """Codex 0.180.0 as npm lays it out; its `update` installs the package again, as npm does."""
    package = prefix / "lib" / "node_modules" / "@openai" / "codex"
    (package / "bin").mkdir(parents=True)
    (prefix / "bin").mkdir()
    script = package / "bin" / "codex.js"
    _ = (package / "version").write_text("0.180.0")
    _ = script.write_text(f"""#!/bin/sh
cd {package}
if [ "$1" = update ]; then
    cp bin/codex.js bin/new && mv bin/new bin/codex.js && printf %s "$(npm wanted)" > version
else
    echo "codex-cli $(cat version)"
fi
""")
    npm = prefix / "bin" / "npm"
    _ = npm.write_text(f"""#!/bin/sh
case "$*" in
    "view @openai/codex version") {npm_view} ;;
    wanted) echo 0.181.0 ;;
    *) exit 9 ;;
esac
""")
    for executable in (script, npm):
        executable.chmod(0o755)
    (prefix / "bin" / "codex").symlink_to("../lib/node_modules/@openai/codex/bin/codex.js")
    return script


def _files(prefix: Path) -> dict[str, tuple[int, int, int]]:
    """Every file below `prefix` with what tells the Host that it was replaced."""
    found = {path: path.lstat() for path in prefix.rglob("*")}
    return {str(p): (s.st_ino, s.st_mtime_ns, s.st_size) for p, s in found.items()}


@pytest.mark.parametrize(
    ("npm_view", "status"),
    (
        ("echo 0.180.0", "up_to_date"),
        # A mirror that lags behind.
        ("echo 0.179.0", "up_to_date"),
        ("echo 0.181.0", "updated"),
        ("exit 1", "updated"),
        ("echo", "updated"),
    ),
)
def test_a_current_codex_keeps_its_files(npm_view: str, status: str, tmp_path: Path) -> None:
    prefix, user_home = tmp_path / "prefix", tmp_path / "home"
    user_home.mkdir()
    script = _npm_installed_codex(prefix, npm_view)
    before, script_before = _files(prefix), script.stat().st_ino
    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=tmp_path / "meiva",
        now=datetime(2026, 12, 24, 4, 30, tzinfo=UTC),
        source="schedule",
        exec_env={"PATH": f"{prefix / 'bin'}:/usr/bin:/bin", "HOME": str(user_home)},
        run_shell=_real_shell,
        harnesses=[CATALOG["codex"]],
        bin_dirs=(),
    )
    (outcome,) = report.outcomes
    assert (outcome.status, outcome.previous_version) == (status, "0.180.0")
    if status == "up_to_date":
        assert outcome.installed_version == "0.180.0"
        assert _files(prefix) == before
    else:
        assert outcome.installed_version == "0.181.0"
        assert script.stat().st_ino != script_before


def test_codex_symlink_rollback_uses_npm_recovery(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    bin_dir = user_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    real_entry = tmp_path / "codex.js"
    real_entry.write_text("#!/bin/sh\n")
    real_entry.chmod(0o755)
    codex_link = bin_dir / "codex"
    codex_link.symlink_to(real_entry)
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    installed_version = "0.168.0"
    recovery_cmds: list[str] = []

    def handle_codex(cmd: str) -> CommandResult:
        nonlocal installed_version
        if cmd.endswith(" update"):
            installed_version = "0.160.0"
            return CommandResult(exit_code=0, stdout="ok\n", stderr="")
        if "npm install -g" in cmd:
            recovery_cmds.append(cmd)
            return CommandResult(exit_code=0, stdout="reinstalled\n", stderr="")
        if "npm root -g" in cmd:
            return CommandResult(exit_code=0, stdout=str(tmp_path), stderr="")
        if "--version" in cmd:
            return CommandResult(exit_code=0, stdout=f"codex {installed_version}\n", stderr="")
        return CommandResult(exit_code=0, stdout="", stderr="")

    runner = FakeShellRunner()
    runner.handle(lambda _c: True, handle_codex)

    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime.now(UTC),
        source="schedule",
        exec_env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        run_shell=runner,
        harnesses=[CATALOG["codex"]],
        bin_dirs=(),
    )

    assert report.ok is False
    assert recovery_cmds == ["npm install -g @openai/codex@0.168.0"]
    assert "reinstalled previous version 0.168.0: ok" in report.failed[0].detail


def test_agy_native_update_rolls_back_sibling_backup_on_downgrade(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    bin_dir = user_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    agy_bin = bin_dir / "agy"
    agy_bin.write_text("#!/bin/sh\necho current\n")
    agy_bin.chmod(0o755)
    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    installed_version = "1.5.0"

    def handle_agy(cmd: str) -> CommandResult:
        nonlocal installed_version
        if cmd.endswith(" update"):
            installed_version = "1.4.9"
            agy_bin.write_text("#!/bin/sh\necho older\n")
            return CommandResult(exit_code=0, stdout="Downgraded\n", stderr="")
        if "--version" in cmd:
            return CommandResult(exit_code=0, stdout=f"agy {installed_version}\n", stderr="")
        return CommandResult(exit_code=0, stdout="", stderr="")

    runner = FakeShellRunner()
    runner.handle("agy", handle_agy)

    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime.now(UTC),
        source="schedule",
        exec_env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        run_shell=runner,
        harnesses=[CATALOG["agy"]],
        bin_dirs=(),
    )

    assert report.ok is False
    assert "refused downgrade" in report.failed[0].detail
    assert "restored previous binary from backup" in report.failed[0].detail
    assert agy_bin.read_text() == "#!/bin/sh\necho current\n"
    assert not list(bin_dir.glob(".agy.backup-*"))


def test_default_targets_install_missing_three_clis(tmp_path: Path) -> None:
    user_home = (tmp_path / "home").resolve()
    bin_dir = user_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    npm = bin_dir / "npm"
    npm.write_text("#!/bin/sh\n")
    npm.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/sh\n")
    curl.chmod(0o755)

    meiva_home = (tmp_path / "meiva").resolve()
    meiva_home.mkdir()

    def handle(cmd: str) -> CommandResult:
        if "https://claude.ai/install.sh" in cmd:
            c = bin_dir / "claude"
            c.write_text("#!/bin/sh\n")
            c.chmod(0o755)
            return CommandResult(exit_code=0, stdout="ok\n", stderr="")
        if "@openai/codex@latest" in cmd:
            c = bin_dir / "codex"
            c.write_text("#!/bin/sh\n")
            c.chmod(0o755)
            return CommandResult(exit_code=0, stdout="ok\n", stderr="")
        if "https://antigravity.google/cli/install.sh" in cmd:
            dir_arg = cmd.split("--dir ")[1].strip().strip("'\"")
            staged = Path(dir_arg) / "agy"
            staged.write_text("#!/bin/sh\n")
            staged.chmod(0o755)
            return CommandResult(exit_code=0, stdout="ok\n", stderr="")
        if "claude" in cmd and "--help" in cmd:
            return CommandResult(exit_code=0, stdout=_ALL_CLAUDE_HELP, stderr="")
        if "claude" in cmd and "--version" in cmd:
            return CommandResult(exit_code=0, stdout="2.1.346\n", stderr="")
        if "codex" in cmd and "--version" in cmd:
            return CommandResult(exit_code=0, stdout="0.168.0\n", stderr="")
        if "agy" in cmd and "--version" in cmd:
            return CommandResult(exit_code=0, stdout="1.6.1\n", stderr="")
        if "npm root -g" in cmd:
            return CommandResult(exit_code=0, stdout=str(tmp_path), stderr="")
        return CommandResult(exit_code=0, stdout="", stderr="")

    runner = FakeShellRunner()
    runner.handle(lambda _c: True, handle)

    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=meiva_home,
        now=datetime(2026, 12, 20, 4, 30, tzinfo=UTC),
        source="schedule",
        exec_env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        run_shell=runner,
        bin_dirs=(),
        inspect_in_use=_no_in_use,
    )

    assert report.ok is True
    assert [o.cli for o in report.outcomes] == ["claude", "codex", "agy"]
    assert all(o.status == "updated" for o in report.outcomes)
