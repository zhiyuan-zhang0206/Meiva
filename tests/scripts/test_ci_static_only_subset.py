"""The selected-subset step treats a static-only selection as an empty native shard."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, cast

import yaml

_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"


def _run_subset_script() -> str:
    document = cast("dict[str, Any]", yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8")))
    steps = cast("list[dict[str, Any]]", document["jobs"]["backend-selected"]["steps"])
    return next(s["run"] for s in steps if s.get("name") == "Run selected pytest subset")


# meiva:note
# The repository's own shell over a scratch directory the test owns: no input reaches a shell.
def test_static_only_selected_subset_is_an_empty_native_shard(tmp_path: Path) -> None:
    script = _run_subset_script()
    work = tmp_path / "work"
    (work / "tmp" / "selected").mkdir(parents=True)
    (work / "tmp" / "selected" / "tests.txt").write_text("tests/a.py\ntests/b.py\n")
    (work / "tmp" / "selected" / "static-1.txt").write_text("tests/a.py\ntests/b.py\n")
    output = tmp_path / "github-output"
    closed = script.replace("${{ needs.classify.outputs.shards }}", "2").replace(
        "${{ matrix.group }}", "1"
    )
    result = subprocess.run(  # noqa: S603
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", closed],
        cwd=work,
        env=os.environ | {"GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output.read_text() == "empty=true\n"
    assert 'tests="0"' in (work / "tmp" / "junit-backend-selected-1.xml").read_text()
