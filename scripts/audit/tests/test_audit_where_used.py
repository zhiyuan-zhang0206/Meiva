from pathlib import Path

import pytest
from pydantic import BaseModel, TypeAdapter

from base.host.proc import run_bounded
from scripts.audit import analysis as finder
from scripts.audit import where_used as shell
from scripts.audit.analysis import Report, scan

FILES = {
    "pkg/__init__.py": "from .engine import run as run\n",
    "pkg/engine.py": (
        '"""The engine; start it with `python -m pkg.engine`."""\n\n\n'
        "def run() -> None: ...\n\n\nclass Motor: ...\n"
    ),
    "pkg/helpers.py": (
        '"""Helpers around pkg.engine."""\nfrom . import engine\nfrom .engine import Motor\n\n\n'
        "def go() -> None:\n    engine.run()\n    # restart pkg.engine here\n"
    ),
    "pkg/sub/__init__.py": "",
    "pkg/sub/deep.py": "from .. import engine\nfrom ..engine import run\n",
    "pkg/tests/test_engine_extra.py": "from pkg.engine import Motor\n",
    "pkg/docs/pkg.meiva.okf.md": "The engine lives in `pkg/engine.py`.\n",
    "app/main.py": (
        "from pkg import run\nimport pkg.engine as eng\n\n\n"
        "def f() -> None:\n    from pkg.engine import Motor\n    eng.run()\n    run()\n"
    ),
    "app/other.py": "import pkg.engine as e\n\nm = e.Motor()\n",
    "app/star.py": "from pkg.engine import *\n",
    "app/loader.py": (
        'import importlib\n\nmod = importlib.import_module("pkg.engine")\n'
        'TABLE = {"motor": "pkg.engine.Motor"}\n'
    ),
    "tests/test_engine.py": (
        "import pkg.engine\n\n\ndef test_it(monkeypatch):\n"
        '    monkeypatch.setattr("pkg.engine.run", lambda: None)\n'
    ),
    "tests/test_engine_cli.py": "def test_cli() -> None: ...\n",
    "docs/guide.md": (
        "Start with [the engine](../pkg/engine.py).\n"
        "Call `run` to start it.\n"
        "Plain run in prose is not a mention.\n"
    ),
    "docs/unrelated.md": "Call `run` in your shell. A `Motor` here is not an engine.\n",
    "notes.md": "engine.py is where the loop is.\n",
    "docs/decisions/2026-01-01-engine.md": "We moved pkg.engine here.\n",
    "scripts/structure/pkg.json": '{"complexity": {"pkg/engine.py::run": 12}}\n',
    "pyproject.toml": '[tool.x]\nfiles = ["pkg/engine.py"]\n',
    "serve.sh": "python -m pkg.engine --flag\n",
}


@pytest.fixture
def audit_checkout(tmp_path: Path) -> Path:
    for name, text in FILES.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    run_bounded(
        ["git", "init", "--quiet"], timeout=10, capture_output=True, cwd=tmp_path
    ).check_returncode()
    run_bounded(
        ["git", "add", "."], timeout=10, capture_output=True, cwd=tmp_path
    ).check_returncode()
    return tmp_path


def _report(raw: str, files: dict[str, str] | None = None) -> Report:
    repo = finder.index_repo(FILES if files is None else files)
    return scan(repo, finder.resolve(raw, repo))


def _kinds(report: Report, group: str) -> dict[tuple[str, int], str]:
    return {(hit.path, hit.line): hit.kind for hit in report.groups[group]}


def _paths(report: Report, group: str) -> set[str]:
    return {hit.path for hit in report.groups[group]}


def test_module_imports_cover_absolute_relative_deferred_and_wildcard() -> None:
    kinds = _kinds(_report("pkg.engine"), "imports")

    assert kinds == {
        ("app/main.py", 2): "import",
        ("app/main.py", 6): "import in function",
        ("app/other.py", 1): "import",
        ("app/star.py", 1): "wildcard import",
        ("pkg/__init__.py", 1): "import",
        ("pkg/helpers.py", 2): "import",
        ("pkg/helpers.py", 3): "import",
        ("pkg/sub/deep.py", 1): "import",
        ("pkg/sub/deep.py", 2): "import",
    }


def test_symbol_follows_the_package_door_and_attribute_use_but_not_other_names() -> None:
    report = _report("pkg.engine:run")

    assert [(d.module, d.name, d.where) for d in report.doors] == [
        ("pkg", "run", "pkg/__init__.py:1")
    ]
    assert _kinds(report, "imports") == {
        ("app/main.py", 1): "import",
        ("app/main.py", 7): "attribute",
        ("app/star.py", 1): "wildcard import",
        ("pkg/__init__.py", 1): "re-export",
        ("pkg/helpers.py", 7): "attribute",
        ("pkg/sub/deep.py", 2): "import",
    }
    assert "app/other.py" not in _paths(report, "imports")


def test_strings_separate_patch_targets_dynamic_imports_entry_points_and_registries() -> None:
    report = _report("pkg.engine")

    assert _kinds(report, "strings") == {
        ("app/loader.py", 3): "dynamic import",
        ("app/loader.py", 4): "string",
        ("serve.sh", 1): "module entry",
    }
    assert _kinds(report, "tests")[("tests/test_engine.py", 5)] == "patch target"


def test_docs_resolve_links_and_match_file_names_docstrings_and_comments() -> None:
    kinds = _kinds(_report("pkg.engine"), "docs")

    assert kinds == {
        ("docs/guide.md", 1): "link",
        ("notes.md", 1): "mention (file name)",
        ("pkg/docs/pkg.meiva.okf.md", 1): "mention",
        ("pkg/helpers.py", 1): "docstring",
        ("pkg/helpers.py", 8): "comment",
    }


def test_a_longer_path_or_dotted_name_is_not_a_reference() -> None:
    files = {
        "pkg/engine.py": "def run() -> None: ...\n",
        "other/pkg/engine.py": "def run() -> None: ...\n",
        "notes.txt": "x.pkg.engine and other/pkg/engine.py and pkg/engine.pyc and pkg/engine_x\n",
        "real.txt": "see pkg/engine.py and ./pkg/engine.py\n",
    }

    report = _report("pkg/engine.py", files)

    assert _paths(report, "strings") == {"real.txt"}
    assert [hit.line for hit in report.groups["strings"]] == [1]


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("pkg.engine:nope", "binds no top-level name 'nope'"),
    ],
)
def test_resolution_fails_fast_on_unknown_targets(raw: str, message: str) -> None:
    repo = finder.index_repo(FILES)

    with pytest.raises(ValueError, match=message):
        finder.resolve(raw, repo)


class _Group(BaseModel):
    files: int
    hits: list[dict[str, object]]


class _Report(BaseModel):
    target: dict[str, object]
    groups: dict[str, _Group]


def test_main_reports_a_real_symbol_as_json_and_exits_2_on_an_unknown_target(
    audit_checkout: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert shell.main(["pkg.engine:run", "--json"], repo_root=audit_checkout) == 0
    payload = TypeAdapter(list[_Report]).validate_json(capsys.readouterr().out)
    imports = {hit["path"] for hit in payload[0].groups["imports"].hits}

    assert payload[0].target["name"] == "run"
    assert "app/main.py" in imports

    with pytest.raises(SystemExit) as exit_info:
        shell.main(["pkg.engine:no_such_name"], repo_root=audit_checkout)
    assert exit_info.value.code == 2
