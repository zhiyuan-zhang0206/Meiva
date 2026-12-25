from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.rules import meizel_adapter
from scripts.rules.meizel_adapter import (
    StructureToolError,
    load_policy_allowances,
    load_type_scan_context,
    python_files,
    resolve_meizel_command,
    run_meizel,
    source_tree,
)


def _make_executable(path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def test_direct_meizel_rs_dispatch_when_engine_unset_or_rust(tmp_path: Path) -> None:
    bin_dir = tmp_path / "venv" / "bin"
    python_bin = _make_executable(bin_dir / "python")
    rust_bin = _make_executable(bin_dir / "meizel-rs")

    assert resolve_meizel_command(executable=str(python_bin), environ={}) == [str(rust_bin)]
    assert resolve_meizel_command(
        executable=str(python_bin), environ={"MEIZEL_ENGINE": "auto"}
    ) == [str(rust_bin)]
    assert resolve_meizel_command(
        executable=str(python_bin), environ={"MEIZEL_ENGINE": "rust"}
    ) == [str(rust_bin)]


def test_meizel_engine_python_forces_module_fallback(tmp_path: Path) -> None:
    bin_dir = tmp_path / "venv" / "bin"
    python_bin = _make_executable(bin_dir / "python")
    _ = _make_executable(bin_dir / "meizel-rs")

    assert resolve_meizel_command(
        executable=str(python_bin), environ={"MEIZEL_ENGINE": "python"}
    ) == [str(python_bin), "-m", "meizel"]
    assert resolve_meizel_command(
        executable=str(python_bin), environ={"MEIZEL_ENGINE": " PYTHON "}
    ) == [str(python_bin), "-m", "meizel"]


def test_meizel_rs_bin_override_and_missing_fallback(tmp_path: Path) -> None:
    bin_dir = tmp_path / "venv" / "bin"
    python_bin = _make_executable(bin_dir / "python")
    _ = _make_executable(bin_dir / "meizel-rs")
    override_bin = _make_executable(tmp_path / "custom" / "my-meizel-rs")

    assert resolve_meizel_command(
        executable=str(python_bin), environ={"MEIZEL_RS_BIN": str(override_bin)}
    ) == [str(override_bin)]
    assert resolve_meizel_command(
        executable=str(python_bin), environ={"MEIZEL_RS_BIN": str(tmp_path / "missing-rs")}
    ) == [str(python_bin), "-m", "meizel"]

    non_exec = tmp_path / "custom" / "non-exec-rs"
    _ = non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    non_exec.chmod(0o644)
    assert resolve_meizel_command(
        executable=str(python_bin), environ={"MEIZEL_RS_BIN": str(non_exec)}
    ) == [str(python_bin), "-m", "meizel"]


def test_missing_sibling_binary_and_unknown_engine_fall_back_to_python(tmp_path: Path) -> None:
    bin_dir = tmp_path / "venv" / "bin"
    python_bin = _make_executable(bin_dir / "python")

    assert resolve_meizel_command(executable=str(python_bin), environ={}) == [
        str(python_bin),
        "-m",
        "meizel",
    ]
    assert resolve_meizel_command(
        executable=str(python_bin), environ={"MEIZEL_ENGINE": "rust"}
    ) == [str(python_bin), "-m", "meizel"]
    assert resolve_meizel_command(
        executable=str(python_bin), environ={"MEIZEL_ENGINE": "unknown"}
    ) == [str(python_bin), "-m", "meizel"]


def test_run_meizel_executes_meizel_rs_bin_override(tmp_path: Path) -> None:
    argv_log = tmp_path / "argv.json"
    shim = _make_executable(
        tmp_path / "fake-meizel-rs",
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        "print(json.dumps({'present': True, 'sections': {'demo': {'items': 'names'}}, "
        "'listed': {}, 'named': {'demo': {'items': ['alpha']}}}))\n",
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    result = run_meizel(
        repo_root,
        "policy",
        "show",
        "--json",
        environ={"MEIZEL_RS_BIN": str(shim)},
    )
    assert result.returncode == 0, result.stderr
    assert argv_log.read_text(encoding="utf-8") == json.dumps(
        ["--repo", str(repo_root), "policy", "show", "--json"]
    )
    assert "alpha" in result.stdout


def test_load_policy_allowances_reads_policy_via_default_engine(tmp_path: Path) -> None:
    policy_text = '[sections.demo]\nitems = "names"\n\n[demo]\nitems = ["alpha"]\n'
    _ = (tmp_path / "meizel.policy.toml").write_text(policy_text, encoding="utf-8")
    policy = load_policy_allowances(tmp_path)
    assert policy.names("demo", "items") == ("alpha",)


def test_meizel_adapter_preserves_public_surface() -> None:
    expected = {
        "POLICY",
        "ROLE_NAMES",
        "BudgetReport",
        "Roles",
        "SourceTree",
        "StructureToolError",
        "TypeScanContext",
        "admission",
        "budget_files",
        "changed_scope",
        "check_budgets",
        "decode_source",
        "framework_dirs",
        "is_mapping",
        "is_object_list",
        "is_repo_test_file",
        "is_test_path",
        "load_budgets",
        "load_policy_allowances",
        "load_type_scan_context",
        "parse_policy",
        "parse_roles",
        "pytest_test_hosts",
        "python_files",
        "read_utf8_text",
        "resolve_meizel_command",
        "resolve_targets",
        "restrict",
        "roles_at",
        "run_meizel",
        "scan_roots",
        "select_packages",
        "source_tree",
        "split_only",
        "tracked_children",
        "tracked_files",
    }
    assert expected == set(meizel_adapter.__all__)
    exported = (
        meizel_adapter.POLICY,
        meizel_adapter.ROLE_NAMES,
        meizel_adapter.BudgetReport,
        meizel_adapter.Roles,
        meizel_adapter.SourceTree,
        meizel_adapter.StructureToolError,
        meizel_adapter.TypeScanContext,
        meizel_adapter.admission,
        meizel_adapter.budget_files,
        meizel_adapter.changed_scope,
        meizel_adapter.check_budgets,
        meizel_adapter.decode_source,
        meizel_adapter.framework_dirs,
        meizel_adapter.is_mapping,
        meizel_adapter.is_object_list,
        meizel_adapter.is_repo_test_file,
        meizel_adapter.is_test_path,
        meizel_adapter.load_budgets,
        meizel_adapter.load_policy_allowances,
        meizel_adapter.load_type_scan_context,
        meizel_adapter.parse_policy,
        meizel_adapter.parse_roles,
        meizel_adapter.pytest_test_hosts,
        meizel_adapter.python_files,
        meizel_adapter.read_utf8_text,
        meizel_adapter.resolve_meizel_command,
        meizel_adapter.resolve_targets,
        meizel_adapter.restrict,
        meizel_adapter.roles_at,
        meizel_adapter.run_meizel,
        meizel_adapter.scan_roots,
        meizel_adapter.select_packages,
        meizel_adapter.source_tree,
        meizel_adapter.split_only,
        meizel_adapter.tracked_children,
        meizel_adapter.tracked_files,
    )
    assert len(exported) == len(expected)


def _git(root: Path, *args: str) -> None:
    _ = subprocess.run(  # noqa: S603 — fixed git argv for isolated test repo
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Adapter test",
            "-c",
            "user.email=adapter-test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_load_type_scan_context_scans_untracked_via_meizel_facts(tmp_path: Path) -> None:
    _ = (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    _ = (tmp_path / "meizel.toml").write_text('[roles]\napplication = ["base"]\n', encoding="utf-8")
    pkg = tmp_path / "base"
    pkg.mkdir()
    _ = (pkg / "__init__.py").write_text("", encoding="utf-8")
    _ = (pkg / "dep.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "add", ".gitignore", "meizel.toml", "base/__init__.py", "base/dep.py")
    _git(tmp_path, "commit", "--quiet", "-m", "fixture")

    untracked_src = (
        "from typing import TYPE_CHECKING\n"
        "from base.dep import VALUE\n"
        "if TYPE_CHECKING:\n"
        "    import decimal\n"
    )
    untracked = pkg / "fresh.py"
    _ = untracked.write_text(untracked_src, encoding="utf-8")
    ignored = tmp_path / "ignored.py"
    _ = ignored.write_text("if True:\n    pass\n", encoding="utf-8")

    context, problems = load_type_scan_context(
        [str(untracked)],
        tmp_path,
        iter_py_files=lambda roots, root: python_files(source_tree(root), roots),
    )
    assert problems == []
    assert context is not None
    assert "base/fresh.py" in context.universe_files
    assert "ignored.py" not in context.universe_files
    assert context.in_scope(untracked, "base/fresh.py")
    tc_errors, facts = context.scan("base/fresh.py", ast.parse(untracked_src))
    assert any("base/fresh.py:3:" in msg and "TYPE_CHECKING" in msg for msg in tc_errors)
    assert any(fact.src == "base/fresh.py" and fact.dst == "base/dep.py" for fact in facts)
    with pytest.raises(StructureToolError, match=r"did not scan base/missing\.py"):
        _ = context.scan("base/missing.py", ast.parse(""))
