import json
import os
import plistlib
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import ReleaseRecord
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials
from meiva_meta_harness.host_deploy import git_store, shared_pools
from meiva_meta_harness.host_deploy.config import (
    HostUnitConfig,
    LocalDeployConfig,
    SidecarsConfig,
)
from meiva_meta_harness.host_deploy.plist import (
    SIDECAR_MODULES,
    UnitSpecContext,
    deploy_plist_label,
    discover_installed_services,
    make_unit_context,
    memory_indexer_command,
    render_deploy_plist,
    render_unit_content,
    render_unit_spec,
    sidecar_plist_label,
)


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


def test_parentless_release_bundles_full_delta_fetch_worktree_and_diff(tmp_path: Path) -> None:
    repo, first, second = _source(tmp_path)
    ctl, host = tmp_path / "ctl", tmp_path / "host"
    out = tmp_path / "out"
    a = git_store.stage_controller_git_bundles(
        repo,
        ctl,
        release_id="rel-a",
        commit_sha=first,
        release_record=_record(first),
        base_release_id=None,
        out_dir=out,
        run=_run,
    )
    b = git_store.stage_controller_git_bundles(
        repo,
        ctl,
        release_id="rel-b",
        commit_sha=second,
        release_record=_record(second),
        base_release_id="rel-a",
        out_dir=out,
        run=_run,
    )
    assert a.delta is None and b.delta is not None
    assert b.delta.size_bytes < b.full.size_bytes
    store = ctl / "deploy.git"
    assert _git(store, "rev-list", "--count", git_store.release_ref("rel-b")) == "1"
    tree_a = git_store.fetch_and_materialize_worktree(
        host, bundle_path=a.full.path, release_id="rel-a", run=_run
    )
    assert (tree_a / "a.txt").read_text() == "one\n"
    assert json.loads((tree_a / ".meiva-release.json").read_text())["commit"] == first
    tree_b = git_store.fetch_and_materialize_worktree(
        host, bundle_path=b.delta.path, release_id="rel-b", run=_run
    )
    assert (tree_b / "a.txt").read_text() == "two\n"
    changed = git_store.diff_release_paths(
        host, previous_release_id="rel-a", release_id="rel-b", run=_run
    )
    assert changed == (".meiva-release.json", "a.txt")
    assert (
        git_store.diff_release_paths(host, previous_release_id=None, release_id="rel-b", run=_run)
        is None
    )
    assert (
        git_store.diff_release_paths(
            host, previous_release_id="rel-x", release_id="rel-b", run=_run
        )
        is None
    )
    git_store.remove_release_worktree(host, "rel-a", _run)
    assert not tree_a.exists()
    assert (
        git_store.diff_release_paths(
            host, previous_release_id="rel-a", release_id="rel-b", run=_run
        )
        is None
    )


def test_diff_release_paths_returns_none_when_target_ref_missing(tmp_path: Path) -> None:
    repo, first, _ = _source(tmp_path)
    ctl, host = tmp_path / "ctl", tmp_path / "host"
    a = git_store.stage_controller_git_bundles(
        repo,
        ctl,
        release_id="rel-prev",
        commit_sha=first,
        release_record=_record(first),
        base_release_id=None,
        out_dir=tmp_path / "out",
        run=_run,
    )
    _ = git_store.fetch_and_materialize_worktree(
        host, bundle_path=a.full.path, release_id="rel-prev", run=_run
    )
    assert (
        git_store.diff_release_paths(
            host, previous_release_id="rel-prev", release_id="rel-archive-only", run=_run
        )
        is None
    )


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
    server = json.loads((r2 / "ui/web/.next/required-server-files.json").read_text())
    expected = str((r2 / "ui" / "web").resolve())
    assert server["appDir"] == expected and server["config"]["outputFileTracingRoot"] == expected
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


def test_installed_service_discovery(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    label = sidecar_plist_label("n1", "browser")
    (agents / f"{label}.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": label,
                "ProgramArguments": [
                    "/usr/bin/browser-unit",
                    "--machine-name",
                    "n1",
                ],
            }
        )
    )
    (agents / "meiva.host.n1.plist").write_bytes(b"x")
    found = discover_installed_services(
        agents, "n1", host_label="meiva.host.n1", web_label="meiva.web.n1"
    )
    assert found == {"host": "meiva.host.n1", "browser": label}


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


@pytest.mark.parametrize("kind", ["browser", "computer-mcp"])
def test_machine_sidecar_specs_always_carry_machine_name(tmp_path: Path, kind: str) -> None:
    args = _module_args(render_unit_content(kind, _unit_context(tmp_path)))
    assert args[-2:] == ["--machine-name", "n1"]
    assert args == ["--machine-name", "n1"]
    with pytest.raises(ValueError, match="node"):
        _ = render_unit_content(kind, _unit_context(tmp_path, node="  "))


