"""What an interrupted or changed deploy may leave in the shared pools, and what a later one reuses."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from base.host.env.agent_env import GATEWAY_URL_ENV
from base.host.env.process_lifecycle import DeployOperation
from meiva_meta_harness.host_deploy.internal import shared_pools


def _web_source(root: Path, name: str) -> Path:
    source = root / name
    web = source / "ui" / "web"
    web.mkdir(parents=True)
    _ = (web / "package.json").write_text("{}")
    _ = (web / "page.tsx").write_text("same page")
    return source


class _Pnpm:
    """A `pnpm build` that writes the address it was given into the build, as Next.js does with the
    rewrites of `next.config.ts`; `cp` cannot clone here, so the files are copied."""

    def __init__(self) -> None:
        self.builds = 0
        self.unreadable: str | None = None

    def __call__(
        self,
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        del operation
        if args[0] == "cp":
            return 1, "no clone"
        assert list(args) == ["pnpm", "build"] and env is not None and cwd is not None
        self.builds += 1
        built = cwd / ".next"
        built.mkdir()
        _ = (built / "BUILD_ID").write_text("b1")
        _ = (built / "routes-manifest.json").write_text(env[GATEWAY_URL_ENV])
        if self.unreadable is not None:
            (built / self.unreadable).chmod(0)
        return 0, ""


def _build(host: Path, source: Path, run: _Pnpm, *, gateway_port: int = 8280) -> bool:
    return shared_pools.ensure_web_build(
        host,
        source,
        pnpm_bin="pnpm",
        run=run,
        user_home=host.parent / "user",
        gateway_port=gateway_port,
    )


def test_a_web_build_that_was_not_copied_whole_is_never_reused(tmp_path: Path) -> None:
    host, run = tmp_path / "host", _Pnpm()
    first = _web_source(tmp_path, "first")
    run.unreadable = "routes-manifest.json"
    with pytest.raises(OSError, match=r"routes-manifest\.json"):
        _ = _build(host, first, run)
    run.unreadable = None

    second = _web_source(tmp_path, "second")
    assert _build(host, second, run) is False
    assert run.builds == 2
    third = _web_source(tmp_path, "third")
    assert _build(host, third, run) is True
    assert (third / "ui/web/.next/routes-manifest.json").is_file()
    assert list((host / "shared").glob(".tmp-*")) == []


def test_a_web_build_is_reused_only_for_the_gateway_it_was_built_for(tmp_path: Path) -> None:
    host, run = tmp_path / "host", _Pnpm()
    assert _build(host, _web_source(tmp_path, "first"), run, gateway_port=8280) is False
    moved = _web_source(tmp_path, "moved")
    assert _build(host, moved, run, gateway_port=8380) is False
    rewrites = (moved / "ui/web/.next/routes-manifest.json").read_text()
    assert rewrites == "http://127.0.0.1:8380"
    assert _build(host, _web_source(tmp_path, "again"), run, gateway_port=8380) is True


def test_an_install_that_cannot_start_leaves_nothing_behind(tmp_path: Path) -> None:
    host = tmp_path / "host"

    def run(
        args: Sequence[str],
        _env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        raise FileNotFoundError(f"{args[0]} in {cwd} for {operation}")

    with pytest.raises(FileNotFoundError):
        _ = shared_pools.ensure_shared_node_modules(
            host,
            _web_source(tmp_path, "first"),
            pnpm_bin="pnpm",
            run=run,
            user_home=tmp_path / "user",
        )
    assert list((host / "shared").glob(".tmp-*")) == []


def test_pruning_clears_what_a_killed_build_left_and_reports_only_what_is_gone(
    tmp_path: Path,
) -> None:
    host = tmp_path / "host"
    shared = host / "shared"
    # The process id in the name is of a process that was killed: no later build has the same name.
    killed = shared / ".tmp-rust-0123456789abcdef-4242" / "target-meiva" / "release"
    killed.mkdir(parents=True)
    _ = (killed / "meiva").write_bytes(b"\0" * 64)
    stray = shared / "node_modules" / ".DS_Store"
    stray.parent.mkdir()
    _ = stray.write_bytes(b"finder")
    held = shared / "web-builds" / "held"
    (held / "inner").mkdir(parents=True)
    held.chmod(0o500)
    try:
        removed = shared_pools.prune_shared_pools(host, [])
    finally:
        held.chmod(0o700)
    assert removed == (".tmp-rust-0123456789abcdef-4242", "node_modules/.DS_Store")
    assert [path.name for path in shared.glob(".tmp-*")] == []
    assert not stray.exists()
    assert held.is_dir()
