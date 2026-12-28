"""Exercise the real filesystem transaction, with a fake login session and toolchain."""

from __future__ import annotations

import json
import plistlib
import stat
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.paths import permissions_helper_socket
from base.paths.tests.fake_scratch import FakeScratch
from base.paths.tests.homes import short_unit_home as short_unit_home
from meiva_meta_harness.desktop.permissions_helper import (
    launchd_job,
    lifecycle,
    report_update,
    signing_identity,
)
from meiva_meta_harness.desktop.permissions_helper.tests.scripted_helper import (
    ScriptedHelper,
    serve,
)
from meiva_meta_harness.desktop.permissions_helper.tests.support import (
    helper_install_env,
    launchctl_reply,
)
from meiva_meta_harness.desktop.permissions_helper.tests.test_permissions_helper import (
    certificate_dr,
    fake_identity_reply,
    stage_bundle,
    write_agent_plist,
    write_current_build_state,
)


class Login:
    def __init__(self, root: Path, *, installed: bool = True) -> None:
        self.scratch = FakeScratch(root)
        self.bundle = stage_bundle(root, exe_present=installed, identity=installed)
        self.env = helper_install_env(self.bundle.build_env(self.run))
        self.facts = self.env.build.facts
        self.plist = launchd_job.helper_job_plist_path(self.bundle.home, facts=self.facts)
        self.state = self.bundle.app_dir / "build-state.json"
        self.exe = lifecycle.app_executable(self.bundle.app)
        self.loaded = installed
        self.failure = ""
        self.events: list[str] = []
        self.wrapped: dict[Path, tuple[list[str], int | None]] = {}
        self.loaded_programs: dict[Path, str] = {}
        self.wrapped_events: list[tuple[str, str, bytes]] = []
        self.started: list[tuple[bytes, bytes, bytes]] = []
        self.staged: Path | None = None
        if installed:
            write_current_build_state(self.bundle.app, "old", dr=certificate_dr())
            self.plist.parent.mkdir(parents=True)
            _ = self.plist.write_bytes(b"old plist")

    def contents(self) -> tuple[bytes, bytes, bytes]:
        return self.exe.read_bytes(), self.state.read_bytes(), self.plist.read_bytes()

    def run(
        self, cmd: Sequence[str], /, *, timeout: float, capture_output: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        assert timeout > 0 and capture_output
        argv = list(cmd)
        result = subprocess.CompletedProcess(argv, 0, b"", b"")
        tool = Path(cmd[0]).name
        if tool == "launchctl":
            return self.launchd(argv, result)
        if identity := fake_identity_reply(argv, app_dir=self.bundle.app_dir):
            self.events.append(cmd[1])
            return identity
        if tool == "swiftc":
            self.events.append("compile")
            assert "-O" in cmd and Path(cmd[-1]).parent != self.bundle.app_dir
            _ = Path(cmd[-1]).write_bytes(b"new helper")
        elif tool == "codesign":
            self.codesign(argv, result)
        else:
            assert tool == "openssl"
        if self.events[-1] == self.failure:
            result.returncode = 1
            result.stderr = b"stage failed"
        return result

    def codesign(self, argv: list[str], result: subprocess.CompletedProcess[bytes]) -> None:
        self.events.append(argv[1])
        if argv[1] == "--force":
            assert str(signing_identity.keychain_path(self.bundle.app_dir)) in argv
            self.staged = Path(argv[-1])
            assert self.staged != self.bundle.app
        elif argv[1] == "-d":
            changed = self.failure == "identity" and Path(argv[-1]) == self.staged
            dr = certificate_dr() + (" changed" if changed else "")
            result.stdout = f"designated => {dr}\n".encode()

    def wrap(self, label: str, executable: Path, *, pid: int, loaded: bool = True) -> None:
        path = self.plist.with_name(f"{label}.plist")
        argv = [str(executable), "--run", "--", "/bin/sh", "-c", "exit 0"]
        _ = path.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": argv}))
        if loaded:
            self.wrapped[path] = (argv, pid)

    def wrapped_launchd(
        self, cmd: list[str], result: subprocess.CompletedProcess[bytes]
    ) -> subprocess.CompletedProcess[bytes]:
        step = cmd[1]
        path = self.plist.parent / f"{cmd[2].split('/')[-1]}.plist"
        if step == "bootstrap":
            path = Path(cmd[3])
        if step == "print":
            if path not in self.wrapped:
                query = launchctl_reply(cmd, loaded=False)
                assert query is not None
                return query
            argv, pid = self.wrapped[path]
            block = "".join(f"\t\t{arg}\n" for arg in argv)
            program = self.loaded_programs.get(path, argv[0])
            lines = f"\tprogram = {program}\n\targuments = {{\n{block}\t}}\n"
            if pid is not None:
                lines += f"\tpid = {pid}\n"
            result.stdout = lines.encode()
            return result
        self.wrapped_events.append((step, path.stem, self.exe.read_bytes()))
        if step == "bootout":
            del self.wrapped[path]
        if step == "bootstrap":
            argv = [str(self.exe), "--run", "--", "/bin/sh", "-c", "exit 0"]
            self.wrapped[path] = (argv, None)
        return result

    def launchd(
        self, cmd: list[str], result: subprocess.CompletedProcess[bytes]
    ) -> subprocess.CompletedProcess[bytes]:
        target = f"{self.facts.domain}/{self.plist.stem}"
        if cmd[2] not in (self.facts.domain, target) or (
            cmd[1] == "bootstrap" and Path(cmd[3]) != self.plist
        ):
            return self.wrapped_launchd(cmd, result)
        self.events.append(cmd[1])
        if cmd[1] == "print":
            assert cmd[2] in (self.facts.domain, target)
            loaded = self.loaded if cmd[2] == target else self.failure != "headless"
            query = launchctl_reply(cmd, loaded=loaded)
            assert query is not None
            return query
        if cmd[1] == "bootout":
            assert cmd[2:] == [target]
            return self.bootout(cmd, result)
        assert cmd[1:] == ["bootstrap", self.facts.domain, str(self.plist)]
        assert not self.loaded
        self.started.append(self.contents())
        if self.failure == "bootstrap" and len(self.started) == 1:
            result.returncode = 5
        else:
            self.loaded = True
        return result

    def bootout(
        self, cmd: list[str], result: subprocess.CompletedProcess[bytes]
    ) -> subprocess.CompletedProcess[bytes]:
        if self.failure == "rollback" and self.started:
            result.returncode = 5
            return result
        self.loaded = False
        if self.failure == "swap":
            assert self.staged is not None
            _ = self.staged.rename(self.staged.with_suffix(".missing"))
        if self.failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 30)
        return result

    def ping(self) -> dict[str, bool]:
        self.events.append("ping")
        return {
            "pong": self.loaded
            and (self.failure not in ("ping", "rollback") or len(self.started) > 1)
        }

    def reconcile(self, *, allow_provision: bool = False) -> lifecycle.ReconcileResult:
        return lifecycle.reconcile_helper(
            helper=serve(ScriptedHelper(ping=self.ping)),
            env=self.env,
            scratch=self.scratch,
            allow_provision=allow_provision,
        )


