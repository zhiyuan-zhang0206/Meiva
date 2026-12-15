from __future__ import annotations

import io
import json
import subprocess
import tarfile
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy import (
    FleetConfig,
    FleetHostTarget,
    FleetRolloutResult,
    cli,
    deploy_fleet,
    load_fleet_config,
)
from scripts.host_ops.host_deploy.fleet import ArchiveBuilder, Runner, default_runner

_OBJ = TypeAdapter(dict[str, object])
_SAMPLE_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def _sample_host_dict(
    *,
    ssh_target: str | None = "main-mini",
    web_label: str | None = "io.meiva.web.main-mini",
) -> dict[str, object]:
    return {
        "ssh_target": ssh_target,
        "host_home": "/Users/test/.meiva/host",
        "python_bin": "/opt/homebrew/bin/python3.12",
        "uv_bin": "/opt/homebrew/bin/uv",
        "node_bin": "/opt/homebrew/bin/node",
        "pnpm_bin": "/opt/homebrew/bin/pnpm",
        "host_label": "io.meiva.host.main-mini",
        "web_label": web_label,
        "browser_port": 8280,
        "web_port": 8290,
        "health_timeout_s": 15.0,
        "web_health_timeout_s": 20.0,
        "backup_host_db": True,
    }


def _sample_config() -> FleetConfig:
    return FleetConfig(
        hosts={
            "local-air": FleetHostTarget(
                name="local-air",
                ssh_target=None,
                host_home="/Users/test/.meiva/host",
                python_bin="/usr/bin/python3",
                uv_bin="/opt/homebrew/bin/uv",
                node_bin="/opt/homebrew/bin/node",
                pnpm_bin="/opt/homebrew/bin/pnpm",
                host_label="io.meiva.host.air",
                web_label="io.meiva.web.air",
            ),
            "main-mini": FleetHostTarget(
                name="main-mini",
                ssh_target="main-mini",
                host_home="/Users/mini/.meiva/host",
                python_bin="/usr/bin/python3",
                uv_bin="/opt/homebrew/bin/uv",
                node_bin="/opt/homebrew/bin/node",
                pnpm_bin="/opt/homebrew/bin/pnpm",
                host_label="io.meiva.host.main-mini",
                web_label="io.meiva.web.main-mini",
            ),
            "headless": FleetHostTarget(
                name="headless",
                ssh_target="worker-1",
                host_home="/Users/worker/.meiva/host",
                python_bin="/usr/bin/python3",
                uv_bin="/opt/homebrew/bin/uv",
                node_bin="/opt/homebrew/bin/node",
                pnpm_bin="/opt/homebrew/bin/pnpm",
                host_label="io.meiva.host.worker",
                web_label=None,
            ),
        }
    )


