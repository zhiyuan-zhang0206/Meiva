# meiva:note
# Provisioning scripts and CI workflows avoid exact uv/pnpm patch pins.
#
# toolchain.sh accepts any working `uv` on PATH, node.sh parses cleanly without
# pinning an exact pnpm patch release, ui/web/package.json omits `packageManager`,
# and CI workflows do not hardcode exact uv or pnpm patch versions.

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, cast

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOLCHAIN = _REPO_ROOT / "scripts" / "provision" / "toolchain.sh"
_NODE_PROVISION = _REPO_ROOT / "scripts" / "provision" / "node.sh"
_CI_WORKFLOWS = tuple(sorted((_REPO_ROOT / ".github" / "workflows").glob("*.yml")))


def _workflow_document(workflow: Path) -> dict[str, Any]:
    """Parse a workflow file; the YAML boundary stays explicit for the checker."""
    document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{workflow.name} is not a YAML mapping"
    return cast("dict[str, Any]", document)


def _workflow_jobs(workflow: Path) -> dict[str, Any]:
    jobs = _workflow_document(workflow).get("jobs")
    assert isinstance(jobs, dict), f"{workflow.name}: no jobs mapping"
    return cast("dict[str, Any]", jobs)


def test_ci_runner_image_does_not_pin_uv_or_pnpm_versions() -> None:
    text = (_REPO_ROOT / ".github" / "ci-image" / "Dockerfile").read_text(encoding="utf-8")
    assert not re.search(r"^ARG UV_VERSION=", text, re.MULTILINE)
    assert not re.search(r"^ARG PNPM_VERSION=", text, re.MULTILINE)


def test_every_workflow_setup_uv_omits_exact_version_pin() -> None:
    checked = 0
    for workflow in _CI_WORKFLOWS:
        for job_name, job in _workflow_jobs(workflow).items():
            steps = job.get("steps")
            if steps is None:
                continue
            for step in steps:
                if "astral-sh/setup-uv" not in str(step.get("uses", "")):
                    continue
                checked += 1
                with_ = step.get("with")
                if with_ is not None:
                    assert "version" not in with_, (
                        f"{workflow.name}: {job_name}: unexpectedly pins setup-uv version "
                        f"{with_.get('version')!r}"
                    )
    assert checked > 0, "no setup-uv steps found — the workflow glob moved"


def _fake_uv(tmp_path: Path, version_output: str) -> Path:
    """A bin/ directory whose `uv` answers `--version` with `version_output`."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text(f"#!/bin/sh\necho '{version_output}'\n", encoding="utf-8")
    fake_uv.chmod(0o755)
    return fake_bin


def _run_toolchain_with_uv(fake_bin: Path, home: Path) -> subprocess.CompletedProcess[str]:
    """Run the real toolchain.sh with the fake uv first on the PATH."""
    env = {"PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}", "HOME": str(home)}
    return subprocess.run(  # noqa: S603 — the repository script under a purpose-built PATH
        ["bash", str(_TOOLCHAIN)], env=env, capture_output=True, text=True, check=False
    )


def test_toolchain_accepts_any_working_uv_on_path(tmp_path: Path) -> None:
    done = _run_toolchain_with_uv(_fake_uv(tmp_path, "uv 9.9.9 (fake)"), tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "already present" in done.stdout
    assert "9.9.9" in done.stdout


def test_toolchain_script_parses() -> None:
    subprocess.run(  # noqa: S603 — fixed argv executes the repository script
        ["bash", "-n", str(_TOOLCHAIN)], check=True
    )


def test_node_provision_script_parses_without_pnpm_pin() -> None:
    text = _NODE_PROVISION.read_text(encoding="utf-8")
    assert not re.search(r"^PNPM_VERSION=", text, re.MULTILINE)
    subprocess.run(  # noqa: S603
        ["bash", "-n", str(_NODE_PROVISION)], check=True
    )


def test_frontend_package_omits_exact_package_manager_pin() -> None:
    pkg = json.loads((_REPO_ROOT / "ui" / "web" / "package.json").read_text(encoding="utf-8"))
    assert "packageManager" not in pkg


def test_every_workflow_setup_pnpm_uses_major_only_constraint() -> None:
    checked = 0
    for workflow in _CI_WORKFLOWS:
        for job_name, job in _workflow_jobs(workflow).items():
            steps = job.get("steps")
            if steps is None:
                continue
            for step in steps:
                if "pnpm/action-setup" not in str(step.get("uses", "")):
                    continue
                checked += 1
                with_ = step.get("with")
                pinned = with_.get("version") if with_ is not None else None
                assert pinned is not None, (
                    f"{workflow.name}: {job_name}: pnpm/action-setup needs a major version "
                    "constraint when ui/web/package.json omits packageManager"
                )
                assert re.fullmatch(r"\d+", str(pinned)), (
                    f"{workflow.name}: {job_name}: expected major-only pnpm version, got {pinned!r}"
                )
    assert checked > 0, "no pnpm/action-setup steps found — the workflow glob moved"
