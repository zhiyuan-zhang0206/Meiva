from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

from scripts.agent_surface import (
    discover_agent_surface_modules,
    top_level_surface,
)
from scripts.lint.agent_docstrings import (
    SKILL_REF_RE,
    docstring_violations,
    module_doc_child_reference_violations,
    variant_doc_violations,
)


def _parse(source: str) -> tuple[ast.Module, list[str]]:
    src = textwrap.dedent(source)
    return ast.parse(src), src.splitlines()


def _module_violations(source: str) -> list[str]:
    tree, lines = _parse(source)
    return [reason for _, reason in module_doc_child_reference_violations(tree, lines)]


def test_child_name_in_code_span_is_flagged() -> None:
    out = _module_violations(
        '''
        """Watch things. Use `launch(code, timeout)` for a custom condition."""

        def launch(code, timeout): ...
        '''
    )
    assert out and "restates child `launch`" in out[0]


def test_child_name_in_plain_prose_passes() -> None:
    out = _module_violations(
        '''
        """Long-term notes, with semantic search to find them."""

        def search(query): ...
        '''
    )
    assert out == []


def _function_violations(source: str, *, with_skill_rule: bool) -> list[str]:
    tree, lines = _parse(source)
    extra = [(SKILL_REF_RE, "SDK<->skill coupling")] if with_skill_rule else []
    out: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            out.extend(r for _, r in docstring_violations(node, lines, extra=extra))
    return out


def test_skill_reference_flagged_outside_skills_module() -> None:
    out = _function_violations(
        '''
        def show(name):
            """For boilerplate, invoke the `ui` skill."""
        ''',
        with_skill_rule=True,
    )
    assert any("coupling" in r for r in out)


def test_markdown_bold_flagged() -> None:
    out = _function_violations(
        '''
        def search(query):
            """Search the **shared pool** for notes."""
        ''',
        with_skill_rule=False,
    )
    assert any("Markdown emphasis" in r for r in out)


def test_double_star_kwargs_passes() -> None:
    out = _function_violations(
        '''
        def call(**kwargs):
            """Forward **kwargs to the tool; extra **args are rejected."""
        ''',
        with_skill_rule=False,
    )
    assert out == []


def test_new_impl_keywords_flagged() -> None:
    out = _function_violations(
        '''
        def get_status(agent_id):
            """Reads the agents_meta row; shown in the frontend popover.
            Returned by the gateway."""
        ''',
        with_skill_rule=False,
    )
    joined = "\n".join(out)
    assert "agents_meta" in joined
    assert "presentation detail" in joined
    assert "reverse reference" in joined


def _write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source))


def test_discover_agent_surface_modules(tmp_path: Path) -> None:
    meiva_dir = tmp_path / "meiva"

    _write(meiva_dir / "__init__.py", '__all_for_meiva__ = ["files", "shell"]\n')
    _write(meiva_dir / "files.py", '"""Files stub."""\n')
    _write(meiva_dir / "shell" / "__init__.py", '"""Shell namespace."""\n')
    _write(
        meiva_dir / "shell" / "sessions.py",
        '''
        __all_for_meiva__ = ["new"]


        def new():
            """Start a session."""
        ''',
    )
    _write(meiva_dir / "framework_core.py", '"""Framework module with a public name."""\n')
    _write(meiva_dir / "_internal.py", '"""Private framework module."""\n')
    _write(meiva_dir / "_x.py", "__all_for_meiva__: list[str] = []\n")
    _write(
        meiva_dir / "mcps_like.py",
        """
        class P:
            @property
            def __all_for_meiva__(self):
                ...
        """,
    )

    surface = discover_agent_surface_modules(tmp_path)

    expected = {
        (meiva_dir / "__init__.py").resolve(),
        (meiva_dir / "files.py").resolve(),
        (meiva_dir / "shell" / "__init__.py").resolve(),
        (meiva_dir / "shell" / "sessions.py").resolve(),
        (meiva_dir / "_x.py").resolve(),
        (meiva_dir / "mcps_like.py").resolve(),
    }
    assert surface == expected


def test_top_level_surface_raises_without_marker(tmp_path: Path) -> None:
    _write(tmp_path / "meiva" / "__init__.py", '"""No marker declared here."""\n')

    with pytest.raises(ValueError):
        top_level_surface(tmp_path)


def test_chinese_in_a_doc_variant_is_flagged() -> None:
    tree, lines = _parse(
        """
        @doc_variants(terse="\u77ed\u4e00\u70b9\u3002")
        def f():
            \"\"\"Do the thing.\"\"\"
        """
    )

    reasons = [reason for _, reason in variant_doc_violations(tree, lines)]

    assert reasons and "Chinese characters" in reasons[0]
