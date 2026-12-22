"""Every loguru sink goes through `base.log.sinks.add_sink`.

loguru's `diagnose` defaults to True, so a sink registered directly renders the failing frames'
local variables (DSNs, tokens, passwords) into its output, and skips the redaction patcher.
No runtime hook sees such a call before the record is formatted, so it is refused in source.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from meizel.api import lint_common, roles_at, select_packages, source_tree

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TEST_PATH = re.compile(r"(^|/)tests?/|(^|/)test_[^/]+\.py$|_test\.py$")


def _references_to_logger_add(source: str) -> int:
    count = 0
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Attribute) or node.attr != "add":
            continue
        owner = node.value
        name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", "")
        count += name.lower().endswith("logger")
    return count


def test_only_the_sink_funnel_registers_a_loguru_sink() -> None:
    tree = source_tree(_REPO_ROOT)
    directories = select_packages(roles_at(_REPO_ROOT), "application", "standalone", "tooling")
    references: dict[str, int] = {}
    for path in lint_common.python_files(tree, lint_common.scan_roots(tree, directories)):
        relative = path.relative_to(_REPO_ROOT).as_posix()
        if _TEST_PATH.search(relative) or not path.is_file():
            continue
        if count := _references_to_logger_add(path.read_text(encoding="utf-8")):
            references[relative] = count
    # `add_sink`'s own call passes `diagnose=False`; `test_log_diagnose.py` covers its behaviour.
    assert references == {"base/log/sinks.py": 1}
