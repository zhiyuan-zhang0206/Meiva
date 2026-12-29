"""The skill description linter loads the shared index without the Agent SDK."""

import subprocess
import sys
from pathlib import Path

from base.paths import repo_root


def test_skill_lint_does_not_load_the_sdk(tmp_path: Path) -> None:
    skill = tmp_path / "meiva_builtins" / "skills" / "fixture"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: fixture\ndescription: Example skill.\n---\n", encoding="utf-8"
    )

    result = subprocess.run(  # noqa: S603 — fixed interpreter and repository-owned probe
        [
            sys.executable,
            "-m",
            "scripts.content_lint.tests.skill_import_child",
            str(tmp_path),
        ],
        cwd=repo_root(),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
