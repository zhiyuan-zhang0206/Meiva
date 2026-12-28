import json
import os
import plistlib
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.host.system import local_signing
from base.native_process.loaded_commit import ReleaseRecord
from base.paths import permissions_helper_app_path
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials
from mmhr.host_deploy.config import (
    HostUnitConfig,
    LocalDeployConfig,
    SidecarsConfig,
)
from mmhr.host_deploy.internal import shared_pools
from mmhr.host_deploy.internal.installed import service_kind
from mmhr.host_deploy.plist import (
    SIDECAR_MODULES,
    UnitSpecContext,
    make_unit_context,
    render_unit_content,
)
from mmhr.host_deploy.tests.unit_fixture import units_of


def _run(
    args: Sequence[str],
    env: dict[str, str] | None,
    /,
    *,
    cwd: Path | None = None,
    operation: DeployOperation = DeployOperation.PREFLIGHT,
) -> tuple[int, str]:
    done = subprocess.run(  # noqa: S603 - fixed git argv in a temp dir
        list(args), env=env, cwd=cwd, capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout + done.stderr


def _git(repo: Path, *args: str) -> str:
    rc, out = _run(
        ["git", "-C", str(repo), *args], {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"}
    )
    assert rc == 0, out
    return out.strip()


def _source(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "src"
    repo.mkdir()
    _ = _git(repo, "init", "-q")
    _ = _git(repo, "config", "user.email", "t@example.invalid")
    _ = _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("one\n")
    (repo / "keep.txt").write_text("keep\n")
    _ = _git(repo, "add", "-A")
    _ = _git(repo, "commit", "-qm", "one")
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("two\n")
    _ = _git(repo, "commit", "-qam", "two")
    return repo, first, _git(repo, "rev-parse", "HEAD")


def _record(sha: str) -> ReleaseRecord:
    return ReleaseRecord(commit=sha, code_version=2, committed_at="2026-01-01T00:00:00Z")


def _web_release(root: Path, name: str, page: str) -> Path:
    web = root / name / "ui" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text("{}")
    (web / "pnpm-lock.yaml").write_text("lock")
    (web / "page.tsx").write_text(page)
    (root / name / "pyproject.toml").write_text("[project]\n")
    (root / name / "uv.lock").write_text("lock")
    return root / name


def _fake_pnpm(calls: list[str]):
    def run(
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        if "build" in args:
            assert env is not None and env["MEIVA_TURBOPACK_ROOT"].endswith("host")
        calls.append(args[1] if len(args) > 1 else args[0])
        if args[0] == "cp":
            return 1, "no clone"
        if "build" in args:
            assert cwd is not None
            nxt = cwd / ".next"
            nxt.mkdir()
            (nxt / "BUILD_ID").write_text("b1")
            (nxt / "required-server-files.json").write_text(
                json.dumps(
                    {
                        "appDir": "/old/ui/web",
                        "config": {"outputFileTracingRoot": "/old", "distDirRoot": "/old"},
                    }
                )
            )
        if "install" in args and cwd is not None:
            (cwd / "node_modules").mkdir()
        return 0, ""

    return run


def test_pools_hit_miss_server_file_rewrite_and_gc(tmp_path: Path) -> None:
    host = tmp_path / "host"
    calls: list[str] = []
    run = _fake_pnpm(calls)
    r1 = _web_release(tmp_path / "rel", "r1", "v1")
    assert (
        shared_pools.ensure_shared_node_modules(
            host, r1, pnpm_bin="pnpm", run=run, user_home=tmp_path / "user"
        )
        is False
    )
    assert (
        shared_pools.ensure_web_build(
            host, r1, pnpm_bin="pnpm", run=run, user_home=tmp_path / "user"
        )
        is False
    )
    r2 = _web_release(tmp_path / "rel", "r2", "v1")
    assert (
        shared_pools.ensure_shared_node_modules(
            host, r2, pnpm_bin="pnpm", run=run, user_home=tmp_path / "user"
        )
        is True
    )
    assert (
        shared_pools.ensure_web_build(
            host, r2, pnpm_bin="pnpm", run=run, user_home=tmp_path / "user"
        )
        is True
    )
    assert calls.count("install") == 1 and calls.count("build") == 1
    server = TypeAdapter(dict[str, object]).validate_json(
        (r2 / "ui/web/.next/required-server-files.json").read_text()
    )
    server_config = TypeAdapter(dict[str, object]).validate_python(server["config"])
    expected = str((r2 / "ui" / "web").resolve())
    assert server["appDir"] == expected and server_config["outputFileTracingRoot"] == expected
    assert (r2 / "ui/web/node_modules").resolve() == (r1 / "ui/web/node_modules").resolve()
    assert (r2 / "ui/web/node_modules").resolve().name == "node_modules"
    r3 = _web_release(tmp_path / "rel", "r3", "v2")
    assert (
        shared_pools.ensure_web_build(
            host, r3, pnpm_bin="pnpm", run=run, user_home=tmp_path / "user"
        )
        is False
    )
    assert len(list((host / "shared/web-builds").iterdir())) == 2
    removed = shared_pools.prune_shared_pools(host, [r1, r3])
    assert len(removed) == 0
    removed = shared_pools.prune_shared_pools(host, [r3])
    assert any(item.startswith("web-builds/") for item in removed)
    assert len(list((host / "shared/web-builds").iterdir())) == 1


def _deploy(tmp_path: Path, *, web_label: str | None = "meiva.web.n1") -> LocalDeployConfig:
    return LocalDeployConfig(
        python_bin=Path("/opt/toolchain/bin/python3"),
        uv_bin=Path("/opt/uv"),
        host_label="meiva.host.n1",
        web_label=web_label,
        node_bin=Path("/opt/node") if web_label is not None else None,
        pnpm_bin=Path("/opt/pnpm") if web_label is not None else None,
        browser_port=8280,
        web_port=8290,
        host=HostUnitConfig(
            browser_session_db=tmp_path / "host" / "state" / "sessions.sqlite3",
            browser_origins=("http://127.0.0.1:8280",),
        ),
        env={"HTTPS_PROXY": "http://proxy.invalid:8080"},
        sidecars=SidecarsConfig.model_validate_json(
            json.dumps(
                {
                    "memory-indexer": {
                        "memory_dir": str(tmp_path / "memory"),
                        "health_port": 19530,
                    },
                    "memory-search": {
                        "data_dir": str(tmp_path / "memory-search"),
                    },
                }
            )
        ),
    )


def _unit_context(
    tmp_path: Path,
    *,
    node: str = "n1",
    credentials: bool = True,
    keys: tuple[str, ...] = ("GEMINI_API_KEY",),
    web_label: str | None = "meiva.web.n1",
    deploy: LocalDeployConfig | None = None,
) -> UnitSpecContext:
    credentials_file: Path | None = None
    if credentials:
        credentials_file = (tmp_path / "host" / "credentials").resolve()
        credentials_file.parent.mkdir(parents=True, exist_ok=True)
        _ = credentials_file.write_text(
            "".join(f"{key}=fixture-secret\n" for key in keys), encoding="utf-8"
        )
        credentials_file.chmod(0o600)
    return make_unit_context(
        host_home=tmp_path / "host",
        user_home=tmp_path / "user",
        config_path=tmp_path / "host" / "host.json",
        node=node,
        deploy=_deploy(tmp_path, web_label=web_label) if deploy is None else deploy,
        agents_dir=tmp_path / "agents",
        credentials_file=credentials_file,
        credentials=HostCredentials(dict.fromkeys(keys, "fixture-secret"))
        if credentials
        else NO_CREDENTIALS,
        memory_search_uri="http://127.0.0.1:19531",
    )


def _plist_arguments(raw: bytes) -> list[str]:
    doc = TypeAdapter(dict[str, object]).validate_python(plistlib.loads(raw))
    return TypeAdapter(list[str]).validate_python(doc["ProgramArguments"])


def _plist_env(raw: bytes) -> dict[str, str]:
    doc = TypeAdapter(dict[str, object]).validate_python(plistlib.loads(raw))
    return TypeAdapter(dict[str, str]).validate_python(doc["EnvironmentVariables"])


def _module_args(raw: bytes) -> list[str]:
    args = _plist_arguments(raw)
    return args[args.index("--") + 1 :]


def test_machine_sidecar_specs_always_carry_machine_name(tmp_path: Path) -> None:
    args = _module_args(render_unit_content("browser", _unit_context(tmp_path)))
    assert args[-2:] == ["--machine-name", "n1"]
    assert args == ["--machine-name", "n1"]
    with pytest.raises(ValueError, match="node"):
        _ = render_unit_content("browser", _unit_context(tmp_path, node="  "))


def test_credential_sidecar_specs_render_key_switch_from_file(tmp_path: Path) -> None:
    context = _unit_context(tmp_path)
    assert context.credentials_file is not None
    args = _module_args(render_unit_content("memory-search", context))
    assert args[args.index("--credentials-file") + 1] == str(context.credentials_file)
    assert "--require-api-key" in args
    without_key = _unit_context(tmp_path, keys=())
    no_key_args = _module_args(render_unit_content("memory-search", without_key))
    assert "--credentials-file" in no_key_args and "--require-api-key" not in no_key_args


def test_the_unit_spec_table_covers_every_sidecar(tmp_path: Path) -> None:
    context = _unit_context(tmp_path)
    for kind in SIDECAR_MODULES:
        raw = render_unit_content(kind, context)
        args = _plist_arguments(raw)
        assert SIDECAR_MODULES[kind] in args
        env = _plist_env(raw)
        assert env["HOME"] == str((tmp_path / "user").resolve())
        assert env["MEIVA_NODE_HOME"] == str((tmp_path / "host").resolve())
        assert env["MEIVA_HOME"] == str((tmp_path / "user" / ".meiva").resolve())
        assert env["HTTPS_PROXY"] == "http://proxy.invalid:8080"
        assert "fixture-secret" not in env.values()


def test_macos_launcher_wraps_each_controlled_service_without_changing_its_spec(
    tmp_path: Path,
) -> None:
    direct = _unit_context(tmp_path)
    launcher = (
        tmp_path / "MeivaPermissionsHelper.app" / "Contents" / "MacOS" / "MeivaPermissionsHelper"
    )
    attributed = replace(direct, permissions_launcher=launcher)
    for kind in ("host", "web", *SIDECAR_MODULES):
        definition = TypeAdapter(dict[str, object])
        bare = definition.validate_python(plistlib.loads(render_unit_content(kind, direct)))
        wrapped = definition.validate_python(plistlib.loads(render_unit_content(kind, attributed)))
        argv = TypeAdapter(list[str]).validate_python(bare.pop("ProgramArguments"))
        assert wrapped.pop("ProgramArguments") == [str(launcher), "--run", "--", *argv]
        assert wrapped == bare


def _proxy_environment() -> dict[str, str]:
    from base.host.env.processes import NETWORK_PROXY_KEYS

    return dict.fromkeys(sorted(NETWORK_PROXY_KEYS), "http://proxy.invalid:8080")


def _deployment_with_proxy(tmp_path: Path) -> LocalDeployConfig:
    return _deploy(tmp_path).model_copy(
        update={
            "env": _proxy_environment(),
            "meiva_home": (tmp_path / "meiva-home").resolve(),
        }
    )


def test_host_renderer_separates_homes_and_applies_deploy_proxy(tmp_path: Path) -> None:
    deployment = _deployment_with_proxy(tmp_path)
    raw_host = render_unit_content("host", _unit_context(tmp_path, deploy=deployment))
    env = _plist_env(raw_host)
    assert all(env[key] == value for key, value in _proxy_environment().items())
    assert env["MEIVA_NODE_HOME"] == str((tmp_path / "host").resolve())
    assert env["MEIVA_HOME"] == str((tmp_path / "meiva-home").resolve())
    assert env["MEIVA_NODE_HOME"] != env["MEIVA_HOME"]
    assert "fixture-secret" not in env.values()
    host_args = _plist_arguments(raw_host)
    assert host_args[host_args.index("--home") + 1] == str((tmp_path / "host").resolve())
    # Without its own address the Host refuses the web server's page.
    assert "http://localhost:8290" in host_args
    sidecar = render_unit_content("browser", _unit_context(tmp_path, deploy=deployment))
    assert _plist_env(sidecar)["MEIVA_HOME"] == env["MEIVA_HOME"]
    assert _plist_env(sidecar)["MEIVA_NODE_HOME"] == env["MEIVA_NODE_HOME"]
    assert _module_args(sidecar) == ["--machine-name", "n1"]


def test_node_modules_pool_installs_with_workspace_settings_and_patches(tmp_path: Path) -> None:
    host = tmp_path / "host"
    release = _web_release(tmp_path / "rel", "r1", "a")
    web = release / "ui" / "web"
    (web / "pnpm-workspace.yaml").write_text("patchedDependencies: {}\n")
    (web / "scripts" / "patches").mkdir(parents=True)
    (web / "scripts" / "patches" / "m.patch").write_text("v1")
    seen: list[bool] = []

    def run(
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        _ = (args, env)
        assert cwd is not None
        seen.append(
            (cwd / "pnpm-workspace.yaml").is_file() and (cwd / "scripts/patches/m.patch").is_file()
        )
        (cwd / "node_modules").mkdir()
        return 0, ""

    assert (
        shared_pools.ensure_shared_node_modules(
            host, release, pnpm_bin="pnpm", run=run, user_home=tmp_path / "user"
        )
        is False
    )
    assert seen == [True]
    (web / "scripts" / "patches" / "m.patch").write_text("v2")
    assert (
        shared_pools.ensure_shared_node_modules(
            host, release, pnpm_bin="pnpm", run=run, user_home=tmp_path / "user"
        )
        is False
    )


def _shared_memory_context(tmp_path: Path) -> tuple[UnitSpecContext, UnitSpecContext, Path]:
    from mmhr.host_deploy.config import MemorySearchSidecarConfig

    token_file = (tmp_path / "host" / "meiva.token").resolve()
    base = _unit_context(tmp_path)
    shared = MemorySearchSidecarConfig(
        data_dir=(tmp_path / "memory-search").resolve(),
        bind_host="10.20.30.40",
        require_auth=True,
        protected_peer_network="10.20.30.0/24",
        embedding_timeout=12.5,
    )
    deploy = base.deploy.model_copy(
        update={"sidecars": base.deploy.sidecars.model_copy(update={"memory_search": shared})}
    )
    shared_ctx = _unit_context(tmp_path, deploy=deploy)
    shared_ctx = make_unit_context(
        host_home=shared_ctx.host_home,
        user_home=shared_ctx.user_home,
        config_path=shared_ctx.config_path,
        node=shared_ctx.node,
        deploy=deploy,
        agents_dir=shared_ctx.agents_dir,
        credentials_file=shared_ctx.credentials_file,
        credentials=shared_ctx.credentials,
        memory_search_uri="http://10.20.30.40:19531",
    )
    return base, shared_ctx, token_file


def test_memory_search_shared_mode_plist_and_fail_closed_config(tmp_path: Path) -> None:
    from pydantic import ValidationError

    from mmhr.host_deploy.config import MemorySearchSidecarConfig

    base, shared_ctx, token_file = _shared_memory_context(tmp_path)
    args = _module_args(render_unit_content("memory-search", shared_ctx))
    assert args[args.index("--bind-host") + 1] == "10.20.30.40"
    assert args[args.index("--embedding-timeout") + 1] == "12.5"
    assert "--require-auth" in args
    assert args[args.index("--token-file") + 1] == str(token_file)
    assert args[args.index("--protected-peer-network") + 1] == "10.20.30.0/24"
    assert "--embedding-endpoint" not in args
    assert "--embedding-model" not in args
    assert "--embedding-revision" not in args
    assert "--credentials-file" in args
    assert "--require-api-key" in args
    assert "--embedding-timeout" not in _module_args(render_unit_content("memory-search", base))

    with pytest.raises(ValidationError):
        _ = MemorySearchSidecarConfig(
            data_dir=(tmp_path / "memory-search").resolve(),
            bind_host="10.20.30.40",
        )
    with pytest.raises(ValidationError):
        _ = MemorySearchSidecarConfig(
            data_dir=(tmp_path / "memory-search").resolve(),
            bind_host="10.20.30.40",
            protected_peer_network="10.20.30.0/24",
        )


def test_memory_indexer_shared_mode_plist_uses_loopback_and_token_file(tmp_path: Path) -> None:
    base, shared_ctx, token_file = _shared_memory_context(tmp_path)
    indexer_plist = render_unit_content("memory-indexer", shared_ctx)
    indexer_args = _module_args(indexer_plist)
    assert indexer_args[indexer_args.index("--token-file") + 1] == str(token_file)
    assert indexer_args[indexer_args.index("--search-uri") + 1] == "http://127.0.0.1:19531"
    assert indexer_args[indexer_args.index("--credentials-file") + 1] == str(
        shared_ctx.credentials_file
    )
    assert "--require-api-key" in indexer_args
    assert "fixture-secret" not in _plist_env(indexer_plist).values()
    assert "--token-file" not in _module_args(render_unit_content("memory-indexer", base))


def test_every_unit_is_found_again_by_what_it_says(tmp_path: Path) -> None:
    home, agents = (tmp_path / "host").resolve(), tmp_path / "agents"
    agents.mkdir()
    deploy = _deploy(tmp_path).model_copy(update={"sidecars": SidecarsConfig()})
    units = units_of(deploy, home=home, user_home=tmp_path / "user", agents=agents)
    for unit in units.units:
        assert service_kind(unit.definition(), home) == unit.kind
        assert service_kind(unit.definition(), tmp_path / "other") is None


def test_a_definition_is_ours_only_if_both_its_script_and_its_home_are(tmp_path: Path) -> None:
    home, other = (tmp_path / "host").resolve(), (tmp_path / "other").resolve()

    def kind(script_home: Path, named: Path) -> str | None:
        script = script_home / "bin" / "node_entry.py"
        return service_kind(
            {"Label": "a", "ProgramArguments": ["/py", str(script), "--home", str(named)]}, home
        )

    assert kind(home, home) == "host"
    assert kind(home, other) is None
    assert kind(other, home) is None


def _seed_rust_crate(
    source_root: Path,
    rel_dir: str,
    binary_name: str,
    *,
    main_rs: str = "fn main() {}\n",
    with_lock: bool = True,
    build_rs: str | None = None,
) -> Path:
    crate = source_root / rel_dir
    (crate / "src").mkdir(parents=True, exist_ok=True)
    _ = (crate / "Cargo.toml").write_text(
        f'[package]\nname = "{binary_name}"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    _ = (crate / "src" / "main.rs").write_text(main_rs, encoding="utf-8")
    if with_lock:
        _ = (crate / "Cargo.lock").write_text("version = 3\n", encoding="utf-8")
    if build_rs is not None:
        _ = (crate / "build.rs").write_text(build_rs, encoding="utf-8")
    return crate


def _make_fake_cargo(bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    cargo = bin_dir / "cargo"
    _ = cargo.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cargo.chmod(0o755)
    return cargo


def _fake_security_reply(
    argv: list[str], keychain: Path | None, identity: str | None, rival: Path | None
) -> str:
    if argv[1] == "find-identity":
        return f'  1) ABCDEF "{identity or local_signing.IDENTITY_NAME}" (CSSMERR_TP_NOT_TRUSTED)\n'
    if argv[1] == "list-keychains" and "-s" not in argv:
        return "".join(f'    "{p}"\n' for p in (keychain, rival) if p is not None)
    return ""


def _fake_cargo_runner(
    calls: list[list[str]],
    *,
    rustc_version: list[str],
    envs: list[dict[str, str] | None] | None = None,
    keychain_path: Path | None = None,
    fail_prefix: Sequence[str] | None = None,
    fail_output: str = "boom",
    identity_name: str | None = None,
    rival_path: Path | None = None,
    ops: list[DeployOperation] | None = None,
):
    def run(
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        del cwd
        argv = list(args)
        calls.append(argv)
        if envs is not None:
            envs.append(env)
        if ops is not None:
            ops.append(operation)
        assert env is not None
        if fail_prefix is not None and argv[: len(fail_prefix)] == list(fail_prefix):
            return 1, fail_output
        if argv[-1] == "-vV":
            return 0, rustc_version[0]
        if "build" in argv:
            manifest = Path(argv[argv.index("--manifest-path") + 1])
            target_dir = Path(argv[argv.index("--target-dir") + 1])
            binary_name = manifest.read_text(encoding="utf-8").split('name = "', 1)[1].split('"')[0]
            out = target_dir / "release" / binary_name
            out.parent.mkdir(parents=True, exist_ok=True)
            _ = out.write_text(f"#!/bin/sh\necho {binary_name}\n", encoding="utf-8")
            out.chmod(0o755)
            return 0, ""
        if argv[0] == local_signing.SECURITY:
            return 0, _fake_security_reply(argv, keychain_path, identity_name, rival_path)
        if argv[0] == local_signing.CODESIGN:
            return 0, ""
        raise AssertionError(f"unexpected command: {argv}")

    return run


def test_rust_builds_no_op_when_no_crates_present(tmp_path: Path) -> None:
    host = tmp_path / "host"
    src = tmp_path / "src"
    src.mkdir()
    calls: list[list[str]] = []

    res = shared_pools.ensure_rust_builds(
        host,
        src,
        user_home=tmp_path / "user",
        path_env="",
        run=_fake_cargo_runner(calls, rustc_version=["rustc 1.85.0"]),
    )
    assert res == shared_pools.RustBuildResult(
        key=None, hit=False, built=False, pool_dir=None, binaries=()
    )
    assert calls == []
    assert not (host / "shared" / "rust-builds").exists()
    assert not (src / shared_pools.RUST_BUILD_MARKER).exists()


def test_locate_cargo_binary_handles_launchd_path(tmp_path: Path) -> None:
    user_home = tmp_path / "user"
    cargo_bin = _make_fake_cargo(user_home / ".cargo" / "bin")
    assert shared_pools.locate_cargo_binary(user_home=user_home, path_env="/usr/bin:/bin") == (
        cargo_bin
    )
    override_bin = _make_fake_cargo(tmp_path / "custom-bin")
    assert (
        shared_pools.locate_cargo_binary(
            user_home=user_home, path_env=f"{override_bin.parent}:/usr/bin:/bin"
        )
        == override_bin
    )
    no_cargo = tmp_path / "empty-user"
    system_bin = _make_fake_cargo(tmp_path / "system-bin")
    assert (
        shared_pools.locate_cargo_binary(
            user_home=no_cargo, path_env="", system_dirs=(system_bin.parent,)
        )
        == system_bin
    )
    assert shared_pools.locate_cargo_binary(user_home=no_cargo, path_env="", system_dirs=()) is None


def _seed_sample_crates(source_root: Path, package: str = "mmhr") -> None:
    _ = _seed_rust_crate(source_root, f"{package}/desktop/rust_bridge", "meiva-mcp-bridge")
    _ = _seed_rust_crate(source_root, f"{package}/cli/rust_client", "meiva")


def _assert_rust_release_layout(
    src: Path,
    rel: Path,
    result: shared_pools.RustBuildResult,
) -> None:
    assert result.pool_dir is not None
    assert (result.pool_dir / "bin" / "meiva-mcp-bridge").is_file()
    assert (result.pool_dir / "bin" / "meiva").is_file()
    shared_pools.install_rust_output(src, rel)
    assert (rel / shared_pools.RUST_BUILD_MARKER).read_text(encoding="utf-8") == result.key
    assert (rel / "rust-bin" / "meiva-mcp-bridge").is_symlink()
    assert (rel / "rust-bin" / "meiva").resolve() == (result.pool_dir / "bin" / "meiva").resolve()


def _assert_adhoc_codesign_calls(calls: Sequence[list[str]], expected_ids: list[str]) -> None:
    assert not any(argv[0] == local_signing.SECURITY for argv in calls)
    codesign_calls = [argv for argv in calls if argv[0] == local_signing.CODESIGN]
    assert [argv[1:6] for argv in codesign_calls] == [
        ["--force", "--sign", "-", "--identifier", ident] for ident in expected_ids
    ]


@pytest.mark.parametrize("package", ["meiva_meta_harness", "mmhr"])
def test_rust_builds_cache_miss_install_and_cache_hit(tmp_path: Path, package: str) -> None:
    host = tmp_path / "host"
    user_home = tmp_path / "user"
    meiva_home = tmp_path / "isolated-meiva"
    cargo_bin = _make_fake_cargo(user_home / ".cargo" / "bin")
    calls: list[list[str]] = []
    run = _fake_cargo_runner(calls, rustc_version=["rustc 1.85.0\nhost: aarch64-apple-darwin\n"])

    src1 = tmp_path / "src1"
    _seed_sample_crates(src1, package)
    r1 = shared_pools.ensure_rust_builds(
        host,
        src1,
        user_home=user_home,
        path_env="/usr/bin:/bin",
        meiva_home=meiva_home,
        platform="darwin",
        run=run,
    )
    assert r1.built is True and r1.hit is False and r1.key is not None
    assert r1.binaries == ("meiva-mcp-bridge", "meiva")
    build_calls = [argv for argv in calls if "build" in argv]
    assert len(build_calls) == 2
    assert all(
        argv[0] == str(cargo_bin)
        and "--locked" in argv
        and 'profile.release.strip="symbols"' in argv
        for argv in build_calls
    )
    assert not permissions_helper_app_path(meiva_home).exists()
    _assert_adhoc_codesign_calls(calls, ["com.meiva.mcp-bridge", "com.meiva.cli"])

    expected_key = shared_pools.rust_build_digest(
        src1,
        shared_pools.discover_rust_crates(src1),
        rustc_version="rustc 1.85.0\nhost: aarch64-apple-darwin\n",
        signing_policy="darwin:adhoc:v1",
    )[:16]
    assert r1.key == expected_key

    rel1 = tmp_path / "releases" / "rel1"
    rel1.mkdir(parents=True)
    _assert_rust_release_layout(src1, rel1, r1)

    src2 = tmp_path / "src2"
    _seed_sample_crates(src2, package)
    calls.clear()
    r2 = shared_pools.ensure_rust_builds(
        host,
        src2,
        user_home=user_home,
        path_env="/usr/bin:/bin",
        meiva_home=meiva_home,
        platform="darwin",
        run=run,
    )
    assert r2.hit is True and r2.built is False and r2.key == r1.key
    assert not any("build" in argv or argv[0] == local_signing.CODESIGN for argv in calls)


def test_rust_builds_darwin_signs_with_local_keychain_and_passes_home(tmp_path: Path) -> None:
    host = tmp_path / "host"
    user_home = tmp_path / "user"
    meiva_home = tmp_path / "meiva-home"
    helper_dir = permissions_helper_app_path(meiva_home)
    helper_dir.mkdir(parents=True)
    keychain = local_signing.keychain_path(helper_dir)
    _ = keychain.write_bytes(b"keychain")
    _ = local_signing.password_path(helper_dir).write_text("pw-123\n", encoding="utf-8")
    _ = _make_fake_cargo(user_home / ".cargo" / "bin")

    calls: list[list[str]] = []
    envs: list[dict[str, str] | None] = []
    ops: list[DeployOperation] = []
    rustc_ver = "rustc 1.85.0\nhost: aarch64-apple-darwin\n"
    run = _fake_cargo_runner(
        calls, rustc_version=[rustc_ver], envs=envs, ops=ops, keychain_path=keychain
    )

    src = tmp_path / "src"
    _seed_sample_crates(src)
    _ = _seed_rust_crate(src, "mmhr/host_root/rust_supervisor", "meiva-host-root")
    res = shared_pools.ensure_rust_builds(
        host,
        src,
        user_home=user_home,
        path_env="/usr/bin:/bin",
        meiva_home=meiva_home,
        platform="darwin",
        run=run,
    )
    assert res.built is True and res.key is not None
    expected_key = shared_pools.rust_build_digest(
        src,
        shared_pools.discover_rust_crates(src),
        rustc_version=rustc_ver,
        signing_policy=f"darwin:cert:{local_signing.policy()}",
    )[:16]
    assert res.key == expected_key

    security_calls = [
        (argv, env, op)
        for argv, env, op in zip(calls, envs, ops, strict=True)
        if argv[0] == local_signing.SECURITY
    ]
    assert security_calls[0][0][:2] == [local_signing.SECURITY, "unlock-keychain"]
    assert all(
        env is not None
        and env["HOME"] == str(user_home.resolve())
        and op == DeployOperation.PREFLIGHT
        for _, env, op in security_calls
    )
    codesign_calls = [
        (argv[:9], env is not None and env["HOME"] == str(user_home.resolve()), op)
        for argv, env, op in zip(calls, envs, ops, strict=True)
        if argv[0] == local_signing.CODESIGN
    ]
    cs_head = [local_signing.CODESIGN, "--force", "--sign", local_signing.IDENTITY_NAME]
    cs_tail = ["--keychain", str(keychain), "--timestamp=none", "--identifier"]
    ids = ("com.meiva.mcp-bridge", "com.meiva.cli", "com.meiva.host-root")
    assert codesign_calls == [
        ([*cs_head, *cs_tail, i], True, DeployOperation.PREFLIGHT) for i in ids
    ]


@pytest.mark.parametrize(
    "failure_mode",
    ["missing_password", "unlock_failed", "missing_identity", "rival_keychain", "codesign_failed"],
)
def test_rust_builds_darwin_cert_failures_fail_closed_without_polluting_pool(
    tmp_path: Path, failure_mode: str
) -> None:
    host = tmp_path / "host"
    user_home = tmp_path / "user"
    meiva_home = tmp_path / "meiva-home"
    helper_dir = permissions_helper_app_path(meiva_home)
    helper_dir.mkdir(parents=True)
    keychain = local_signing.keychain_path(helper_dir)
    _ = keychain.write_bytes(b"keychain")
    if failure_mode != "missing_password":
        _ = local_signing.password_path(helper_dir).write_text("top-secret-pw\n", encoding="utf-8")
    rival = tmp_path / "rival.keychain-db" if failure_mode == "rival_keychain" else None
    if rival is not None:
        _ = rival.write_bytes(b"keychain")
    _ = _make_fake_cargo(user_home / ".cargo" / "bin")
    calls: list[list[str]] = []
    fail_prefix: Sequence[str] | None = (
        (local_signing.SECURITY, "unlock-keychain")
        if failure_mode == "unlock_failed"
        else (local_signing.CODESIGN,)
        if failure_mode == "codesign_failed"
        else None
    )
    run = _fake_cargo_runner(
        calls,
        rustc_version=["rustc 1.85.0\nhost: aarch64-apple-darwin\n"],
        keychain_path=keychain,
        fail_prefix=fail_prefix,
        fail_output="signing error",
        identity_name="Other" if failure_mode == "missing_identity" else None,
        rival_path=rival,
    )
    src = tmp_path / "src"
    _seed_sample_crates(src)
    expected_exc = (
        RuntimeError if failure_mode == "codesign_failed" else local_signing.SigningIdentityError
    )
    with pytest.raises(expected_exc) as exc_info:
        _ = shared_pools.ensure_rust_builds(
            host,
            src,
            user_home=user_home,
            path_env="/usr/bin:/bin",
            meiva_home=meiva_home,
            platform="darwin",
            run=run,
        )
    assert "top-secret-pw" not in str(exc_info.value)
    assert failure_mode == "codesign_failed" or not any(
        argv[0] == local_signing.CODESIGN for argv in calls
    )
    assert list((host / "shared" / "rust-builds").iterdir()) == []
    assert [p for p in (host / "shared").iterdir() if p.name.startswith(".tmp-rust-")] == []


def test_rust_builds_linux_skips_security_and_codesign(tmp_path: Path) -> None:
    host = tmp_path / "host"
    user_home = tmp_path / "user"
    meiva_home = tmp_path / "meiva-home"
    helper_dir = permissions_helper_app_path(meiva_home)
    helper_dir.mkdir(parents=True)
    _ = local_signing.keychain_path(helper_dir).write_bytes(b"keychain")
    _ = _make_fake_cargo(user_home / ".cargo" / "bin")
    calls: list[list[str]] = []
    rustc_ver = "rustc 1.85.0\nhost: x86_64-unknown-linux-gnu\n"
    run = _fake_cargo_runner(calls, rustc_version=[rustc_ver])

    src = tmp_path / "src"
    _seed_sample_crates(src)
    res = shared_pools.ensure_rust_builds(
        host,
        src,
        user_home=user_home,
        path_env="/usr/bin:/bin",
        meiva_home=meiva_home,
        platform="linux",
        run=run,
    )
    assert res.built is True
    assert not any(argv[0] in {local_signing.SECURITY, local_signing.CODESIGN} for argv in calls)
    expected_key = shared_pools.rust_build_digest(
        src,
        shared_pools.discover_rust_crates(src),
        rustc_version=rustc_ver,
        signing_policy="none",
    )[:16]
    assert res.key == expected_key


def test_rust_builds_invalidation_and_prune(tmp_path: Path) -> None:
    host = tmp_path / "host"
    user_home = tmp_path / "user"
    _ = _make_fake_cargo(user_home / ".cargo" / "bin")
    rustc_version = ["rustc 1.85.0\nhost: aarch64-apple-darwin\n"]
    run = _fake_cargo_runner([], rustc_version=rustc_version)

    src = tmp_path / "src"
    _seed_sample_crates(src)
    r1 = shared_pools.ensure_rust_builds(
        host, src, user_home=user_home, path_env="/usr/bin:/bin", run=run
    )
    rel1 = tmp_path / "releases" / "rel1"
    rel1.mkdir(parents=True)
    shared_pools.install_rust_output(src, rel1)

    rustc_version[0] = "rustc 1.85.0\nhost: x86_64-unknown-linux-gnu\n"
    r2 = shared_pools.ensure_rust_builds(
        host, src, user_home=user_home, path_env="/usr/bin:/bin", run=run
    )
    assert r2.built is True and r2.key != r1.key
    rel2 = tmp_path / "releases" / "rel2"
    rel2.mkdir(parents=True)
    shared_pools.install_rust_output(src, rel2)

    crates = shared_pools.discover_rust_crates(src)
    d_none = shared_pools.rust_build_digest(
        src, crates, rustc_version=rustc_version[0], signing_policy="none"
    )
    d_adhoc = shared_pools.rust_build_digest(
        src, crates, rustc_version=rustc_version[0], signing_policy="darwin:adhoc:v1"
    )
    d_cert = shared_pools.rust_build_digest(
        src,
        crates,
        rustc_version=rustc_version[0],
        signing_policy=f"darwin:cert:{local_signing.policy()}",
    )
    assert len({d_none, d_adhoc, d_cert}) == 3

    renamed = (
        shared_pools.RustCrateSpec(crates[0].rel_dir, crates[0].binary_name, "com.meiva.other"),
        *crates[1:],
    )
    assert (
        shared_pools.rust_build_digest(
            src, renamed, rustc_version=rustc_version[0], signing_policy="none"
        )
        != d_none
    )

    _ = (src / "mmhr/desktop/rust_bridge/build.rs").write_text("fn main() {}\n")
    assert (
        shared_pools.rust_build_digest(
            src, crates, rustc_version=rustc_version[0], signing_policy="none"
        )
        != d_none
    )

    assert len(list((host / "shared" / "rust-builds").iterdir())) == 2
    assert shared_pools.prune_shared_pools(host, [rel1, rel2]) == ()
    assert shared_pools.prune_shared_pools(host, [rel2]) == (f"rust-builds/{r1.key}",)
    assert [p.name for p in (host / "shared" / "rust-builds").iterdir()] == [r2.key]


def test_rust_builds_missing_cargo_fails_closed_when_crates_present(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _ = _seed_rust_crate(src, "mmhr/host_root/rust_supervisor", "meiva-host-root")
    with pytest.raises(FileNotFoundError, match=r"\.cargo/bin, .*/no-homebrew$"):
        _ = shared_pools.ensure_rust_builds(
            tmp_path / "host",
            src,
            user_home=tmp_path / "user-no-cargo",
            path_env="",
            cargo_system_dirs=(tmp_path / "no-homebrew",),
            run=_fake_cargo_runner([], rustc_version=["rustc 1.85.0"]),
        )


@pytest.mark.requires_host("darwin")
def test_rust_builds_real_adhoc_codesign_verifies_fixed_identifier(tmp_path: Path) -> None:
    host = tmp_path / "host"
    user_home = tmp_path / "user"
    meiva_home = tmp_path / "meiva-no-keychain"
    _ = _make_fake_cargo(user_home / ".cargo" / "bin")
    src = tmp_path / "src"
    _ = _seed_rust_crate(src, "mmhr/host_root/rust_supervisor", "meiva-host-root")

    def run(
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        del cwd, operation
        argv = list(args)
        if argv[-1] == "-vV":
            return 0, "rustc 1.85.0\nhost: aarch64-apple-darwin\n"
        if "build" in argv:
            target_dir = Path(argv[argv.index("--target-dir") + 1])
            out = target_dir / "release" / "meiva-host-root"
            out.parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copyfile("/usr/bin/true", out)
            out.chmod(0o755)
            return 0, ""
        assert argv[0] == local_signing.CODESIGN
        done = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)  # noqa: S603
        return done.returncode, done.stdout + done.stderr

    res = shared_pools.ensure_rust_builds(
        host,
        src,
        user_home=user_home,
        path_env="/usr/bin:/bin",
        meiva_home=meiva_home,
        platform="darwin",
        run=run,
    )
    assert res.pool_dir is not None
    binary = res.pool_dir / "bin" / "meiva-host-root"
    assert not permissions_helper_app_path(meiva_home).exists()
    verified = subprocess.run(  # noqa: S603
        [local_signing.CODESIGN, "--verify", "--strict", str(binary)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr
    info = subprocess.run(  # noqa: S603
        [local_signing.CODESIGN, "-dv", str(binary)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert info.returncode == 0, info.stderr
    assert "Identifier=com.meiva.host-root" in (info.stdout + info.stderr)