def test_signed_stage_precedes_retirement(unit_home: Path) -> None:
    login = Login(unit_home)
    result = login.reconcile()
    assert result.status == "rebuilt" and result.dr_preserved
    assert result.source_hash == login.bundle.source_hash()
    assert login.exe.read_bytes() == b"new helper"
    assert stat.S_IMODE(login.plist.stat().st_mode) == 0o600
    assert login.started == [login.contents()]
    assert login.events.index("compile") < login.events.index("--force")
    assert (
        login.events.index("--force")
        < login.events.index("--verify")
        < login.events.index("bootout")
    )
    assert (
        login.events.index("-d") < login.events.index("bootout") < login.events.index("bootstrap")
    )
    assert login.events[-1] == "ping"
    assert login.staged and not login.staged.parent.exists()
    assert not list(login.bundle.app_dir.glob(".stage-*"))


@pytest.mark.parametrize("bootstrap_fails", [False, True])
def test_rebuild_restarts_wrapped_jobs_only_while_replacing_image(
    unit_home: Path, *, bootstrap_fails: bool
) -> None:
    login = Login(unit_home)
    old_image = login.exe.read_bytes()
    bridge = "meiva.bridge.test"
    web = "meiva.web.test"
    login.wrap(bridge, login.exe, pid=1234)
    login.wrap(web, login.exe, pid=1235)
    login.wrap(
        "meiva.bridge.foreign",
        unit_home / "other" / login.exe.relative_to(login.bundle.app_dir),
        pid=1236,
    )
    login.wrap("meiva.bridge.stopped", login.exe, pid=1237, loaded=False)
    login.wrap("meiva.bridge.program-override", login.exe, pid=1238)
    login.loaded_programs[login.plist.with_name("meiva.bridge.program-override.plist")] = (
        "/bin/false"
    )
    if bootstrap_fails:
        login.failure = "bootstrap"
        with pytest.raises(lifecycle.PermissionsHelperBuildError, match="helper activation failed"):
            _ = login.reconcile()
    else:
        assert login.reconcile().status == "rebuilt"
    restored_image = old_image if bootstrap_fails else b"new helper"
    assert login.exe.read_bytes() == restored_image
    assert login.wrapped_events == [
        ("bootout", bridge, old_image),
        ("bootout", web, old_image),
        ("bootstrap", web, restored_image),
        ("kickstart", web, restored_image),
        ("bootstrap", bridge, restored_image),
        ("kickstart", bridge, restored_image),
    ]
    if not bootstrap_fails:
        login.wrapped_events.clear()
        assert login.reconcile().status == "current"
        assert not login.wrapped_events