@pytest.mark.parametrize("kind", ["memory-search"])
def test_credential_sidecar_specs_render_key_switch_from_file(tmp_path: Path, kind: str) -> None:
    context = _unit_context(tmp_path)
    assert context.credentials_file is not None
    args = _module_args(render_unit_content(kind, context))
    assert args[args.index("--credentials-file") + 1] == str(context.credentials_file)
    assert "--require-api-key" in args
    without_key = _unit_context(tmp_path, keys=())
    no_key_args = _module_args(render_unit_content(kind, without_key))
    assert "--credentials-file" in no_key_args and "--require-api-key" not in no_key_args


def test_memory_indexer_requires_credentials_file_and_gemini_key(tmp_path: Path) -> None:
    context = _unit_context(tmp_path, keys=("GEMINI_API_KEY",))
    command = memory_indexer_command(context, tmp_path / "meiva-harness")
    assert "--require-api-key" in command
    assert "--embedding-backend" not in command
    with pytest.raises(ValueError, match="credentials_file"):
        _ = memory_indexer_command(
            _unit_context(tmp_path, credentials=False), tmp_path / "meiva-harness"
        )


def test_the_unit_spec_table_covers_every_sidecar_and_installs_a_spec(tmp_path: Path) -> None:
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
    spec = render_unit_spec("browser", context, uid=501)
    assert spec.service.label == sidecar_plist_label("n1", "browser")
    assert spec.path == context.agents_dir / f"{spec.service.label}.plist"
    assert spec.mode == 0o600


def test_host_and_web_specs_use_the_same_table_and_invariants(tmp_path: Path) -> None:
    context = _unit_context(tmp_path)
    host_args = _plist_arguments(render_unit_content("host", context))
    assert {
        "--home",
        "--config",
        "--browser-port",
        "--browser-origin",
    } <= set(host_args)
    assert "--embedding-endpoint" not in host_args
    web_args = _plist_arguments(render_unit_content("web", context))
    assert {"--home", "--port", "--gateway-port", "--host", "--node-bin"} <= set(web_args)
    no_web = _unit_context(tmp_path, web_label=None)
    with pytest.raises(ValueError, match="web"):
        _ = render_unit_content("web", no_web)


def test_discovery_ignores_old_hand_written_browser_arguments(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    label = sidecar_plist_label("n1", "browser")
    plist = agents / f"{label}.plist"
    _ = plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/old/unit"]}))
    found = discover_installed_services(
        agents, "n1", host_label="meiva.host.n1", web_label="meiva.web.n1"
    )
    assert found == {"browser": label}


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
    sidecar = render_unit_content("browser", _unit_context(tmp_path, deploy=deployment))
    assert _plist_env(sidecar)["MEIVA_HOME"] == env["MEIVA_HOME"]
    assert _plist_env(sidecar)["MEIVA_NODE_HOME"] == env["MEIVA_NODE_HOME"]
    assert _module_args(sidecar) == ["--machine-name", "n1"]


def test_every_unit_renderer_applies_deploy_proxy_keys(tmp_path: Path) -> None:
    deployment = _deployment_with_proxy(tmp_path)
    for kind in (
        "host",
        "web",
        "browser",
        "computer-mcp",
        "memory-search",
    ):
        rendered_env = _plist_env(
            render_unit_content(kind, _unit_context(tmp_path, deploy=deployment))
        )
        assert all(rendered_env[key] == value for key, value in _proxy_environment().items())


def test_deploy_plist_uses_process_environment_and_proxy(tmp_path: Path) -> None:
    deploy_plist = render_deploy_plist(
        host_home=tmp_path / "host",
        user_home=tmp_path / "user",
        python_bin=Path("/opt/toolchain/bin/python"),
        spec_path=tmp_path / "spec.json",
        release_id="rel-1",
        label=deploy_plist_label("n1", "rel-1"),
        env=_proxy_environment(),
        meiva_home=(tmp_path / "meiva-home").resolve(),
    )
    deploy_env = _plist_env(deploy_plist)
    assert all(deploy_env[key] == value for key, value in _proxy_environment().items())
    assert deploy_env["MEIVA_NODE_HOME"] == str((tmp_path / "host").resolve())
    assert deploy_env["MEIVA_HOME"] == str((tmp_path / "meiva-home").resolve())
    assert "PYTHONPATH" not in deploy_env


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
    from meiva_meta_harness.host_deploy.config import MemorySearchSidecarConfig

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

    from meiva_meta_harness.host_deploy.config import MemorySearchSidecarConfig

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
    from meiva_meta_harness.host_deploy.plist import render_memory_indexer

    base, shared_ctx, token_file = _shared_memory_context(tmp_path)
    indexer_unit = render_memory_indexer(shared_ctx, tmp_path / "meiva-harness", uid=501)
    indexer_args = _plist_arguments(indexer_unit.content)
    assert indexer_args[indexer_args.index("--token-file") + 1] == str(token_file)
    assert indexer_args[indexer_args.index("--search-uri") + 1] == "http://127.0.0.1:19531"
    assert indexer_args[indexer_args.index("--credentials-file") + 1] == str(
        shared_ctx.credentials_file
    )
    assert "--require-api-key" in indexer_args
    assert "fixture-secret" not in _plist_env(indexer_unit.content).values()
    assert "--token-file" not in memory_indexer_command(base, tmp_path / "meiva-harness")
