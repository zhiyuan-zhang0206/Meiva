from __future__ import annotations

import ast
import subprocess
import textwrap
from pathlib import Path

import pytest

from scripts.rules.state import env_presence, env_presence_cli


def _python(source: str) -> list[int]:
    return [line for line, _ in env_presence.python_findings(ast.parse(textwrap.dedent(source)))]


# meiva:note
# The five samples the rule was asked for: three presence tests it reports and two value tests it
# leaves alone.
def test_a_python_presence_test_is_reported() -> None:
    assert _python('import os\nif "OPENAI_API_KEY" in os.environ:\n    pass\n') == [2]


@pytest.mark.parametrize(
    "line",
    [
        "if [ -v OPENAI_API_KEY ]; then",
        "if [ ! -v OPENAI_API_KEY ]; then",
        "if [[ ! -v OPENAI_API_KEY ]]; then",
        'if [[ -n "$CI" && -v OPENAI_API_KEY ]]; then',
        'if [[ -n "$CI" || ! -v OPENAI_API_KEY ]]; then',
    ],
)
def test_a_shell_presence_test_is_reported(line: str) -> None:
    assert [number for number, _ in env_presence.shell_findings(f"{line}\n")] == [1]


def test_a_python_value_test_is_silent() -> None:
    assert _python('import os\nif os.environ.get("OPENAI_API_KEY"):\n    pass\n') == []


@pytest.mark.parametrize(
    "line",
    [
        'if [ -n "${OPENAI_API_KEY:-}" ]; then',
        'if [ -z "$(grep -v comment file)" ]; then',
        "make && docker run -v data image",
    ],
)
def test_a_shell_value_test_or_a_command_option_is_silent(line: str) -> None:
    assert env_presence.shell_findings(f"{line}\n") == []


# meiva:note
# A git checkout of `files`, built with fixed git argv in the test's own directory.
def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)  # noqa: S603
    return tmp_path


# meiva:note
# The CLI judges production Python, shell scripts and workflow files, skips the tests, and honours the
# policy's `[env-presence] files` exemptions while failing a stale one.
def test_the_cli_judges_the_tracked_files_and_honours_the_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    policy = (
        '[sections.env-presence]\nfiles = "reasons"\n\n'
        '[env-presence.files]\n"lib/exempt.py" = "probes a variable a user sets empty on purpose"\n'
    )
    presence = 'import os\nif "X" in os.environ:\n    pass\n'
    root = _repo(
        tmp_path,
        {
            "meizel.policy.toml": policy,
            "lib/a.py": presence,
            "lib/exempt.py": presence,
            "lib/tests/test_a.py": presence,
            "ops/run.sh": "[ -v X ] && echo set\n",
            ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: '[[ -v X ]]'\n",
        },
    )
    assert env_presence_cli.main([], repo_root=root) == 1
    err = capsys.readouterr().err
    assert "lib/a.py:2:" in err
    assert "ops/run.sh:1:" in err
    assert ".github/workflows/ci.yml:4:" in err
    assert "lib/exempt.py" not in err
    assert "lib/tests/test_a.py" not in err
    (root / "lib/exempt.py").write_text('import os\nif os.environ.get("X"):\n    pass\n')
    assert env_presence_cli.main([], repo_root=root) == 1
    assert "stale [env-presence] files entry lib/exempt.py" in capsys.readouterr().err