def test_rebuild_refuses_to_stop_its_own_wrapped_ancestor(unit_home: Path) -> None:
    login = Login(unit_home)
    old_image = login.exe.read_bytes()
    login.wrap("meiva.host.test", login.exe, pid=1234)
    login.env = replace(
        login.env, build=replace(login.env.build, caller_pids=lambda: frozenset({1234}))
    )
    with pytest.raises(RuntimeError, match="outside that tree"):
        _ = login.reconcile()
    assert login.exe.read_bytes() == old_image
    assert not login.wrapped_events
    assert "bootout" not in login.events


def test_next_pass_checks_once_and_keeps_the_running_job(unit_home: Path) -> None:
    login = Login(unit_home)
    assert login.reconcile().status == "rebuilt"
    login.events.clear()
    assert login.reconcile().status == "current"
    assert login.events.count("ping") == 1
    assert set(login.events) == {"print", "--verify", "ping"}


def test_current_repairs_writable_plist_without_reloading(unit_home: Path) -> None:
    login = Login(unit_home)
    assert login.reconcile().status == "rebuilt"
    original = login.contents()
    login.plist.chmod(0o664)
    login.events.clear()
    assert login.reconcile().status == "current"
    assert stat.S_IMODE(login.plist.stat().st_mode) == 0o600
    assert login.contents() == original
    assert login.loaded and set(login.events) == {"print", "--verify", "ping"}


@pytest.mark.parametrize(
    "failure", ["compile", "--force", "--verify", "identity", "missing", "locked", "headless"]
)
def test_preflight_failure_cannot_retire_or_change_installed_identity(
    unit_home: Path, failure: str
) -> None:
    login = Login(unit_home)
    old = login.contents()
    login.failure = failure
    if failure == "missing":
        signing_identity.keychain_path(login.bundle.app_dir).unlink()
    if failure == "locked":
        signing_identity.password_path(login.bundle.app_dir).unlink()
    with pytest.raises(lifecycle.PermissionsHelperBuildError):
        _ = login.reconcile(allow_provision=True)
    assert login.loaded and login.contents() == old
    assert {"bootout", "bootstrap", "create-keychain"}.isdisjoint(login.events)
    if failure in ("missing", "locked", "headless"):
        assert "compile" not in login.events


@pytest.mark.parametrize("failure", ["swap", "bootstrap", "ping", "timeout"])
def test_post_retirement_failure_recovers_exact_previous_installation(
    unit_home: Path, failure: str
) -> None:
    login = Login(unit_home)
    old = login.contents()
    login.failure = failure
    with pytest.raises(lifecycle.PermissionsHelperBuildError):
        _ = login.reconcile()
    assert login.loaded and login.contents() == old
    assert login.started[-1] == old
    if failure in ("bootstrap", "ping"):
        assert login.started[0][0] == b"new helper"
    if failure == "ping":
        assert login.events.count("bootout") == 2


def test_only_plist_changed_reloads_without_signing(unit_home: Path) -> None:
    login = Login(unit_home)
    write_current_build_state(login.bundle.app, login.bundle.source_hash(), dr=certificate_dr())
    old = login.contents()
    assert login.reconcile().status == "reloaded"
    assert login.contents()[:2] == old[:2]
    assert login.plist.read_bytes() != old[2]
    assert "bootout" in login.events and "compile" not in login.events


def test_foreign_socket_refused_before_staging(unit_home: Path) -> None:
    login = Login(unit_home)
    sock = permissions_helper_socket(login.bundle.home, login.env.helper_port)
    foreign = write_agent_plist(login.plist.parent, "com.meiva.permissions-helper.other", str(sock))
    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="foreign"):
        _ = login.reconcile()
    assert foreign.exists() and login.loaded
    assert {"bootout", "compile"}.isdisjoint(login.events)


def test_platform_and_unprovisioned_drill_do_not_install(unit_home: Path) -> None:
    login = Login(unit_home, installed=False)
    original = login.env
    linux = replace(login.facts, platform="linux")
    login.env = replace(original, build=replace(original.build, facts=linux))
    assert login.reconcile(allow_provision=True).status == "not_applicable"
    assert login.events == []
    login.env = original
    assert login.reconcile().status == "skipped_unprovisioned"
    assert not login.bundle.app_dir.exists() and not login.plist.parent.exists()
    result = login.reconcile(allow_provision=True)
    assert result.status == "rebuilt" and login.loaded
    assert "create-keychain" in login.events and "bootout" not in login.events


