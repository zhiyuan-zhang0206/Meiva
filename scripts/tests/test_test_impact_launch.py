from __future__ import annotations

from pathlib import Path

from scripts.ci import test_impact


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


# meiva:note
# A test that starts `python -m package` runs `package/__main__.py`: the launch must carry the edge
# to the entry module, or a change to what the process imports selects none of the tests that run it
# (the node gateway tests start `-m meiva_meta_harness.cli` and the host runtime, and went unselected for that reason).
def test_a_test_that_launches_a_package_depends_on_what_its_entry_module_imports(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    _write(tmp_path, "meiva_meta_harness/cli/__init__.py", "")
    _write(tmp_path, "meiva_meta_harness/cli/__main__.py", "from . import commands\n")
    _write(tmp_path, "meiva_meta_harness/cli/commands.py", "")
    _write(
        tmp_path,
        "tests/unit/test_process.py",
        "import subprocess, sys\n"
        "\n"
        "def test_process():\n"
        "    subprocess.run([sys.executable, '-m', 'meiva_meta_harness.cli', 'agents'])\n",
    )

    impact = test_impact.build_impact(tmp_path, frozenset({"tests/unit/test_process.py"}))

    assert impact.runtime_tests("meiva_meta_harness/cli/__main__.py") == {
        "tests/unit/test_process.py"
    }
    assert impact.runtime_tests("meiva_meta_harness/cli/commands.py") == {
        "tests/unit/test_process.py"
    }
