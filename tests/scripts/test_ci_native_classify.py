"""The native classify step of ci.yml routes document and dispatch changes as its contract states."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _classify_step() -> dict[str, Any]:
    document = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    jobs = cast("dict[str, Any]", cast("dict[str, Any]", document)["jobs"])
    matches = [
        step for step in jobs["classify"]["steps"] if step.get("name") == "Classify changed paths"
    ]
    assert len(matches) == 1, "expected exactly one 'Classify changed paths' step"
    return matches[0]


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(  # noqa: S603 -- fixed git commands over test-owned paths
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=CI test",
            "-c",
            "user.email=ci@test.invalid",
            *args,
        ],
        text=True,
    ).strip()


def _changed_repo(repo: Path, paths: tuple[str, ...]) -> str:
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    for path in paths:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("changed\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "changed")
    return base


def test_native_classify_step_preserves_document_and_dispatch_routing(tmp_path: Path) -> None:
    step = _classify_step()
    assert step["env"]["HEAD_REF"] == "${{ github.head_ref }}"
    doc = "scripts/lint/docs/lint.md"
    cases = [
        ("pull_request", "codex/docs", (doc,), ("false", "false")),
        ("pull_request", "codex/mixed", (doc, "scripts/tests/test_x.py"), ("false", "true")),
        (
            "pull_request",
            "codex/frontend-docs",
            ("ui/web/src/docs/page.md",),
            ("false", "false"),
        ),
        (
            "pull_request",
            "codex/test-data",
            ("ui/web/tests/docs/data.md",),
            ("true", "false"),
        ),
        ("workflow_dispatch", "", (doc,), ("true", "true")),
        ("schedule", "", (doc,), ("true", "true")),
    ]
    for index, (event, head_ref, paths, expected) in enumerate(cases):
        repo = tmp_path / f"repo-{index}"
        base = _changed_repo(repo, paths)
        output = tmp_path / f"outputs-{index}"
        _run_classify(
            step["run"], repo, base, output, event=event, head_ref=head_ref
        ).check_returncode()
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert (values["frontend"], values["backend"]) == expected, (event, head_ref, paths)


def _run_classify(
    script: str, repo: Path, base: str, output: Path, *, event: str, head_ref: str
) -> subprocess.CompletedProcess[str]:
    environment = os.environ | {
        "EVENT": event,
        "HEAD_REF": head_ref,
        "BASE_SHA": base,
        "GITHUB_OUTPUT": str(output),
        "PYTHONPATH": str(_REPO_ROOT),
        "TMPDIR": str(output.parent),
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
    }
    result = subprocess.run(  # noqa: S603 -- checked-in workflow over test-owned inputs
        ["bash", "-eu", "-c", script],
        cwd=repo,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert not list(output.parent.glob("meiva-classify.*")), "classify scratch leaked after exit"
    return result


def test_native_classify_routes_document_resources_and_propagates_analysis_errors(
    tmp_path: Path,
) -> None:
    step = _classify_step()
    for index, source in enumerate(
        (
            'from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n(ROOT / "docs/runtime.md").read_text()\n',
            "def syntax error\n",
        )
    ):
        repo = tmp_path / f"repo-{index}"
        _changed_repo(repo, ("docs/runtime.md",))
        (repo / "tests").mkdir()
        (repo / "tests/test_document.py").write_text(source)
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "base reader")
        base = _git(repo, "rev-parse", "HEAD")
        (repo / "docs/runtime.md").write_text("updated runtime input\n")
        _git(repo, "commit", "-qam", "document input")
        assert _git(repo, "diff", "--name-only", base, "HEAD") == "docs/runtime.md"
        output = tmp_path / f"outputs-{index}"
        result = _run_classify(
            step["run"], repo, base, output, event="pull_request", head_ref="codex/docs"
        )
        if index == 0:
            result.check_returncode()
            assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
                "frontend": "false",
                "backend": "true",
            }
        else:
            assert result.returncode != 0
            assert "SyntaxError" in result.stderr