def test_lost_record_does_not_authorize_replacing_a_certificate(unit_home: Path) -> None:
    login = Login(unit_home)
    login.state.unlink()
    signing_identity.keychain_path(login.bundle.app_dir).unlink()
    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="is gone"):
        _ = login.reconcile(allow_provision=True)
    assert login.loaded and "create-keychain" not in login.events


def test_command_reports_identity_and_emits_parseable_failure(
    unit_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    login = Login(unit_home)

    def invoke(*, as_json: bool) -> int:
        return report_update(
            helper=serve(ScriptedHelper(ping=login.ping)),
            env=login.env,
            scratch=login.scratch,
            allow_provision=True,
            as_json=as_json,
        )

    assert invoke(as_json=True) == 0
    assert object_of(json.loads, capsys.readouterr().out) == {
        "status": "rebuilt",
        "source_hash": login.bundle.source_hash(),
        "dr_preserved": True,
    }
    assert invoke(as_json=False) == 0
    line = capsys.readouterr().out
    assert "current" in line and login.bundle.source_hash()[:12] in line
    assert "designated requirement preserved" in line
    login.failure = "headless"
    assert invoke(as_json=True) == 1
    error = object_of(json.loads, capsys.readouterr().out)
    assert is_object_dict(error) and error["status"] == "error"
    assert "Aqua" in str(error["error"])


@pytest.mark.parametrize("failure", ["", "headless"])
def test_release_writes_a_private_result_file_on_success_and_error(
    unit_home: Path, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    login = Login(unit_home)
    login.failure = failure
    out = unit_home / "helper.json"
    code = report_update(
        helper=serve(ScriptedHelper(ping=login.ping)),
        env=login.env,
        scratch=login.scratch,
        allow_provision=False,
        as_json=False,
        out=out,
    )
    assert capsys.readouterr() == ("", "")
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    result = object_of(json.loads, out.read_text(encoding="utf-8"))
    assert is_object_dict(result)
    if failure:
        assert code == 1 and result["status"] == "error" and "Aqua" in str(result["error"])
    else:
        assert code == 0 and result["status"] == "rebuilt"
        assert result["source_hash"] == login.bundle.source_hash()
        assert result["dr_preserved"] is True


def test_failed_rollback_bootout_preserves_running_image_and_backups(unit_home: Path) -> None:
    login = Login(unit_home)
    old = login.contents()
    login.failure = "rollback"
    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="recovery failed") as failure:
        _ = login.reconcile()
    assert login.loaded and login.started == [login.contents()]
    assert login.exe.read_bytes() == b"new helper"
    [backup] = login.bundle.app_dir.glob(".stage-*-backup")
    assert str(backup) in str(failure.value)
    assert lifecycle.app_executable(backup / login.bundle.app.name).read_bytes() == old[0]
    assert (backup / login.state.name).read_bytes() == old[1]
    assert (backup / login.plist.name).read_bytes() == old[2]


def test_stale_ad_hoc_record_cannot_override_installed_certificate(unit_home: Path) -> None:
    login = Login(unit_home)
    write_current_build_state(login.bundle.app, "old")
    signing_identity.keychain_path(login.bundle.app_dir).unlink()
    with pytest.raises(lifecycle.PermissionsHelperBuildError):
        _ = login.reconcile()
    assert {"bootout", "create-keychain", "compile"}.isdisjoint(login.events)


@pytest.mark.parametrize("pid", [None, 10, 11])
def test_only_an_exact_lingering_job_can_receive_a_signal(unit_home: Path, pid: int | None) -> None:
    login = Login(unit_home)
    signals: list[int] = []
    job = launchd_job.LoadedHelper(pid) if pid is not None else None
    with pytest.raises(RuntimeError, match="still running"):
        launchd_job.wait_for_helper_exit(
            login.exe,
            app_dir=login.bundle.app_dir,
            timers=login.env.build.timers,
            job=job,
            pids_for=lambda _: [10, 12],
            terminate=lambda target, _exe, _parent: signals.append(target),
        )
    assert signals == ([10] if pid == 10 else [])


def test_failure_with_a_loaded_job_and_missing_plist_restores_absence(unit_home: Path) -> None:
    login = Login(unit_home)
    login.plist.unlink()
    original = login.exe.read_bytes(), login.state.read_bytes()
    login.failure = "bootstrap"
    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="activation failed"):
        _ = login.reconcile()
    assert login.loaded and not login.plist.exists()
    assert login.started[-1][:2] == original


def test_first_bootstrap_failure_leaves_no_partial_installation(unit_home: Path) -> None:
    login = Login(unit_home, installed=False)
    login.failure = "bootstrap"
    with pytest.raises(lifecycle.PermissionsHelperBuildError, match="activation failed"):
        _ = login.reconcile(allow_provision=True)
    assert not login.loaded and not login.plist.exists()
    assert not login.state.exists() and not login.bundle.app.exists()
    assert signing_identity.keychain_path(login.bundle.app_dir).exists()
