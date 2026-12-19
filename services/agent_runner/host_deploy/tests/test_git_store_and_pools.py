import json
import os
import plistlib
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.native_process.loaded_commit import ReleaseRecord
from services.agent_runner.host_deploy import git_store, shared_pools
from services.agent_runner.host_deploy.plist import (
    SIDECAR_MODULES,
    UnitSpecContext,
    discover_bridge_labels,
    discover_installed_services,
    render_unit_content,
    render_unit_spec,
    sidecar_plist_label,
)


def _run(
    args: Sequence[str], env: dict[str, str] | None, /, *, cwd: Path | None = None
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
        args: Sequence[str], env: dict[str, str] | None, /, *, cwd: Path | None = None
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
    assert shared_pools.ensure_shared_node_modules(host, r1, pnpm_bin="pnpm", run=run) is False
    assert shared_pools.ensure_web_build(host, r1, pnpm_bin="pnpm", run=run) is False
    r2 = _web_release(tmp_path / "rel", "r2", "v1")
    assert shared_pools.ensure_shared_node_modules(host, r2, pnpm_bin="pnpm", run=run) is True
    assert shared_pools.ensure_web_build(host, r2, pnpm_bin="pnpm", run=run) is True
    assert calls.count("install") == 1 and calls.count("build") == 1
    server = json.loads((r2 / "ui/web/.next/required-server-files.json").read_text())
    expected = str((r2 / "ui" / "web").resolve())
    assert server["appDir"] == expected and server["config"]["outputFileTracingRoot"] == expected
    assert (r2 / "ui/web/node_modules").resolve() == (r1 / "ui/web/node_modules").resolve()
    assert (r2 / "ui/web/node_modules").resolve().name == "node_modules"
    r3 = _web_release(tmp_path / "rel", "r3", "v2")
    assert shared_pools.ensure_web_build(host, r3, pnpm_bin="pnpm", run=run) is False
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
    (agents / "io.meiva.host.n1.plist").write_bytes(b"x")
    found = discover_installed_services(
        agents, "n1", host_label="io.meiva.host.n1", web_label="io.meiva.web.n1"
    )
    assert found == {"host": "io.meiva.host.n1", "browser": label}


def _unit_context(tmp_path: Path, *, node: str = "n1", credentials: bool = True) -> UnitSpecContext:
    return UnitSpecContext(
        host_home=tmp_path / "host",
        user_home=tmp_path / "user",
        config_path=tmp_path / "host" / "host.json",
        node=node,
        host_label="io.meiva.host.n1",
        python_bin=Path("/opt/toolchain/bin/python3"),
        agents_dir=tmp_path / "agents",
        web_label="io.meiva.web.n1",
        web_port=8290,
        browser_port=8280,
        credentials_file=(tmp_path / "host" / "credentials").resolve() if credentials else None,
    )


def _plist_arguments(raw: bytes) -> list[str]:
    doc = TypeAdapter(dict[str, object]).validate_python(plistlib.loads(raw))
    return TypeAdapter(list[str]).validate_python(doc["ProgramArguments"])


@pytest.mark.parametrize("kind", ["browser", "computer-mcp"])
def test_machine_sidecar_specs_always_carry_machine_name(tmp_path: Path, kind: str) -> None:
    args = _plist_arguments(render_unit_content(kind, _unit_context(tmp_path)))
    assert args[-2:] == ["--machine-name", "n1"]
    with pytest.raises(ValueError, match="--machine-name"):
        _ = render_unit_content(kind, _unit_context(tmp_path, node="  "))


@pytest.mark.parametrize("kind", ["embeddinggemma", "memory-indexer"])
def test_credential_sidecar_specs_require_credentials_file_and_require_api_key(
    tmp_path: Path, kind: str
) -> None:
    context = _unit_context(tmp_path)
    assert context.credentials_file is not None
    args = _plist_arguments(render_unit_content(kind, context))
    assert args[-3:] == ["--credentials-file", str(context.credentials_file), "--require-api-key"]
    with pytest.raises(ValueError, match="credentials_file"):
        _ = render_unit_content(kind, _unit_context(tmp_path, credentials=False))


def test_the_unit_spec_table_covers_every_sidecar_and_installs_a_spec(tmp_path: Path) -> None:
    context = _unit_context(tmp_path)
    for kind in SIDECAR_MODULES:
        args = _plist_arguments(render_unit_content(kind, context))
        assert SIDECAR_MODULES[kind] in args
    spec = render_unit_spec("browser", context, uid=501)
    assert spec.service.label == sidecar_plist_label("n1", "browser")
    assert spec.path == context.agents_dir / f"{spec.service.label}.plist"
    assert spec.mode == 0o600


def test_host_and_web_specs_use_the_same_table_and_invariants(tmp_path: Path) -> None:
    context = _unit_context(tmp_path)
    host_args = _plist_arguments(render_unit_content("host", context))
    assert {"--home", "--config"} <= set(host_args)
    web_args = _plist_arguments(render_unit_content("web", context))
    assert {"--home", "--port", "--gateway-port", "--host"} <= set(web_args)
    with pytest.raises(ValueError, match="web"):
        _ = render_unit_content(
            "web",
            UnitSpecContext(
                host_home=context.host_home,
                user_home=context.user_home,
                config_path=context.config_path,
                node=context.node,
                host_label=context.host_label,
                python_bin=context.python_bin,
                agents_dir=context.agents_dir,
            ),
        )


def test_discovery_ignores_old_hand_written_browser_arguments(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    label = sidecar_plist_label("n1", "browser")
    plist = agents / f"{label}.plist"
    _ = plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/old/unit"]}))
    found = discover_installed_services(
        agents, "n1", host_label="io.meiva.host.n1", web_label="io.meiva.web.n1"
    )
    assert found == {"browser": label}


def test_bridge_discovery_is_scoped_to_the_plist_launcher_and_home(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    home, other = tmp_path / "host", tmp_path / "other"
    entry = home / "bin" / "node_entry.py"
    assert discover_bridge_labels(agents, home, default_home=other) == ()

    def install(label: str, launcher: Path, flags: list[str]) -> None:
        _ = (agents / f"{label}.plist").write_bytes(
            plistlib.dumps(
                {
                    "Label": label,
                    "ProgramArguments": ["/toolchain/bin/interpreter", "-I", str(launcher), *flags],
                }
            )
        )

    here = "io.meiva.bridge.antigravity.18"
    default = "io.meiva.bridge.antigravity.27"
    install(here, entry, ["--module", "services.external_bridge", f"--home={home}"])
    install(default, entry, ["--module", "services.external_bridge"])
    install("io.meiva.bridge.antigravity.31", entry, ["--home", str(other)])
    install("io.meiva.bridge.antigravity.32", other / "bin" / entry.name, ["--home", str(home)])
    install("io.meiva.bridge.antigravity.33", entry, ["--", "--home", str(home)])
    install("unrelated", entry, ["--home", str(home)])
    assert discover_bridge_labels(agents, home, default_home=other) == (here,)
    assert discover_bridge_labels(agents, home, default_home=home) == (
        here,
        default,
        "io.meiva.bridge.antigravity.33",
    )


def test_node_modules_pool_installs_with_workspace_settings_and_patches(tmp_path: Path) -> None:
    host = tmp_path / "host"
    release = _web_release(tmp_path / "rel", "r1", "a")
    web = release / "ui" / "web"
    (web / "pnpm-workspace.yaml").write_text("patchedDependencies: {}\n")
    (web / "scripts" / "patches").mkdir(parents=True)
    (web / "scripts" / "patches" / "m.patch").write_text("v1")
    seen: list[bool] = []

    def run(
        args: Sequence[str], env: dict[str, str] | None, /, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        _ = (args, env)
        assert cwd is not None
        seen.append(
            (cwd / "pnpm-workspace.yaml").is_file() and (cwd / "scripts/patches/m.patch").is_file()
        )
        (cwd / "node_modules").mkdir()
        return 0, ""

    assert shared_pools.ensure_shared_node_modules(host, release, pnpm_bin="pnpm", run=run) is False
    assert seen == [True]
    (web / "scripts" / "patches" / "m.patch").write_text("v2")
    assert shared_pools.ensure_shared_node_modules(host, release, pnpm_bin="pnpm", run=run) is False