def test_load_fleet_config_validates_strictly(tmp_path: Path) -> None:
    cfg_path = tmp_path / "fleet.json"
    _ = cfg_path.write_text(
        json.dumps(
            {
                "hosts": {
                    "local": _sample_host_dict(ssh_target=None, web_label=None),
                    "main-mini": _sample_host_dict(ssh_target="main-mini"),
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = load_fleet_config(cfg_path)
    assert list(cfg.hosts) == ["local", "main-mini"]
    assert cfg.hosts["local"].ssh_target is None
    assert cfg.hosts["local"].web_label is None
    assert cfg.hosts["main-mini"].browser_port == 8280

    bad_payloads: list[tuple[object, type[Exception], str]] = [
        ([], ValueError, "JSON object"),
        ({"hosts": {}, "extra": 1}, ValueError, "Unknown top-level"),
        ({"hosts": {}}, ValueError, "non-empty JSON object"),
        ({"hosts": {"bad host": _sample_host_dict()}}, ValueError, "whitespace"),
        ({"hosts": {"a": {**_sample_host_dict(), "unknown": 1}}}, ValueError, "Unknown keys"),
        (
            {"hosts": {"a": {**_sample_host_dict(), "name": "other"}}},
            ValueError,
            "must match host key",
        ),
        ({"hosts": {"a": {**_sample_host_dict(), "browser_port": 70000}}}, ValueError, "1..65535"),
        ({"hosts": {"a": {**_sample_host_dict(), "web_port": True}}}, TypeError, "integer port"),
        (
            {"hosts": {"a": {**_sample_host_dict(), "health_timeout_s": 0}}},
            ValueError,
            "finite and > 0",
        ),
        ({"hosts": {"a": {**_sample_host_dict(), "backup_host_db": "yes"}}}, TypeError, "boolean"),
        ({"hosts": {"a": {**_sample_host_dict(), "host_home": "   "}}}, ValueError, "non-empty"),
        (
            {"hosts": {"a": {**_sample_host_dict(), "ssh_target": "mini; rm -rf /"}}},
            ValueError,
            "unsafe characters",
        ),
    ]
    for payload, exc_type, match in bad_payloads:
        _ = cfg_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(exc_type, match=match):
            _ = load_fleet_config(cfg_path)


def test_deploy_fleet_dry_run_and_validation(tmp_path: Path) -> None:
    cfg = _sample_config()
    calls: list[list[str]] = []

    def fake_runner(argv: Sequence[str], _stdin: bytes | None = None) -> tuple[int, str, str]:
        calls.append(list(argv))
        if argv[:3] == ["git", "-C", str(tmp_path)] and argv[3] == "rev-parse":
            return 0, _SAMPLE_SHA + "\n", ""
        raise AssertionError(f"Unexpected runner call in dry_run: {argv}")

    with pytest.raises(ValueError, match="At least one of backend or web"):
        _ = deploy_fleet(cfg, repo_path=tmp_path, backend=False, web=False, runner=fake_runner)

    with pytest.raises(ValueError, match="Unknown target host"):
        _ = deploy_fleet(cfg, repo_path=tmp_path, target_names=["nope"], runner=fake_runner)

    def _no_archive(_repo: Path, _sha: str, _sub: str | None = None) -> bytes:
        raise AssertionError("should not archive")

    result = deploy_fleet(
        cfg,
        repo_path=tmp_path,
        ref="origin/main",
        target_names=["local-air", "headless"],
        dry_run=True,
        runner=fake_runner,
        clock=lambda: datetime(2026, 12, 15, 15, 0, tzinfo=UTC),
        archive_builder=_no_archive,
    )
    assert isinstance(result, FleetRolloutResult)
    assert result.ok is True
    assert result.dry_run is True
    assert result.sha == _SAMPLE_SHA
    assert result.release_id == f"rel-{_SAMPLE_SHA[:10]}"
    assert len(calls) == 1
    assert [h.name for h in result.hosts] == ["local-air", "headless"]
    assert result.hosts[0].backend is not None and result.hosts[0].backend.status == "planned"
    assert result.hosts[0].web is not None and result.hosts[0].web.status == "planned"
    assert result.hosts[1].web is not None and result.hosts[1].web.status == "skipped"


def _make_parallel_hooks(
    lock: threading.Lock,
    archive_calls: list[tuple[str, str | None]],
    commands: list[tuple[list[str], bytes | None]],
) -> tuple[ArchiveBuilder, Runner]:
    def fake_archive(_repo: Path, sha: str, subpath: str | None) -> bytes:
        with lock:
            archive_calls.append((sha, subpath))
        return b"web-tar" if subpath == "ui/web" else b"backend-tar"

    def fake_runner(argv: Sequence[str], stdin: bytes | None = None) -> tuple[int, str, str]:
        with lock:
            commands.append((list(argv), stdin))
        if len(argv) >= 4 and argv[0] == "git" and argv[3] == "rev-parse":
            return 0, _SAMPLE_SHA, ""
        if argv[-2:] == ["bash", "-s"]:
            return 0, "MEIVA_DEPLOY_OK:/Users/test/.meiva/host/releases/rel-prev\n", ""
        return 0, "", ""

    return fake_archive, fake_runner


def _assert_parallel_scripts(bash_scripts: list[tuple[list[str], bytes | None]]) -> None:
    script_texts = [(c[1] or b"").decode("utf-8") for c in bash_scripts]
    assert any("uv" in text and "MEIVA_CONFIG_FETCH=skip" in text for text in script_texts)
    assert any("PNPM_BIN" in text and ".next/BUILD_ID" in text for text in script_texts)


def _assert_parallel_fleet_commands(commands: list[tuple[list[str], bytes | None]]) -> None:
    local_extracts = [c for c in commands if c[0][:2] == ["bash", "-c"]]
    ssh_extracts = [c for c in commands if c[0][0] == "ssh" and "bash" in c[0] and "-c" in c[0]]
    bash_scripts = [c for c in commands if c[0][-2:] == ["bash", "-s"]]
    assert len(local_extracts) == 2
    assert len(ssh_extracts) == 3
    assert len(bash_scripts) == 5
    _assert_parallel_scripts(bash_scripts)
    assert any(
        f"tar -xf - -C /Users/mini/.meiva/host/releases/rel-{_SAMPLE_SHA[:10]}/source" in c[0][-1]
        for c in ssh_extracts
    )
    assert any("--strip-components=2" in c[0][-1] for c in ssh_extracts)


def test_deploy_fleet_parallel_backend_and_web(tmp_path: Path) -> None:
    cfg = _sample_config()
    lock = threading.Lock()
    archive_calls: list[tuple[str, str | None]] = []
    commands: list[tuple[list[str], bytes | None]] = []
    fake_archive, fake_runner = _make_parallel_hooks(lock, archive_calls, commands)

    result = deploy_fleet(
        cfg,
        repo_path=tmp_path,
        runner=fake_runner,
        archive_builder=fake_archive,
    )
    assert result.ok is True
    assert archive_calls == [(_SAMPLE_SHA, None), (_SAMPLE_SHA, "ui/web")]
    assert [h.name for h in result.hosts] == ["local-air", "main-mini", "headless"]
    assert result.hosts[2].web is not None and result.hosts[2].web.status == "skipped"
    _assert_parallel_fleet_commands(commands)


def test_deploy_fleet_auto_rollback_and_backend_web_only(tmp_path: Path) -> None:
    cfg = FleetConfig(
        hosts={
            "local-air": _sample_config().hosts["local-air"],
            "main-mini": _sample_config().hosts["main-mini"],
        }
    )

    def failing_runner(argv: Sequence[str], stdin: bytes | None = None) -> tuple[int, str, str]:
        if len(argv) >= 4 and argv[0] == "git" and argv[3] == "rev-parse":
            return 0, _SAMPLE_SHA, ""
        if argv[-2:] == ["bash", "-s"]:
            body = (stdin or b"").decode("utf-8")
            if "HOST_HOME=/Users/mini/.meiva/host" in body and "UV_BIN=" in body:
                return 1, "", "MEIVA_DEPLOY_ROLLED_BACK:/Users/mini/.meiva/host/releases/rel-old\n"
            return 0, "MEIVA_DEPLOY_OK:\n", ""
        return 0, "", ""

    res = deploy_fleet(
        cfg,
        repo_path=tmp_path,
        runner=failing_runner,
        archive_builder=lambda _repo, _sha, _sub=None: b"tar",
    )
    assert res.ok is False
    by_name = {h.name: h for h in res.hosts}
    assert by_name["local-air"].ok is True
    assert by_name["main-mini"].ok is False
    assert by_name["main-mini"].backend is not None
    assert by_name["main-mini"].backend.rolled_back is True
    assert by_name["main-mini"].backend.status == "rolled_back"
    assert by_name["main-mini"].backend.previous_target == "/Users/mini/.meiva/host/releases/rel-old"
    assert by_name["main-mini"].web is not None
    assert by_name["main-mini"].web.status == "skipped"

    web_only = deploy_fleet(
        cfg,
        repo_path=tmp_path,
        backend=False,
        web=True,
        runner=lambda argv, _stdin=None: (
            (0, _SAMPLE_SHA, "") if "rev-parse" in argv else (0, "MEIVA_DEPLOY_OK:\n", "")
        ),
        archive_builder=lambda _repo, _sha, _sub=None: b"web-tar",
    )
    assert web_only.ok is True
    assert all(h.backend is None and h.web is not None and h.web.ok for h in web_only.hosts)


def _make_tar_bytes(rel_path: str, content: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name=rel_path)
        info.size = len(content)
        tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def test_backend_rollout_executes_real_bash_rollback(tmp_path: Path) -> None:
    host_home = tmp_path / "host"
    prev_rel = host_home / "releases" / "rel-0000000000"
    (prev_rel / "source").mkdir(parents=True)
    (host_home / "current").symlink_to(prev_rel)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("python3", "launchctl", "sqlite3"):
        p = fake_bin / tool
        _ = p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)
    curl_bin = fake_bin / "curl"
    _ = curl_bin.write_text("#!/bin/sh\nprintf '503'\nexit 0\n", encoding="utf-8")
    curl_bin.chmod(0o755)

    rel_id = f"rel-{_SAMPLE_SHA[:10]}"
    new_source = host_home / "releases" / rel_id / "source"
    uv_script = fake_bin / "uv"
    _ = uv_script.write_text(
        f"#!/bin/sh\nmkdir -p {new_source}/.venv/bin\n"
        f"cp {fake_bin}/python3 {new_source}/.venv/bin/python\n"
        f"chmod +x {new_source}/.venv/bin/python\n",
        encoding="utf-8",
    )
    uv_script.chmod(0o755)

    target = FleetHostTarget(
        name="local",
        ssh_target=None,
        host_home=str(host_home),
        python_bin=str(fake_bin / "python3"),
        uv_bin=str(uv_script),
        node_bin=str(fake_bin / "node"),
        pnpm_bin=str(fake_bin / "pnpm"),
        host_label="io.meiva.host.test",
        web_label=None,
        health_timeout_s=0.1,
        backup_host_db=False,
        extra_path=f"{fake_bin}:/usr/bin:/bin",
    )
    cfg = FleetConfig(hosts={"local": target})
    tar_bytes = _make_tar_bytes("README.md", b"release\n")

    def runner(argv: Sequence[str], stdin: bytes | None = None) -> tuple[int, str, str]:
        if len(argv) >= 4 and argv[0] == "git" and argv[3] == "rev-parse":
            return 0, _SAMPLE_SHA, ""
        return default_runner(argv, stdin)

    res = deploy_fleet(
        cfg,
        repo_path=tmp_path,
        backend=True,
        web=False,
        runner=runner,
        archive_builder=lambda _repo, _sha, _sub=None: tar_bytes,
    )
    assert res.ok is False
    assert res.hosts[0].backend is not None
    assert res.hosts[0].backend.rolled_back is True
    assert res.hosts[0].backend.status == "rolled_back"
    assert (new_source / "README.md").is_file()
    assert (host_home / "current").resolve() == prev_rel.resolve()
    assert (host_home / "previous").resolve() == prev_rel.resolve()


def _git(*args: str) -> None:
    _ = subprocess.run(["git", *args], check=True, capture_output=True)  # noqa: S603


def test_cli_fleet_subcommand_exit_codes_and_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    host_home = tmp_path / "host"
    cfg_path = tmp_path / "fleet-deploy.json"
    host_cfg = _sample_host_dict(ssh_target=None, web_label=None)
    host_cfg["host_home"] = str(host_home)
    host_cfg["uv_bin"] = "/usr/bin/false"
    _ = cfg_path.write_text(
        json.dumps({"hosts": {"main-mini": host_cfg}}),
        encoding="utf-8",
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", str(repo))
    _git("-C", str(repo), "config", "user.email", "test@example.com")
    _git("-C", str(repo), "config", "user.name", "Test")
    _ = (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git("-C", str(repo), "add", "README.md")
    _git("-C", str(repo), "commit", "-m", "init")

    rc_dry = cli.main(
        [
            "fleet",
            "--config",
            str(cfg_path),
            "--repo",
            str(repo),
            "--ref",
            "HEAD",
            "--targets",
            "main-mini",
            "--backend-only",
            "--dry-run",
        ]
    )
    assert rc_dry == 0
    payload = _OBJ.validate_python(json.loads(capsys.readouterr().out))
    assert payload["ok"] is True
    assert payload["dry_run"] is True

    rc_fail = cli.main(
        [
            "fleet",
            "--config",
            str(cfg_path),
            "--repo",
            str(repo),
            "--ref",
            "HEAD",
            "--backend-only",
        ]
    )
    assert rc_fail == 1
    fail_payload = _OBJ.validate_python(json.loads(capsys.readouterr().out))
    assert fail_payload["ok"] is False

    with pytest.raises(SystemExit):
        _ = cli.main(["fleet", "--backend-only", "--web-only"])


def test_backend_rollout_graceful_restart_real_bash(tmp_path: Path) -> None:
    host_home = tmp_path / "host"
    prev_rel = host_home / "releases" / "rel-0000000000"
    (prev_rel / "source").mkdir(parents=True)
    (host_home / "current").symlink_to(prev_rel)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("python3", "sqlite3"):
        p = fake_bin / tool
        _ = p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)

    state_file = tmp_path / "svc.state"
    _ = state_file.write_text("5555\n", encoding="utf-8")
    call_log = tmp_path / "launchctl.log"
    launchctl_bin = fake_bin / "launchctl"
    _ = launchctl_bin.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{call_log}"\n'
        'case "$1" in\n'
        "  print)\n"
        f'    pid="$(cat "{state_file}" 2>/dev/null || true)"\n'
        '    if [ -n "$pid" ]; then\n'
        '      printf "\\tstate = running\\n\\tpid = %s\\n" "$pid"\n'
        "    else\n"
        '      printf "\\tstate = not running\\n"\n'
        "    fi\n"
        "    ;;\n"
        "  kill)\n"
        f'    : > "{state_file}"\n'
        "    ;;\n"
        "  kickstart)\n"
        f'    echo "6666" > "{state_file}"\n'
        "    ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    launchctl_bin.chmod(0o755)

    curl_bin = fake_bin / "curl"
    _ = curl_bin.write_text("#!/bin/sh\nprintf '200'\nexit 0\n", encoding="utf-8")
    curl_bin.chmod(0o755)

    rel_id = f"rel-{_SAMPLE_SHA[:10]}"
    new_source = host_home / "releases" / rel_id / "source"
    uv_script = fake_bin / "uv"
    _ = uv_script.write_text(
        f"#!/bin/sh\nmkdir -p {new_source}/.venv/bin\n"
        f"cp {fake_bin}/python3 {new_source}/.venv/bin/python\n"
        f"chmod +x {new_source}/.venv/bin/python\n",
        encoding="utf-8",
    )
    uv_script.chmod(0o755)

    target = FleetHostTarget(
        name="local",
        ssh_target=None,
        host_home=str(host_home),
        python_bin=str(fake_bin / "python3"),
        uv_bin=str(uv_script),
        node_bin=str(fake_bin / "node"),
        pnpm_bin=str(fake_bin / "pnpm"),
        host_label="io.meiva.host.test",
        web_label=None,
        health_timeout_s=1.0,
        backup_host_db=False,
        extra_path=f"{fake_bin}:/usr/bin:/bin",
    )
    cfg = FleetConfig(hosts={"local": target})
    tar_bytes = _make_tar_bytes("README.md", b"release\n")

    def runner(argv: Sequence[str], stdin: bytes | None = None) -> tuple[int, str, str]:
        if len(argv) >= 4 and argv[0] == "git" and argv[3] == "rev-parse":
            return 0, _SAMPLE_SHA, ""
        return default_runner(argv, stdin)

    res = deploy_fleet(
        cfg,
        repo_path=tmp_path,
        backend=True,
        web=False,
        runner=runner,
        archive_builder=lambda _repo, _sha, _sub=None: tar_bytes,
    )
    assert res.ok is True
    lines = call_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    assert lines[0].startswith("print gui/")
    assert lines[1].startswith("kill SIGTERM gui/")
    assert lines[2].startswith("print gui/")
    assert lines[3].startswith("kickstart gui/")
    assert not any(" -k " in line for line in lines)


def test_fleet_rollout_script_uses_graceful_sigterm_before_kickstart(tmp_path: Path) -> None:
    cfg = FleetConfig(
        hosts={
            "main-mini": _sample_config().hosts["main-mini"],
        }
    )
    scripts: list[str] = []

    def capture_runner(argv: Sequence[str], stdin: bytes | None = None) -> tuple[int, str, str]:
        if len(argv) >= 4 and argv[0] == "git" and argv[3] == "rev-parse":
            return 0, _SAMPLE_SHA, ""
        if argv[-2:] == ["bash", "-s"]:
            scripts.append((stdin or b"").decode("utf-8"))
            return 0, "MEIVA_DEPLOY_OK:\n", ""
        return 0, "", ""

    res = deploy_fleet(
        cfg,
        repo_path=tmp_path,
        runner=capture_runner,
        archive_builder=lambda _repo, _sha, _sub=None: b"tar",
    )
    assert res.ok is True
    assert len(scripts) == 2
    for text in scripts:
        assert 'launchctl print "$svc"' in text
        assert 'launchctl kill SIGTERM "$svc"' in text
        assert 'launchctl kickstart "$svc"' in text
        assert 'if graceful_restart_service "$TARGET_SVC"' in text
        assert '&& graceful_restart_service "$TARGET_SVC"' in text
        assert 'launchctl kickstart -k "$TARGET_SVC"' not in text
        assert text.index('launchctl kill SIGTERM "$svc"') < text.index(
            'launchctl kickstart -k "$svc"'
        )
