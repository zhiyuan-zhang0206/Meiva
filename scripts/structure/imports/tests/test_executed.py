from __future__ import annotations

import ast

import pytest

from scripts.structure.imports import executed

_PATH = "scripts/tests/test_probe.py"


def _inputs(text: str) -> executed.Inputs:
    return executed.inputs(ast.parse(text), _PATH)


@pytest.mark.parametrize(
    "launch",
    [
        "subprocess.run([sys.executable, '-c', code])",
    ],
)
def test_single_literal_binding_reaches_real_python_argv(launch: str) -> None:
    found = _inputs(
        "import sys, subprocess, asyncio\n"
        "code = 'from base.db import pool'\n"
        "sample = 'from meiva_harness.agent.execution import child'\n" + launch
    )
    assert [source.text for source in found.sources] == ["from base.db import pool"]
    assert found.unresolved == []


def test_transparent_local_helper_uses_callers_literal_or_single_binding() -> None:
    found = _inputs(
        "import sys, subprocess\n"
        "def _spawn(code, *, timeout=2):\n"
        " return subprocess.run([sys.executable, '-B', '-c', code], timeout=timeout)\n"
        "def test_driver():\n"
        " driver = \"import runpy\\nrunpy.run_module('meiva_harness.agent.execution.child')\\n\"\n"
        " _spawn(driver)\n"
        " _spawn(code='import base.config')\n"
    )
    assert [source.text for source in found.sources] == [
        "import runpy\nrunpy.run_module('meiva_harness.agent.execution.child')\n",
        "import base.config",
    ]
    assert found.unresolved == []


@pytest.mark.parametrize(
    "text",
    [
        "import sys\nsource = 'import base.config'\nprint(sys.executable, source)",
    ],
)
def test_non_execution_data_and_non_python_c_argv_are_not_source(text: str) -> None:
    assert _inputs(text) == executed.Inputs()


@pytest.mark.parametrize(
    "body",
    [
        "code = make_code()\n",
    ],
)
def test_unsupported_source_values_keep_path_line_and_reason(body: str) -> None:
    text = "import sys, subprocess\n" + body + "subprocess.run([sys.executable, '-c', code])"
    found = _inputs(text)
    assert found.sources == []
    assert found.unresolved == [
        executed.Unresolved(
            _PATH, len(text.splitlines()), "Python -c source is not a literal or single binding"
        )
    ]


def test_two_hop_helper_is_not_interpreted_or_silently_complete() -> None:
    found = _inputs(
        "import sys, subprocess\n"
        "def spawn(code):\n return subprocess.run([sys.executable, '-c', code])\n"
        "def indirect(code):\n return spawn(code)\n"
        "indirect('import base.config')\n"
    )
    assert found.sources == []
    assert [(u.path, u.line) for u in found.unresolved] == [(_PATH, 5)]


def test_aliased_dynamic_imports_match_python_execution(pytester: pytest.Pytester) -> None:
    package = pytester.path / "base"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "runner.py").write_text("print('actual-child')\n", encoding="utf-8")
    source = (
        "from runpy import run_module as execute\n"
        "import importlib as loader\n"
        "execute('base.runner')\nloader.import_module('base.runner')\n"
    )
    child = pytester.runpython_c(source)
    assert child.ret == 0
    assert child.outlines == ["actual-child", "actual-child"]
    facts = executed.import_facts(executed.Source(7, source), _PATH)
    assert facts.targets == ["base.runner", "base.runner"]
    assert facts.unresolved == []


@pytest.mark.parametrize(
    "source",
    [
        "import !broken",
    ],
)
def test_unresolved_embedded_targets_and_invalid_source_remain_explicit(source: str) -> None:
    facts = executed.import_facts(executed.Source(14, source), _PATH)
    assert [(u.path, u.line) for u in facts.unresolved] == [(_PATH, 14)]


@pytest.mark.parametrize(
    "operand",
    [
        "dynamic",
    ],
)
def test_unknown_option_operand_still_retains_a_gap(operand: str) -> None:
    found = _inputs(
        "import sys, subprocess\n"
        f"subprocess.run([sys.executable, '-X', {operand}, '-c', 'import base.config'])"
    )
    assert found.sources == []
    assert found.unresolved == [
        executed.Unresolved(_PATH, 2, "Python interpreter option operands are not literal")
    ]
