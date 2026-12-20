from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import ReleaseRecord
from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig
from meiva_meta_harness.host_deploy.contracts import HostLayout
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink, read_deploy_status
from meiva_meta_harness.host_deploy.git_store import StagedBundles
from meiva_meta_harness.host_deploy.node_deploy import PREFLIGHT_SCRIPT
from meiva_meta_harness.host_deploy.peer_client import stage_release_artifacts
from meiva_meta_harness.host_deploy.staging import BundleKind, prepare_peer_release
from meiva_meta_harness.host_deploy.wire import ReleaseAnnouncement

_NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)


def _git(repo: Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t.invalid",
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
        "HOME": str(repo),
    }
    done = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env
    )
    return done.stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    for rel, text in files.items():
        _ = (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        _ = (repo / rel).write_text(text, encoding="utf-8")
    _ = _git(repo, "add", "-A")
    _ = _git(repo, "commit", "-q", "-m", "c")
    return _git(repo, "rev-parse", "HEAD")


class Recorder:
    """Real git, fake toolchain: counts uv / pnpm invocations."""

    def __init__(self) -> None:
        self.uv = 0
        self.install = 0
        self.build = 0
        self.host_preflights: list[Sequence[str]] = []
        self.records: dict[Path, str] = {}

    def _release_tool(self, args: Sequence[str]) -> bool:
        """The staged release's `host preflight`, recorded, not run."""
        if "preflight" in args:
            self.host_preflights.append(args)
        else:
            return False
        return True

    def _pnpm(self, args: Sequence[str], env: dict[str, str] | None, cwd: Path | None) -> None:
        assert env is not None and env["NODE_ENV"] == "production"
        assert env["MEIVA_NODE_GATEWAY_URL"] == "http://127.0.0.1:8280"
        assert "/fake/node" in env["PATH"] and cwd is not None
        if "install" in args:
            self.install += 1
            (cwd / "node_modules").mkdir()
        else:
            self.build += 1
            (cwd / ".next").mkdir()
            _ = (cwd / ".next" / "BUILD_ID").write_text("b", encoding="utf-8")

    def __call__(
        self,
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        if args[0].endswith("/uv"):
            self.uv += 1
            assert env is not None and env["PATH"].startswith("/fake/bin")
            py = Path(env["UV_PROJECT_ENVIRONMENT"]) / "bin" / "python"
            py.parent.mkdir(parents=True)
            _ = py.write_text("#!/bin/sh\n", encoding="utf-8")
            assert cwd is not None
            self.records[py.parents[2]] = (cwd / ".meiva-release.json").read_text()
            return 0, ""
        if args[0].endswith("/pnpm"):
            self._pnpm(args, env, cwd)
            return 0, ""
        if "LoadedCommit" in " ".join(args):
            assert cwd is not None
            return 0, self.records[cwd]
        if PREFLIGHT_SCRIPT in args or self._release_tool(args):
            return 0, ""
        if args[0] == "cp":
            done = subprocess.run(list(args), capture_output=True, text=True, check=False)  # noqa: S603
            return done.returncode, done.stdout
        done = subprocess.run(  # noqa: S603
            list(args),
            capture_output=True,
            text=True,
            check=False,
            cwd=cwd,
            env=env if env is not None else {"PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
        )
        return done.returncode, done.stdout + done.stderr


def _announce(sha: str, rel: str, bundles: StagedBundles, base: str | None) -> ReleaseAnnouncement:
    delta = bundles.delta
    return ReleaseAnnouncement(
        release_id=rel,
        commit_sha=sha,
        bundle_sha256=bundles.full.sha256,
        bundle_bytes=bundles.full.size_bytes,
        delta_bundle_sha256=None if delta is None else delta.sha256,
        delta_bundle_bytes=0 if delta is None else delta.size_bytes,
        base_release_id=base if delta is not None else None,
        source_node="air",
    )


def _assert_release_ran_its_host_preflight(rec: Recorder, layout: HostLayout) -> None:
    """The staged release's own `host preflight` derives the host plist activation installs."""
    preflight = list(rec.host_preflights[-1])
    assert preflight[1:9] == [
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.deploy_tools",
        "host",
        "preflight",
    ]
    assert preflight[-1] == str(layout.deploy_runs_dir / "rel-v1.host.plist")


async def test_prepare_full_then_delta_reuses_pools_and_reports_diff(tmp_path: Path) -> None:
    repo = tmp_path / "src"
    repo.mkdir()
    _ = _git(repo, "init", "-q")
    v1 = _commit(
        repo,
        {
            "pyproject.toml": "[project]\nname='x'\n",
            "uv.lock": "lock\n",
            "meiva_meta_harness/x.py": "a = 1\n",
            "ui/web/package.json": "{}\n",
            "ui/web/next.config.ts": "export default {}\n",
            "ui/web/pnpm-lock.yaml": "lock\n",
            "ui/web/app.ts": "export {}\n",
        },
    )
    ctrl = tmp_path / "ctrl"
    artifacts = ctrl / "artifacts"
    rec = Recorder()

    def stage(sha: str, rel: str, base: str | None) -> StagedBundles:
        return stage_release_artifacts(
            artifacts_root=artifacts,
            controller_home=ctrl,
            release_id=rel,
            commit_sha=sha,
            repo_path=repo,
            release_record=ReleaseRecord(
                commit=sha, code_version=1, committed_at="2026-12-16T00:00:00+00:00"
            ),
            base_release_id=base,
            run=rec,
        )

    host = tmp_path / "host"
    layout = HostLayout(host)
    cfg = LocalDeployConfig(
        python_bin=Path("/fake/python"),
        uv_bin=Path("/fake/bin/uv"),
        node_bin=Path("/fake/node/node"),
        pnpm_bin=Path("/fake/bin/pnpm"),
        host_label="h",
        web_label="w",
        host=HostUnitConfig(browser_session_db=tmp_path / "sessions.sqlite3"),
    )
    kinds: list[BundleKind] = []

    def fetcher(rel: str):
        async def fetch(kind: BundleKind, dest: Path) -> None:
            kinds.append(kind)
            _ = shutil.copy2(artifacts / rel / f"{kind}.bundle", dest)

        return fetch

    async def prepare(ann: ReleaseAnnouncement) -> None:
        _ = await prepare_peer_release(
            layout=layout,
            config_path=host / "host.json",
            user_home=tmp_path,
            deploy_cfg=cfg,
            announcement=ann,
            fetch_bundle=fetcher(ann.release_id),
            clock=lambda: _NOW,
            run_subprocess=rec,
            disk_free_bytes=lambda _p: 10**12,
        )

    b1 = stage(v1, "rel-v1", None)
    await prepare(_announce(v1, "rel-v1", b1, None))
    assert kinds == ["full"]
    assert not (layout.releases_dir / "rel-v1" / "meiva_meta_harness").exists()
    assert (rec.uv, rec.install, rec.build) == (1, 1, 1)
    _assert_release_ran_its_host_preflight(rec, layout)
    doc1 = read_deploy_status(layout.deploy_runs_dir / "rel-v1.json")
    assert doc1 is not None and doc1["bundle_kind"] == "full" and doc1["cache_hits"] == []

    atomic_symlink(layout.current_link, layout.releases_dir / "rel-v1")
    v2 = _commit(repo, {"meiva_meta_harness/x.py": "a = 2\n"})
    b2 = stage(v2, "rel-v2", "rel-v1")
    assert b2.delta is not None
    await prepare(_announce(v2, "rel-v2", b2, "rel-v1"))
    assert kinds == ["full", "delta"]
    assert (rec.uv, rec.install, rec.build) == (2, 1, 1)
    doc2 = read_deploy_status(layout.deploy_runs_dir / "rel-v2.json")
    assert doc2 is not None
    assert doc2["bundle_kind"] == "delta"
    assert doc2["cache_hits"] == ["node_modules", "web_build"]
    assert "changed_paths_count" not in doc2
    venv = (layout.releases_dir / "rel-v2" / ".venv").resolve()
    assert venv != (layout.releases_dir / "rel-v1" / ".venv").resolve()
